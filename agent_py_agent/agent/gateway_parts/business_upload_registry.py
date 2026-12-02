"""业务上传的原子分段主账及可重建的有界读索引。"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import stat
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from ..artifacts.registry import REGISTRY_RELATIVE_PATH, _record_from_payload
from ..common.directory_lock import locked_private_directory
from ..common.nofollow_fs import (
    NoFollowPathError,
    _portable_directory,
    _portable_path,
    _portable_snapshot_identity,
    _portable_snapshot_parents,
    _supports_dir_fd,
    file_descriptor_change_ns,
    file_identity_snapshot,
    open_directory_beneath,
    open_readonly_file_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)
from ..local_storage.owner_read_index import (
    OwnerReadIndex,
    OwnerReadUnavailable,
    _ensure_keyed_table,
)
from ..plugin_host.errors import HostAPIError

_ROOT = ('artifacts', 'business')
_SOURCE = (*_ROOT, *REGISTRY_RELATIVE_PATH.parts)
_HEAD = (*_SOURCE[:-1], 'registry.head.json')
_SEGMENTS = (*_SOURCE[:-1], 'registry-segments')
_WATERMARK = 'upload_registry_watermark'
_RECEIPT = 'upload_registry_receipt'
_TABLE_GENERATION = 'domain_generation:ori_upload_registry'
_SEAL = object()
# 单次上传登记核验请求默认向前推进读取的分步上限次数。
_UPLOAD_REGISTRY_STEPS_COUNT = 4
# 单条上传登记 JSONL 记录允许读取并解析的最大字节数（2 MiB）。
_MAX_RECORD_BYTES = 2 * 1024 * 1024
# 原子上传登记提交头允许读取及预留的字节上限。
_UPLOAD_REGISTRY_HEAD_MAX_BYTES = 1024
_EMPTY_CHAIN = '0' * 64
_MAX_OFFSET = (1 << 63) - 1
_RETIRED_SCHEMA = 'business_upload_retirement.v1'


@dataclass(frozen=True)
class RegistryRecordProof:
    owner: str
    artifact_id: str
    source_stamp: tuple
    offset: int
    length: int
    sha256: str
    _seal: object


@dataclass(frozen=True)
class UploadLookup:
    record: object | None
    registry_size: int
    proof: RegistryRecordProof | None
    pending: bool = False
    watermark: int | None = None
    source_stamp: tuple | None = None
    legacy_chain: str = _EMPTY_CHAIN


def _host_error(code: str, status: int, *, message: str, reason: str) -> HostAPIError:
    """构造带结构化原因标识的宿主异常，避免上层解析异常文案做控制流判断。"""
    error = HostAPIError(code, status, message=message)
    error.registry_reason = reason
    return error


def _stamp(fd):
    info = os.fstat(fd)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            file_descriptor_change_ns(fd, info), info.st_mode)


def _read(fd, offset, count):
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    while count:
        value = os.read(fd, min(65536, count))
        if not value:
            break
        chunks.append(value)
        count -= len(value)
    return b''.join(chunks)


def _source_error(reason):
    return _host_error('STORE_UNAVAILABLE', 503, reason='unreadable',
        message=f'原上传登记无法核验（{reason}）；请核对源文件和分段提交头后重试。')


def _open_source_file(owner, parts):
    if _supports_dir_fd():
        return open_readonly_file_beneath(owner, parts)
    # 逐级复验原路径及打开前后文件身份，保持原可移植原子写平台的安全读能力。
    parents = _portable_snapshot_parents(owner, parts)
    path = _portable_path(owner, parts, create=False)
    before, change = file_identity_snapshot(path)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise NoFollowPathError('managed registry source is not a regular single-link file')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        _portable_snapshot_identity(path, before, opened, change, file_descriptor_change_ns(fd, opened))
        if _portable_snapshot_parents(owner, parts) != parents:
            raise NoFollowPathError('managed registry parent changed during open')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_optional(owner, parts):
    try:
        return _open_source_file(owner, parts)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _source_error(f'{parts[-1]} {type(error).__name__}') from error


def _segment_parts(offset):
    address = f'{offset:016x}'
    return (*_SEGMENTS, address[:4], address[4:8], address[8:12], address[12:] + '.jsonl')


def _extend_chain(previous, row):
    return hashlib.sha256(bytes.fromhex(previous) + row).hexdigest()


def _directory_stamp(owner, parts):
    if not _supports_dir_fd():
        info = _portable_directory(owner, parts, create=False).stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    fd = open_directory_beneath(owner, parts, require_dir_fd=True)
    try:
        info = os.fstat(fd)
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    finally:
        os.close(fd)


class _RegistrySource:
    """连续字节地址跨只读旧账和新分段，保留原游标和行摘要的语义。"""

    def __init__(self, owner, legacy, head_fd, stack):
        self.owner = owner
        self.legacy = legacy
        self.legacy_stamp = _stamp(legacy) if legacy is not None else None
        self.legacy_size = self.legacy_stamp[2] if self.legacy_stamp else 0
        self.head_fd = head_fd
        self.head = None
        self.stamp = self.legacy_stamp
        self.segment_start = self.legacy_size
        self._segment = None
        self._segment_files = stack.enter_context(ExitStack())
        if head_fd is not None:
            self._load_head()

    def _load_head(self):
        identity = _stamp(self.head_fd)
        if not 0 < identity[2] <= _UPLOAD_REGISTRY_HEAD_MAX_BYTES:
            raise _source_error('head_size')
        try:
            head = json.loads(_read(self.head_fd, 0, identity[2]))
            legacy_size, legacy_chain = head['legacy']
            baseline, end, chain = head['base'], head['end'], head['chain']
            valid_chain = (isinstance(chain, str) and len(chain) == 64
                           and len(bytes.fromhex(chain)) == 32 and chain == chain.lower())
            tail = head.get('tail')
            if tail is not None:
                prior = head['prior_chain']
                if (type(tail) is not int or not baseline <= tail < end
                        or not isinstance(prior, str) or len(prior) != 64 or len(bytes.fromhex(prior)) != 32):
                    raise ValueError('invalid tail')
            if (type(legacy_size) is not int or legacy_size != self.legacy_size
                    or not isinstance(legacy_chain, str) or len(legacy_chain) != 64
                    or len(bytes.fromhex(legacy_chain)) != 32 or type(baseline) is not int
                    or baseline not in {self.legacy_size, self.legacy_size + 1}
                    or (baseline > self.legacy_size and not self.legacy_size)
                    or type(end) is not int or not baseline <= end <= _MAX_OFFSET
                    or not valid_chain or (end == baseline and chain != _EMPTY_CHAIN)
                    or _stamp(self.head_fd) != identity):
                raise ValueError('invalid head')
        except (KeyError, ValueError, TypeError) as error:
            raise _source_error('head_or_legacy_generation') from error
        self.head = head
        self.segment_start = baseline
        # 持久提交只承诺旧账内容，本机文件身份只绑定游标和可重建缓存。
        segments = active = None
        if end > baseline:
            try:
                segments = _directory_stamp(self.owner, _SEGMENTS)
                if tail is not None:
                    active = _directory_stamp(self.owner, _segment_parts(tail)[:-1])
            except OSError as error:
                raise _source_error(f'segment_directories {type(error).__name__}') from error
        transient = [identity[4], self.legacy_stamp, segments, active]
        change = hashlib.sha256(json.dumps(transient).encode()).digest()
        self.stamp = (*identity[:2], end, identity[3], int.from_bytes(change[:8], 'big'), identity[5])

    def _open_segment(self, start):
        if self._segment is not None and self._segment[0] == start:
            return self._segment
        self._segment_files.close()
        self._segment = None
        try:
            fd = _open_source_file(self.owner, _segment_parts(start))
        except FileNotFoundError as error:
            raise _source_error(f'missing_segment offset={start}') from error
        except OSError as error:
            raise _source_error(f'{type(error).__name__} offset={start}') from error
        self._segment_files.callback(os.close, fd)
        stamp = _stamp(fd)
        if not 0 < stamp[2] <= min(_MAX_RECORD_BYTES, self.stamp[2] - start):
            raise _source_error(f'segment_size offset={start}')
        self._segment = start, fd, stamp
        return self._segment

    def read(self, offset, count, *, row_start=None):
        chunks = []
        while count and offset < self.stamp[2]:
            if offset < self.legacy_size:
                requested = min(count, self.legacy_size - offset)
                chunk = _read(self.legacy, offset, requested)
                if len(chunk) != requested:
                    raise _source_error(f'legacy_short_read offset={offset}')
            elif offset < self.segment_start:
                # 旧账允许合法的 EOF 末行；留一个逻辑换行把它与首条新登记隔开。
                chunk = b'\n'
            else:
                start = offset
                if row_start is not None:
                    start, row_start = row_start, None
                elif self._segment is not None:
                    cached, _, identity = self._segment
                    if cached <= offset < cached + identity[2]:
                        start = cached
                start, fd, identity = self._open_segment(start)
                within = offset - start
                requested = min(count, identity[2] - within)
                chunk = _read(fd, within, requested)
                if len(chunk) != requested or _stamp(fd) != identity:
                    raise _source_error(f'segment_changed offset={start}')
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
            count -= len(chunk)
        return b''.join(chunks)

    def matches(self):
        with open_upload_registry(self.owner) as current:
            return current is not None and current.stamp == self.stamp

    def verify_tail(self):
        if self.head is None or 'tail' not in self.head:
            return
        tail = self.head['tail']
        row = self.read(tail, self.stamp[2] - tail)
        if _extend_chain(self.head['prior_chain'], row) != self.head['chain']:
            raise _source_error(f'committed_tail_changed offset={tail}')


@contextmanager
def open_upload_registry(owner):
    """取得一次原登记代次，调用方管理业务锁和读取预算。"""
    with ExitStack() as stack:
        legacy = _open_optional(owner, _SOURCE)
        if legacy is not None:
            stack.callback(os.close, legacy)
        head = _open_optional(owner, _HEAD)
        if head is not None:
            stack.callback(os.close, head)
        else:
            # 首写先持久发表空提交头。分段目录存在却丢了提交头时不能按旧账或空账准入。
            if _segment_directory_exists(owner):
                raise _source_error('missing_head')
        yield _RegistrySource(owner, legacy, head, stack) if legacy is not None or head is not None else None


def _segment_directory_exists(owner):
    try:
        _directory_stamp(owner, _SEGMENTS)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise _source_error(f'segment_directory {type(error).__name__}') from error
    return True


def upload_registry_exists(owner):
    # 发现只决定是否注册读取来源，权限和形状由实际 no-follow 打开核验。
    return any(os.path.lexists(Path(owner).joinpath(*parts)) for parts in (_SOURCE, _HEAD, _SEGMENTS))


def _bound_checkpoint(db, stamp):
    """返回严格绑定到该源代的检查点；字段缺失、换代或不自洽时返回 None。"""
    metadata = dict(db.execute(
        'SELECT key,value FROM ori_meta WHERE key IN (?,?,?)',
        (_WATERMARK, _RECEIPT, _TABLE_GENERATION),
    ))
    try:
        watermark = json.loads(metadata[_WATERMARK])
        receipt = json.loads(metadata[_RECEIPT])
        offset = watermark['offset']
        pending = base64.b64decode(receipt['pending'], validate=True)
        largest = receipt['largest_row']
        if (
            receipt['table_generation'] == metadata[_TABLE_GENERATION]
            and receipt['source_stamp'] == list(stamp)
            and (watermark['st_dev'], watermark['st_ino']) == stamp[:2]
            and isinstance(watermark['generation'], str) and watermark['generation']
            and receipt['generation'] == watermark['generation']
            and type(offset) is int and 0 <= offset <= stamp[2]
            and len(pending) <= min(offset, _MAX_RECORD_BYTES)
            and (offset < stamp[2] or not pending)
            and type(largest) is int and 0 <= largest <= _MAX_RECORD_BYTES
            and type(receipt['largest_row_offset']) is int and 0 <= receipt['largest_row_offset'] <= offset
            and isinstance(receipt.get('chain'), str) and len(bytes.fromhex(receipt['chain'])) == 32
            and isinstance(receipt.get('legacy_chain'), str) and len(bytes.fromhex(receipt['legacy_chain'])) == 32
        ):
            return watermark, receipt, pending
    except (KeyError, ValueError, TypeError):
        pass
    return None


def _read_checkpoint(db, stamp):
    versions_exist = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ori_upload_versions'"
    ).fetchone()
    db.execute('CREATE TABLE IF NOT EXISTS ori_upload_versions (artifact_id TEXT PRIMARY KEY, version_ref TEXT NOT NULL)')
    db.execute('CREATE INDEX IF NOT EXISTS ori_upload_versions_ref ON ori_upload_versions (version_ref, artifact_id)')
    bound = _bound_checkpoint(db, stamp)
    if bound is not None and versions_exist:
        return (*bound, False)

    # 仅重建上传投影。其它 ORI 领域和既有源检查点保持原代。
    if db.execute('SELECT 1 FROM ori_upload_registry LIMIT 1').fetchone() is not None:
        db.execute('DROP TABLE ori_upload_registry')
        _ensure_keyed_table(db, 'ori_upload_registry')
    db.execute('DELETE FROM ori_upload_versions')
    table_generation = db.execute(
        'SELECT value FROM ori_meta WHERE key=?', (_TABLE_GENERATION,),
    ).fetchone()[0]
    generation = secrets.token_hex(16)
    return (
        {'st_dev': stamp[0], 'st_ino': stamp[1], 'offset': 0, 'generation': generation},
        {'generation': generation, 'source_stamp': list(stamp), 'table_generation': table_generation,
         'coverage': 'partial', 'rebuilt_at': time.time(), 'largest_row': 0, 'largest_row_offset': 0,
         'chain': _EMPTY_CHAIN, 'legacy_chain': _EMPTY_CHAIN},
        b'',
        True,
    )


def _write_checkpoint(db, watermark, receipt, pending, size):
    receipt['coverage'] = 'complete' if watermark['offset'] == size else 'partial'
    receipt['pending'] = base64.b64encode(pending).decode('ascii')
    db.executemany(
        'INSERT INTO ori_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        ((_WATERMARK, json.dumps(watermark)), (_RECEIPT, json.dumps(receipt))),
    )


def _line_budget(offset, limit):
    return _host_error(
        'HOST_NOT_READY', 503, reason='line_budget',
        message=f'原上传登记行超过{limit}字节核验上限（offset={offset}）；未读取内容，请核对该行后重试。',
    )


def _consume(db, watermark, receipt, pending, chunk, *, eof, limit, source):
    start = watermark['offset'] - len(pending)
    lines = (pending + chunk).split(b'\n')
    last = lines.pop()
    lines = [line + b'\n' for line in lines]
    if last:
        lines.append(last)
    pending = b''
    for index, line in enumerate(lines):
        if len(line) > limit:
            raise _line_budget(start, limit)
        if index == len(lines) - 1 and not line.endswith(b'\n') and not eof:
            pending = line
            break
        if len(line) > receipt['largest_row']:
            receipt['largest_row'] = len(line)
            receipt['largest_row_offset'] = start
        if start < source.legacy_size:
            data = line[:source.legacy_size - start]
            receipt['legacy_chain'] = _extend_chain(receipt['legacy_chain'], data)
        elif source.head is not None and start >= source.segment_start:
            receipt['chain'] = _extend_chain(receipt['chain'], line)
        if line.strip():
            try:
                record = _record_from_payload(json.loads(line.decode('utf-8')))
                if record is None:
                    raise ValueError('invalid record')
            except (UnicodeError, ValueError, TypeError) as error:
                raise _host_error(
                    'STORE_UNAVAILABLE', 503, reason='unreadable',
                    message=(f'原上传登记offset={start}含无效或未完成JSON行（{type(error).__name__}）；'
                             '未读取内容，修复原登记后同参数重试。'),
                ) from error
            if not record.artifact_id:
                start += len(line)
                continue
            db.execute(
                'INSERT INTO ori_upload_registry(artifact_id,byte_offset,length,row_sha,generation) VALUES (?,?,?,?,?) '
                'ON CONFLICT(artifact_id) DO UPDATE SET byte_offset=excluded.byte_offset,length=excluded.length,'
                'row_sha=excluded.row_sha,generation=excluded.generation',
                (record.artifact_id, start, len(line), hashlib.sha256(line).hexdigest(), watermark['generation']),
            )
            version = record.metadata.get('version_ref')
            db.execute(
                'INSERT INTO ori_upload_versions(artifact_id,version_ref) VALUES (?,?) '
                'ON CONFLICT(artifact_id) DO UPDATE SET version_ref=excluded.version_ref',
                (record.artifact_id, version if isinstance(version, str) else ''),
            )
        start += len(line)
    return pending


def _advance(db, source, *, max_bytes, max_steps, max_total_bytes, record_limit):
    stamp = source.stamp
    watermark, receipt, pending, reset = _read_checkpoint(db, stamp)
    if receipt['largest_row'] > record_limit:
        raise _line_budget(receipt['largest_row_offset'], record_limit)
    if len(pending) > record_limit:
        raise _line_budget(watermark['offset'] - len(pending), record_limit)
    progressed = 0
    for _ in range(max_steps):
        remaining = min(max_bytes, stamp[2] - watermark['offset'])
        if max_total_bytes is not None:
            remaining = min(remaining, max_total_bytes - progressed)
        if not remaining:
            break
        start = watermark['offset'] - len(pending)
        chunk = source.read(watermark['offset'], remaining,
            row_start=start if start >= source.segment_start else None)
        if len(chunk) != remaining:
            raise _host_error('HOST_NOT_READY', 503, reason='short_read',
                message='原上传登记读取提前结束；未读取内容，请核对源文件后同参数重试。')
        end = watermark['offset'] + len(chunk)
        pending = _consume(db, watermark, receipt, pending, chunk, eof=end == stamp[2],
            limit=record_limit, source=source)
        watermark['offset'] = end
        progressed += len(chunk)
    if source.head is not None and watermark['offset'] >= source.segment_start:
        if receipt['legacy_chain'] != source.head['legacy'][1]:
            raise _source_error('legacy_content_changed')
        if watermark['offset'] == stamp[2] and receipt['chain'] != source.head['chain']:
            raise _source_error('segment_chain')
    if reset or progressed:
        _write_checkpoint(db, watermark, receipt, pending, stamp[2])
    return watermark, progressed, receipt['legacy_chain']


class UploadRegistryPublication:
    """持业务写锁的单行提交计划；提交头替换前分段不对任何读者可见。"""

    def __init__(self, owner, source, *, legacy_chain=_EMPTY_CHAIN):
        self.owner = Path(owner).absolute()
        self.source = source
        self.head_path = self.owner.joinpath(*_HEAD)
        if source is not None and source.head is not None:
            self._base_head = source.head
        else:
            size = source.legacy_size if source is not None else 0
            separator = size > 0 and source.read(size - 1, 1) != b'\n'
            self._base_head = {'legacy': [size, legacy_chain],
                               'base': size + separator, 'end': size + separator, 'chain': _EMPTY_CHAIN}
        self._parts = _segment_parts(self._base_head['end'])
        self.segment_path = self.owner.joinpath(*self._parts)

    def publish(self, row):
        start = self._base_head['end']
        if not row.endswith(b'\n') or len(row) > _MAX_RECORD_BYTES or start + len(row) > _MAX_OFFSET:
            raise _source_error('publication_row_extent')
        with open_upload_registry(self.owner) as current:
            stamp = current.stamp if current is not None else None
            if stamp != (self.source.stamp if self.source is not None else None):
                raise _source_error('publication_source_changed')
        if self.source is None or self.source.head is None:
            # 在分段目录创建前先建立识别标记；丢失标记不能把已提交的新代当旧账。
            write_bytes_atomic_beneath(self.owner, _HEAD, json.dumps(self._base_head).encode())
            self._sync_parents(_HEAD, len(_ROOT))
        head = {**self._base_head, 'end': start + len(row), 'tail': start, 'prior_chain': self._base_head['chain'],
                'chain': _extend_chain(self._base_head['chain'], row)}
        write_bytes_atomic_beneath(self.owner, self._parts, row)
        # 分段文件 fsync 后先刷其目录祖先，保证提交头持久时分段路径也可恢复。
        self._sync_parents(self._parts, len(_HEAD))
        write_bytes_atomic_beneath(self.owner, _HEAD, json.dumps(head).encode())
        self._rebind(start)

    def _sync_parents(self, parts, floor):
        if _supports_dir_fd():
            for stop in range(len(parts) - 2, floor - 1, -1):
                fd = open_directory_beneath(self.owner, parts[:stop], require_dir_fd=True)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

    def retirement(self, record, proof):
        """计划撤回已验证的准确上传，保留并发追加的其它分段。"""
        if (self.source.head is not None and self.source.head.get('tail') == proof.offset
                and proof.offset + proof.length == self.source.stamp[2]):
            head = {key: self._base_head[key] for key in ('legacy', 'base')}
            head.update(end=proof.offset, chain=self._base_head['prior_chain'])
            payload = json.dumps(head).encode()
            parts = _segment_parts(proof.offset)

            def remove_tail():
                if not self.source.matches():
                    raise _source_error('retirement_source_changed')
                write_bytes_atomic_beneath(self.owner, _HEAD, payload)
                unlink_file_beneath(self.owner, parts)

            return self.owner.joinpath(*parts), 0, len(payload), remove_tail
        row = json.dumps({'schema_version': _RETIRED_SCHEMA, 'artifact_id': record.artifact_id,
                          'sha256': record.sha256}, separators=(',', ':')).encode() + b'\n'
        return self.segment_path, len(row), _UPLOAD_REGISTRY_HEAD_MAX_BYTES, lambda: self.publish(row)

    def _rebind(self, start):
        # 旧 EOF 末行若缺换行，其投影长度须重建。其它规范前缀直接保留原水位。
        if self.source is None or (self.source.head is None and start != self.source.legacy_size):
            return
        try:
            with open_upload_registry(self.owner) as current, OwnerReadIndex(self.owner).upload_registry_transaction() as db:
                bound = _bound_checkpoint(db, self.source.stamp)
                if current is None or bound is None:
                    return
                watermark, receipt, pending = bound
                watermark.update(st_dev=current.stamp[0], st_ino=current.stamp[1])
                receipt['source_stamp'] = list(current.stamp)
                _write_checkpoint(db, watermark, receipt, pending, current.stamp[2])
        except (OSError, ValueError, sqlite3.Error, OwnerReadUnavailable, HostAPIError) as error:
            logging.getLogger(__name__).warning(
                'UPLOAD_PROJECTION_REBIND_FAILED canonical_registry_committed=true error_type=%s '
                'next_action=rebuild_on_next_lookup', type(error).__name__)


def lookup_business_upload(
    owner_home,
    artifact_id,
    *,
    max_bytes=2 * 1024 * 1024,
    writer_locked=False,
    max_steps=_UPLOAD_REGISTRY_STEPS_COUNT,
    max_total_bytes=None,
    return_pending=False,
    max_record_bytes=None,
    verify_publication_tail=False,
    _version_ref=None,
):
    """在原请求预算内推进共享水位；完整覆盖后按主键取址并复核原行。"""
    owner = Path(owner_home).absolute()
    if type(max_bytes) is not int or max_bytes < 1 or max_bytes > 2 * 1024 * 1024:
        raise ValueError('business registry block budget out of range')
    if (
        type(max_steps) is not int
        or isinstance(max_steps, bool)
        or not 1 <= max_steps <= _UPLOAD_REGISTRY_STEPS_COUNT
    ):
        raise ValueError('business registry step budget out of range')
    if max_total_bytes is not None and (
        type(max_total_bytes) is not int
        or isinstance(max_total_bytes, bool)
        or max_total_bytes < 1
        or max_total_bytes > max_bytes * _UPLOAD_REGISTRY_STEPS_COUNT
    ):
        raise ValueError('business registry total byte budget out of range')
    if type(return_pending) is not bool:
        raise ValueError('invalid return_pending')
    if verify_publication_tail and (not writer_locked or max_total_bytes is not None):
        raise ValueError('publication tail verification requires a writer lock and no reader byte budget')
    if max_record_bytes is not None and (
        type(max_record_bytes) is not int
        or isinstance(max_record_bytes, bool)
        or max_record_bytes < 1
        or max_record_bytes > _MAX_RECORD_BYTES
    ):
        raise ValueError('business registry record byte budget out of range')
    record_limit = _MAX_RECORD_BYTES if max_record_bytes is None else max_record_bytes
    # 空 Owner 不为只读查 ID 创建 canonical 目录。
    if not upload_registry_exists(owner):
        return UploadLookup(None, 0, None)
    boundary = nullcontext() if writer_locked else locked_private_directory(
        owner, relative_parts=_ROOT, lock_name='.business-artifacts.lock')
    with boundary, open_upload_registry(owner) as source:
        if source is None:
            return UploadLookup(None, 0, None)
        stamp = source.stamp
        conflict = None
        try:
            with OwnerReadIndex(owner).upload_registry_transaction() as db:
                watermark, progressed, legacy_chain = _advance(
                    db, source, max_bytes=max_bytes, max_steps=max_steps,
                    max_total_bytes=max_total_bytes, record_limit=record_limit,
                )
                offset = watermark['offset']
                if not source.matches():
                    raise _host_error('HOST_NOT_READY', 503, reason='source_changed',
                        message='原上传登记在核验期间变化；未读取内容，请对同一ID继续核验。')
                if offset == stamp[2]:
                    if verify_publication_tail and not progressed:
                        source.verify_tail()
                    if _version_ref is not None:
                        ids = db.execute(
                            'SELECT artifact_id FROM ori_upload_versions WHERE version_ref=? LIMIT 2',
                            (_version_ref,),
                        ).fetchall()
                        if len(ids) > 1:
                            raise _host_error('STATE_CONFLICT', 409, reason='ambiguous_version',
                                message='原上传登记有多个产物使用此版本引用；请核对原登记后重新读取。')
                        artifact_id = ids[0][0] if ids else None
                    hit = db.execute(
                        'SELECT byte_offset,length,row_sha,generation FROM ori_upload_registry WHERE artifact_id=?',
                        (artifact_id,),
                    ).fetchone()
                    if hit is None:
                        return UploadLookup(None, stamp[2], None, source_stamp=stamp, legacy_chain=legacy_chain)
                    pos, length, row_sha, generation = hit
                    proof = RegistryRecordProof(str(owner), artifact_id, stamp, pos, length, row_sha, _SEAL)
                    try:
                        if generation != watermark['generation'] or not _valid_extent(proof):
                            raise _invalid_proof()
                        if max_total_bytes is not None:
                            if length > max_total_bytes:
                                raise _line_budget(pos, max_total_bytes)
                            if progressed + length > max_total_bytes:
                                proof = None
                        if proof is not None:
                            record = _verify_row(source, proof)
                            if _version_ref is not None and record.metadata.get('version_ref') != _version_ref:
                                raise _invalid_proof()
                            if record.schema_version == _RETIRED_SCHEMA:
                                return UploadLookup(None, stamp[2], None, source_stamp=stamp, legacy_chain=legacy_chain)
                            return UploadLookup(record, stamp[2], proof, source_stamp=stamp, legacy_chain=legacy_chain)
                    except HostAPIError as error:
                        if error.code not in {'STATE_CONFLICT', 'STORE_UNAVAILABLE'}:
                            raise
                        # 保留原失败并撤销覆盖证明，下次按原始登记重建。
                        db.execute('DELETE FROM ori_meta WHERE key IN (?,?)', (_WATERMARK, _RECEIPT))
                        conflict = error
        except OwnerReadUnavailable as error:
            reason = error.coverage['reason']
            raise _host_error('HOST_NOT_READY', 503, reason=reason,
                message=f'上传登记索引暂不可用（{reason}）；未读取内容，请对同一ID重试或核对所有者读索引。') from error
        if conflict is not None:
            raise conflict
        if return_pending:
            return UploadLookup(None, stamp[2], None, pending=True, watermark=offset, source_stamp=stamp)
        error = _host_error(
            'HOST_NOT_READY', 503, reason='scan_in_progress',
            message=(f'原上传登记核验可续：本次推进{progressed}字节，共享水位 offset={offset}/{stamp[2]}；'
                     '未读取内容，请保持同一artifact_id原参数再次调用，不重传或换ID。'),
        )
        error.registry_watermark = offset
        raise error


def lookup_business_upload_version(owner, version_ref):
    return lookup_business_upload(owner, None, _version_ref=version_ref).record


def _invalid_proof():
    return HostAPIError('STATE_CONFLICT', 409,
        message='原登记页证明失效；未读取内容，请用同一正式资产版本从首读重取，不扩大范围。')


def _valid_extent(proof):
    return (
        type(proof.offset) is int and proof.offset >= 0
        and type(proof.length) is int and 0 < proof.length <= _MAX_RECORD_BYTES
        and proof.offset + proof.length <= proof.source_stamp[2]
        and isinstance(proof.sha256, str)
    )


def _verify_row(source, proof):
    if not _valid_extent(proof):
        raise _invalid_proof()
    if source.stamp != proof.source_stamp:
        raise HostAPIError('STATE_CONFLICT', 409,
            message='原上传登记已换代；未读取内容，请保持同一资产版本从首读重新核验。')
    raw = source.read(proof.offset, proof.length)
    if (len(raw) != proof.length or hashlib.sha256(raw).hexdigest() != proof.sha256
            or not source.matches()):
        raise HostAPIError('STATE_CONFLICT', 409,
            message='原上传登记行已改变；未读取内容，请核对原资产版本并从首读重新核验。')
    try:
        record = _record_from_payload(json.loads(raw.decode('utf-8')))
    except (ValueError, TypeError) as error:
        raise _invalid_proof() from error
    if record is None or record.artifact_id != proof.artifact_id:
        raise _invalid_proof()
    return record


def verify_record_proof(owner_home, proof):
    """续页只复核原登记确切行与源代；调用方仍须重验资产归属、版本及正文块。"""
    owner = Path(owner_home).absolute()
    if (not isinstance(proof, RegistryRecordProof) or proof._seal is not _SEAL
            or proof.owner != str(owner)):
        raise _invalid_proof()
    try:
        with open_upload_registry(owner) as source:
            if source is None:
                raise _invalid_proof()
            return _verify_row(source, proof)
    except (OSError, ValueError, HostAPIError) as error:
        if isinstance(error, HostAPIError) and error.code == 'STATE_CONFLICT':
            raise
        raise _invalid_proof() from error
