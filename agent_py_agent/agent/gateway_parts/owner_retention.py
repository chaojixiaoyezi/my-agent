# LLM: 空闲实例回收不写终态；旧回执只在原T核结算后复制到不可变段，默认维护保留原件，不替代业务权威。
# 模块用途: 回收空闲IM实例，并按预算安全封存同一Gateway的已结算旧回执。
from __future__ import annotations

import base64
import errno
import gc
import hashlib
import json
import math
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    open_directory_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..common.request_execution_ports import (
    RequestExecutionContextUnavailable,
    RequestExecutionOutcomeUncertainError,
)
from ..common.tool_write_context import ToolWriteContextUnavailable
from ..contracts.optimization_contracts import require_schema_generation
from ..runtime_errors import DataCorruptionError
from .request_client import supports_sealed_chunk_replay

# 终态回执归档单个源文件允许读取的最大字节数。
_RECEIPT_MAX_FILE_BYTES = 1_048_576
# 终态回执单个不可变归档段允许累积的最大字节数。
_RECEIPT_MAX_SEGMENT_BYTES = 8 * 1_048_576
_RECEIPT_SCANS: OrderedDict = OrderedDict()
# 读路径请求的后台索引重建失败（非选举落败）后，同一 Gateway 根在这么多秒内不再为读者重复调度重建。
_RECEIPT_INDEX_REPAIR_RETRY_SECONDS = 30.0
# Gateway 根 -> [后台重建线程, 最近一次失败的单调时刻]；根只有一两个，不需淘汰。
_RECEIPT_INDEX_REPAIRS: dict[str, list] = {}
_RECEIPT_INDEX_REPAIRS_LOCK = threading.Lock()


class _ReceiptScan:
    def __init__(self, entries, seeking):
        self.entries = entries
        self.seeking = seeking

    def close(self):
        self.entries.close()


# 上下文由有界缓存拥有，完成、错误与逐出时关闭生成器，跨片不丢位置也不无限积累FD。
def _receipt_scan_entries(directory):
    with os.scandir(directory) as entries:
        yield from entries


# LLM: 按候选版本复核在途及磁盘硬事实，异常保留实例；登记与池均重检时刻，不能擦除并发新消息。
# 函数用途: 回收一批已空闲的用户缓存，保留会话、身份、记忆、工具进程和任务文件。
def release_idle_owner_agents(supervisor) -> int:
    from ..owner_wake_discovery import _owner_has_hard_facts

    pool = getattr(supervisor, "_owner_pool", None)
    config = getattr(supervisor._base_agent, "config", None)
    seconds = float(getattr(config, "owner_agent_idle_seconds", 60.0))
    if pool is None or seconds <= 0:
        return 0
    released = 0
    for key, agent, touched in pool.idle_candidates(seconds):
        observed_at = time.monotonic()
        if supervisor._active_threads_for_owner(id(agent)):
            continue
        future = supervisor._curator_inflight.get(id(agent))
        if future is not None and not future.done():
            continue
        home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
        if not home:
            continue
        try:
            if _owner_has_hard_facts(Path(home)):
                continue
        except Exception:  # noqa: BLE001 无法确认事实时保留，不得误当空闲
            continue
        if (supervisor._registry.discard_idle(key, observed_at)
                and pool.evict_idle(key, agent, touched)):
            supervisor._owner_schedulers.pop(id(agent), None)
            released += 1
    if released:
        _trim_heap_after_release(supervisor, seconds)
    return released


# LLM: 只在本轮确实逐出空闲实例后执行，同一 supervisor 每个 owner_agent_idle_seconds 周期最多一次；
#   非 Linux/glibc（无 malloc_trim）或调用失败时静默跳过，回收结果与返回值不变，不读写任何业务状态。
# 函数用途: 先回收被逐出实例的循环引用，再让 glibc 把各 arena 中已释放的整页还给系统（实测 10 个长任务后约 20 MB）。
def _trim_heap_after_release(supervisor, seconds: float) -> None:
    now = time.monotonic()
    if now < float(getattr(supervisor, "_next_heap_trim_at", 0.0) or 0.0):
        return
    supervisor._next_heap_trim_at = now + seconds
    gc.collect()
    trim = _glibc_malloc_trim()
    if trim is not None:
        trim(0)


# 函数用途: 返回 glibc 的 malloc_trim；非 Linux、musl（无此符号）或动态库加载失败时返回 None。
def _glibc_malloc_trim():
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        return getattr(ctypes.CDLL(None), "malloc_trim", None)
    except OSError:
        return None


# LLM: 调用方已持维护锁；仅投影manifest连续序号覆盖的不可变段，完整提交后原子发布，失败不改原段或manifest。
# 函数用途: 从已提交分段重建私有回执定位器，不收录未提交孤儿段。
def _rebuild_receipt_index(paths, index, *, corrupt_identity=None):
    raw = read_bytes_beneath(paths.root, ('archive', 'receipts-manifest.json'),
                             max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
    manifest = json.loads(raw) if raw is not None else {}
    require_schema_generation(manifest)
    sequence, count = manifest.get('next_seq'), manifest.get('segment_count')
    if type(sequence) is not int or type(count) is not int or count < 0 or sequence != count + 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{index.name}.rebuild-', dir=index.parent)
    os.close(descriptor)
    try:
        connection = sqlite3.connect(temporary, timeout=0.05)
        try:
            with connection:
                connection.execute('CREATE TABLE receipts(path TEXT PRIMARY KEY, segment TEXT NOT NULL, offset INTEGER NOT NULL, length INTEGER NOT NULL, digest TEXT NOT NULL)')
                for number in range(1, sequence):
                    segment = f'receipts-seg-{number:012d}.jsonl'
                    encoded = read_bytes_beneath(paths.root, ('archive', segment),
                                                 max_bytes=_RECEIPT_MAX_SEGMENT_BYTES, require_dir_fd=True)
                    if not encoded or not encoded.endswith(b'\n'):
                        raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
                    offset, records = 0, 0
                    for line in encoded.splitlines(keepends=True):
                        record = json.loads(line)
                        require_schema_generation(record)
                        body = base64.b64decode(record['body'], validate=True)
                        relative, digest = record['path'], record['digest']
                        if (type(relative) is not str or not Path(relative).parts or Path(relative).is_absolute()
                                or str(Path(relative)) != relative or '..' in Path(relative).parts
                                or len(body) > _RECEIPT_MAX_FILE_BYTES or len(line) > 2 * _RECEIPT_MAX_FILE_BYTES
                                or hashlib.sha256(body).hexdigest() != digest):
                            raise DataCorruptionError('gateway_archive_record_hash_mismatch')
                        connection.execute('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)',
                                           (relative, segment, offset, len(line), digest))
                        offset += len(line)
                        records += 1
                    if number == sequence - 1:
                        expected = {'name': segment, 'bytes': len(encoded), 'records': records,
                                    'sha256': hashlib.sha256(encoded).hexdigest()}
                        if any(manifest['last_segment'].get(key) != value for key, value in expected.items()):
                            raise DataCorruptionError('gateway_archive_segment_manifest_mismatch')
        finally:
            connection.close()
        if index.is_symlink() or index.parent.is_symlink():
            raise DataCorruptionError('gateway_archive_index_symlink')
        if corrupt_identity is not None:
            _quarantine_receipt_index(paths, index, corrupt_identity)
        os.replace(temporary, index)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DataCorruptionError('gateway_archive_segment_invalid') from exc
    finally:
        Path(temporary).unlink(missing_ok=True)


def _quarantine_receipt_index(paths, index, expected_identity):
    """原维护锁内保留确认损坏的派生库族；不打开主库 FD，不碰规范分段。"""
    from ..io.sqlite_probe import _require_no_local_database_handles

    _require_no_local_database_handles(index)
    parent = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
    day = destination = -1
    try:
        sources = []
        for suffix in ('-wal', '-shm', '-journal', ''):
            name = index.name + suffix
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not suffix:
                    raise BlockingIOError('receipt index disappeared before quarantine') from None
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_QUARANTINE_UNSAFE: require owned single-link regular index family; effect_outcome=not_started; next_action=inspect index paths')
            identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
            if not suffix and identity != expected_identity:
                raise BlockingIOError('receipt index changed before quarantine')
            sources.append((name, identity))
        day = open_directory_beneath(paths.root, ('archive', 'receipts-index-quarantine',
            time.strftime('%Y-%m-%d', time.gmtime())), create=True, mode=0o700, require_dir_fd=True)
        token = uuid.uuid4().hex
        os.mkdir(token, mode=0o700, dir_fd=day)
        destination = os.open(token, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=day)
        for name, identity in sources:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != identity:
                raise BlockingIOError('receipt index family changed before quarantine')
            os.rename(name, name, src_dir_fd=parent, dst_dir_fd=destination)
        os.fsync(destination)
        os.fsync(parent)
    finally:
        for descriptor in (destination, day, parent):
            if descriptor >= 0:
                os.close(descriptor)


# LLM: 正常读不取维护锁；缺库/缺schema时非阻塞竞选，锁内重核，写者必须已持同一维护锁。
# 函数用途: 打开同一Gateway归档索引，必要时从已提交段一次性恢复定位投影。
def _receipt_index(paths, *, writable=False, no_repair=False, connection=None):
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    if index.is_symlink() or index.parent.is_symlink():
        raise DataCorruptionError('gateway_archive_index_symlink')
    if no_repair and not index.exists():
        raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_UNAVAILABLE: missing index; effect_outcome=not_started; next_action=run authorized archive maintenance')
    if index.exists():
        from ..io.sqlite_probe import require_plain_sqlite_files
        require_plain_sqlite_files(index, beneath=paths.root)
        info = index.lstat()
        identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
        try:
            connection = connection or sqlite3.connect(index.absolute().as_uri() + ('?mode=rw' if writable else '?mode=ro'),
                                         uri=True, timeout=0.05)
            columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            code = getattr(error, 'sqlite_errorcode', None)
            if type(code) is not int or code & 0xFF not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                raise
            if no_repair or not writable:
                raise DataCorruptionError(f'GATEWAY_ARCHIVE_INDEX_CORRUPT: sqlite_code={code}; effect_outcome=not_started; next_action=run authorized archive maintenance') from error
            if not (index.parent / 'receipts-manifest.json').exists():
                raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_REBUILD_SOURCE_UNAVAILABLE: committed manifest missing; effect_outcome=not_started; next_action=preserve index and inspect canonical archive') from error
            # 先完整核验并构建规范分段投影，再隔离坏库并发表；重建失败不动原坏证据。
            _rebuild_receipt_index(paths, index, corrupt_identity=identity)
            return sqlite3.connect(index.absolute().as_uri() + '?mode=rw', uri=True, timeout=0.05)
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        if {'path', 'segment', 'offset', 'length', 'digest'} <= columns:
            return connection
        connection.close()
        if no_repair:
            raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_UNAVAILABLE: incompatible schema; effect_outcome=not_started; next_action=run authorized archive maintenance')
    if (index.parent / 'receipts-manifest.json').exists():
        if writable:
            _rebuild_receipt_index(paths, index)
        else:
            with locked_json_path(index.parent / 'receipts-maintenance', blocking=False):
                _receipt_index(paths, writable=True).close()
        return sqlite3.connect(index.absolute().as_uri() + ('?mode=rw' if writable else '?mode=ro'),
                               uri=True, timeout=0.05)
    if not index.exists():
        if not writable:
            raise DataCorruptionError('gateway_archive_index_missing')
        descriptor = os.open(index, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.close(descriptor)
    connection = sqlite3.connect(str(index) if writable else index.absolute().as_uri() + '?mode=ro',
                                 uri=not writable, timeout=0.05)
    if writable:
        connection.execute('CREATE TABLE IF NOT EXISTS receipts(path TEXT PRIMARY KEY, segment TEXT NOT NULL, offset INTEGER NOT NULL, length INTEGER NOT NULL, digest TEXT NOT NULL)')
    return connection


# LLM: 查段前校验规范相对路径和有界长度，FD逐层nofollow；记录path及正文hash必须与索引一致。
# 函数用途: 从已提交分段中准确读取原文件字节，不全段扫描或创建热文件。
def lookup_sealed_receipt(paths, relative: str, *, no_repair: bool = False) -> bytes | None:
    parts = Path(relative).parts
    if not parts or any(part in ('..', '.') for part in parts) or Path(relative).is_absolute():
        raise ValueError('invalid_gateway_receipt_path')
    manifest = paths.root / 'archive' / 'receipts-manifest.json'
    try:
        manifest_info = manifest.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(manifest_info.st_mode) or manifest_info.st_nlink != 1:
        raise DataCorruptionError('gateway_archive_manifest_not_single_link_regular')
    from contextlib import ExitStack

    from ..io.readonly_sqlite import readonly_sqlite_connection
    try:
        with ExitStack() as reads:
            existing = reads.enter_context(readonly_sqlite_connection(
                paths.root / 'archive' / 'receipts-index.sqlite3', blocking=False,
                require_private_directory=False)) if no_repair else None
            connection = _receipt_index(paths, no_repair=no_repair, connection=existing)
            try:
                row = connection.execute('SELECT segment,offset,length,digest FROM receipts WHERE path=?', (relative,)).fetchone()
            finally:
                if existing is None:
                    connection.close()
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, 'sqlite_errorcode', None)
        if type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise BlockingIOError(errno.EAGAIN, 'gateway_archive_index_busy') from exc
        raise DataCorruptionError('gateway_archive_index_query_unavailable') from exc
    if row is None:
        return None
    segment, offset, length, digest = row
    if (not isinstance(segment, str) or not isinstance(digest, str)
            or Path(segment).name != segment or not segment.startswith('receipts-seg-')
            or type(offset) is not int or offset < 0 or type(length) is not int
            or not 0 < length <= 2 * _RECEIPT_MAX_FILE_BYTES):
        raise DataCorruptionError('gateway_archive_index_invalid')
    directory = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
    descriptor = -1
    try:
        descriptor = os.open(segment, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise DataCorruptionError('gateway_archive_segment_not_single_link_regular')
        os.lseek(descriptor, offset, os.SEEK_SET)
        encoded = bytearray()
        while len(encoded) < length:
            block = os.read(descriptor, length - len(encoded))
            if not block:
                break
            encoded.extend(block)
        after = os.fstat(descriptor)
        if (len(encoded) != length or after.st_nlink != 1
                or (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
            raise DataCorruptionError('gateway_archive_segment_changed_during_read')
        record = json.loads(encoded)
        if not isinstance(record, dict) or not isinstance(record.get('body'), str):
            raise DataCorruptionError('gateway_archive_record_shape_invalid')
        require_schema_generation(record)
        body = base64.b64decode(record['body'], validate=True)
        if (len(body) > _RECEIPT_MAX_FILE_BYTES or record.get('path') != relative
                or record.get('digest') != digest or hashlib.sha256(body).hexdigest() != digest):
            raise DataCorruptionError('gateway_archive_record_hash_mismatch')
        return body
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory)


# LLM: 只读判定：已提交 manifest 存在、而索引缺失或表结构不兼容（空库、无表、缺列）才算可由重建恢复；
#   打不开或页损坏属于损坏，只由授权封存维护隔离后重建，读者不得请求。
# 函数用途: 判断收据索引是否处于可由后台重建恢复的缺失/不兼容状态。
def _receipt_index_rebuildable(paths) -> bool:
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    if not (index.parent / 'receipts-manifest.json').exists() or index.is_symlink():
        return False
    if not index.exists():
        return True
    try:
        connection = sqlite3.connect(index.absolute().as_uri() + '?mode=ro', uri=True, timeout=0.05)
        try:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
        finally:
            connection.close()
    except sqlite3.DatabaseError:
        return False
    return not {'path', 'segment', 'offset', 'length', 'digest'} <= columns


# LLM: 2.4 读路径不修索引：只把重建交给单飞后台线程，与封存维护共用 receipts-maintenance 选举锁（忙即让给持锁者）。
#   返回 True 表示重建已在进行或刚调度（读者按“重建中”可重试）；近期重建失败或不属可重建状态返回 False，读者保留原错误。
# 函数用途: 为读路径请求一次异步收据索引重建。
def request_receipt_index_repair(paths) -> bool:
    if not _receipt_index_rebuildable(paths):
        return False
    key = str(paths.root.absolute())
    with _RECEIPT_INDEX_REPAIRS_LOCK:
        state = _RECEIPT_INDEX_REPAIRS.setdefault(key, [None, None])
        worker, failed_at = state
        if worker is not None and worker.is_alive():
            return True
        if failed_at is not None and time.monotonic() - failed_at < _RECEIPT_INDEX_REPAIR_RETRY_SECONDS:
            return False
        worker = threading.Thread(target=_repair_receipt_index, args=(paths, state),
                                  name='gateway-receipt-index-repair', daemon=True)
        state[0] = worker
        worker.start()
    return True


# 函数用途: 后台线程体：持维护选举锁重建索引；落败让给持锁者，其它失败记时以免读者轮询时反复重建。
def _repair_receipt_index(paths, state):
    failed = None
    try:
        with locked_json_path(paths.root / 'archive' / 'receipts-maintenance', blocking=False):
            _receipt_index(paths, writable=True).close()
    except BlockingIOError:
        pass
    except Exception:  # noqa: BLE001 重建失败只延后重试，原坏证据由 _rebuild_receipt_index 自己保留
        failed = time.monotonic()
    with _RECEIPT_INDEX_REPAIRS_LOCK:
        state[1] = failed


# LLM: 只核规范路径在已提交封存索引中是否存在，不读段正文；索引损坏原样失败关闭，不能当作不存在。
# 函数用途: 以同一归档定位器和一次主键查询判断封存回执是否存在。
def sealed_receipt_exists(paths, relative: str) -> bool:
    parts = Path(relative).parts
    if not parts or any(part in ('..', '.') for part in parts) or Path(relative).is_absolute():
        raise ValueError('invalid_gateway_receipt_path')
    if not (paths.root / 'archive' / 'receipts-manifest.json').exists():
        return False
    try:
        connection = _receipt_index(paths)
        try:
            return connection.execute('SELECT 1 FROM receipts WHERE path=?', (relative,)).fetchone() is not None
        finally:
            connection.close()
    except sqlite3.DatabaseError as exc:
        # SQLite 打开或查询损坏库也必须沿数据损坏通道上报，不能让调用方误判为未终态。
        raise DataCorruptionError('gateway_archive_index_invalid') from exc


# 函数用途: 原件优先判断终态存在；原件缺失时才查同一 Gateway 的封存索引。
def gateway_terminal_exists(paths, name: str) -> bool:
    if (paths.terminal / name).is_file():
        return True
    return sealed_receipt_exists(paths, str((paths.terminal / name).relative_to(paths.root)))


def _loose_terminal_chunks(paths, request_id):
    return (folder / f'{request_id}.chunks.jsonl' for folder in (paths.done, paths.failed, paths.responses))


def _remove_reconciled_archived_chunks(paths, request_id, row, chunks):
    from .io import gateway_terminal_references_drained

    if not supports_sealed_chunk_replay(row) or not gateway_terminal_references_drained(paths, request_id, row):
        return 0
    removed = 0
    for candidate in chunks:
        parts = candidate.relative_to(paths.root).parts
        loose = read_bytes_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
        if loose is None or lookup_sealed_receipt(paths, '/'.join(parts), no_repair=True) != loose:
            continue
        directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
        try:
            os.unlink(parts[-1], dir_fd=directory)
        finally:
            os.close(directory)
        removed += 1
    return removed


def retire_archived_gateway_turn_locks_slice(paths, *, before, max_entries, max_ms, resume_after=''):
    """只从现有归档主键续读，按确切原终态持有原 inode 后逐个清退。"""
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from .io import (
        gateway_lock_writers_drained,
        retire_gateway_turn_transition,
        try_gateway_turn_transition,
    )

    result = {'scanned_entries': 0, 'retired_locks': 0, 'retired_chunks': 0, 'complete': False,
              'resume_after': resume_after, 'errors': []}
    archive = paths.root / 'archive'
    if not gateway_lock_writers_drained(paths) or not (archive / 'receipts-manifest.json').exists():
        return {**result, 'complete': True, 'resume_after': ''}
    if max_entries <= 0 or max_ms <= 0:
        return result
    deadline = time.monotonic() + max_ms / 1000
    prefix = paths.terminal.relative_to(paths.root).as_posix() + '/'
    upper = prefix[:-1] + '0'
    start = resume_after if resume_after.startswith(prefix) else prefix
    try:
        with readonly_sqlite_connection(archive / 'receipts-index.sqlite3', blocking=False, deadline=deadline,
                                        require_private_directory=False) as connection:
            entries = connection.execute(
                'SELECT path FROM receipts WHERE path > ? AND path < ? ORDER BY path LIMIT ?',
                (start, upper, max_entries + 1),
            ).fetchall()
        for (relative,) in entries[:max_entries]:
            if time.monotonic() >= deadline:
                return result
            result['scanned_entries'] += 1
            result['resume_after'] = relative
            filename = relative[len(prefix):]
            if not filename.endswith('.json') or Path(filename).name != filename:
                continue
            request_id = filename.removesuffix('.json')
            with try_gateway_turn_transition(paths, request_id, create=False) as acquired:
                if acquired:
                    raw = lookup_sealed_receipt(paths, relative, no_repair=True)
                    row = json.loads(raw) if raw is not None else None
                    if _aged_archived_terminal(row, request_id, before) and retire_gateway_turn_transition(paths, request_id):
                        result['retired_locks'] += 1
            chunks = tuple(candidate for candidate in _loose_terminal_chunks(paths, request_id)
                           if os.path.lexists(candidate))
            if not chunks or time.monotonic() >= deadline:
                continue
            raw = lookup_sealed_receipt(paths, relative, no_repair=True)
            row = json.loads(raw) if raw is not None else None
            if not _aged_archived_terminal(row, request_id, before) or not supports_sealed_chunk_replay(row):
                continue
            # 已从归档验证终态才打开回放门；T已退役时只使用固定回放门。
            with try_gateway_turn_transition(paths, request_id) as acquired:
                if acquired and lookup_sealed_receipt(paths, relative, no_repair=True) == raw:
                    result['retired_chunks'] += _remove_reconciled_archived_chunks(paths, request_id, row, chunks)
        if len(entries) <= max_entries:
            result.update(complete=True, resume_after='')
    except (OSError, ValueError, sqlite3.DatabaseError, DataCorruptionError) as exc:
        result['errors'].append({'error_type': type(exc).__name__, 'reason': 'archived_turn_lock_proof_unavailable'})
    return result


def _aged_archived_terminal(row, request_id, before):
    if not isinstance(row, dict):
        return False
    completed = row.get('completed_at')
    return (row.get('id') == request_id and row.get('schema_version') == 'gateway_terminal_request.v1'
            and row.get('turn_phase') == 'closed' and type(completed) in (int, float)
            and math.isfinite(completed) and 0 < completed < before)


# 仅供发布前按单条记录隔离超大源文件，不得用于掩盖段发表、索引或系统调用错误。
class _ReceiptSourceDeferred(Exception):
    def __init__(self, request_id: str, reason: str, relative: str) -> None:
        super().__init__(reason)
        self.request_id = request_id
        self.reason = reason
        self.relative = relative


# LLM: 原terminal schema、指纹、投影stamp与settlement事实共同准入；未知/在途/年轻对象一律保留。
# 函数用途: 在原请求T内捕获一组可封存文件的准确前像。
def _receipt_bundle(paths, canonical, before):
    from .io import validated_gateway_request_fingerprint
    from .recovery import _terminal_projection_marker_matches, _terminal_projection_marker_path

    key = canonical.stem
    if (paths.inbox / canonical.name).exists() or (paths.processing / canonical.name).exists():
        return None
    relative = canonical.relative_to(paths.root)
    try:
        raw = read_bytes_beneath(paths.root, relative.parts, max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
    except ValueError as exc:
        raise _ReceiptSourceDeferred(key, 'source_exceeds_read_limit', str(relative)) from exc
    if raw is None:
        return None
    try:
        row = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(row, dict):
        return None
    ended = row.get('completed_at')
    if (row.get('id') != key or row.get('schema_version') != 'gateway_terminal_request.v1'
            or row.get('turn_phase') != 'closed' or row.get('status') not in ('done', 'completed', 'failed', 'cancelled', 'interrupted')
            or type(ended) not in (int, float) or not math.isfinite(ended) or ended >= before
            or any(row.get(name) for name in ('execution_unknown', 'replay_pending', 'outbox_pending', 'delivery_pending', 'unconsumed'))
            or not _terminal_projection_marker_matches(paths, canonical)):
        return None
    validated_gateway_request_fingerprint(row, key)
    candidates = [canonical, paths.done / canonical.name, paths.failed / canonical.name,
                  paths.responses / canonical.name, _terminal_projection_marker_path(paths, key)]
    candidates.extend(_loose_terminal_chunks(paths, key))
    bundle = []
    for path in candidates:
        relative = path.relative_to(paths.root)
        try:
            raw = read_bytes_beneath(paths.root, relative.parts, max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
        except ValueError as exc:
            raise _ReceiptSourceDeferred(key, 'source_exceeds_read_limit', str(relative)) from exc
        if raw is not None:
            bundle.append((str(relative), raw))
    return key, bundle


# LLM: 段先fsync发布，再manifest，最后一次SQLite事务发布全部定位；任何失败之前不删原件。
# 函数用途: 将本拍多请求准确前像合并为一份不可变私有段。
def _publish_receipt_segment(paths, bundles):
    manifest_path = paths.root / 'archive' / 'receipts-manifest.json'
    raw = read_bytes_beneath(paths.root, ('archive', manifest_path.name), max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
    manifest = json.loads(raw) if raw is not None else {'schema_generation': 1, 'next_seq': 1, 'segment_count': 0}
    require_schema_generation(manifest)
    sequence = manifest['next_seq']
    if type(sequence) is not int or sequence < 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    segment = f'receipts-seg-{sequence:012d}.jsonl'
    existing = read_bytes_beneath(paths.root, ('archive', segment), max_bytes=_RECEIPT_MAX_SEGMENT_BYTES, require_dir_fd=True)
    encoded, index_rows = bytearray(), []
    for key, bundle in bundles:
        for relative, body in bundle:
            digest = hashlib.sha256(body).hexdigest()
            record = {'schema_generation': 1, 'path': relative, 'request_id': key, 'digest': digest,
                      'body': base64.b64encode(body).decode('ascii')}
            line = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
            index_rows.append((relative, segment, len(encoded), len(line), digest))
            encoded.extend(line)
    if len(encoded) > _RECEIPT_MAX_SEGMENT_BYTES:
        raise ValueError('gateway_receipt_segment_budget_exceeded')
    if existing is not None and existing != bytes(encoded):
        raise DataCorruptionError('gateway_archive_unindexed_segment_conflict')
    if existing is None:
        write_bytes_atomic_beneath(paths.root, ('archive', segment), bytes(encoded))
    manifest['segment_count'] = manifest.get('segment_count', 0) + 1
    manifest['last_segment'] = {'name': segment, 'bytes': len(encoded), 'records': len(index_rows),
                               'sha256': hashlib.sha256(encoded).hexdigest()}
    manifest['next_seq'] = sequence + 1
    write_bytes_atomic_beneath(paths.root, ('archive', manifest_path.name), json.dumps(manifest, sort_keys=True).encode())
    connection = _receipt_index(paths, writable=True)
    try:
        with connection:
            connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', index_rows)
    finally:
        connection.close()


# LLM: 删除前重核所有原件字节且逐层FD不跟链接；索引已发布但原件变化时保留整组，不覆盖新数据。
# 函数用途: 安全移除已确认落入段的松散文件，并将旁车留给带宽限的既有维护扫描。
def _remove_sealed_bundle(paths, bundle, *, remove_chunks=False):
    for relative, before in bundle:
        parts = Path(relative).parts
        current = read_bytes_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
        if current != before or lookup_sealed_receipt(paths, relative) != before:
            return False
    for relative, before in bundle:
        # 旧 CLI/TUI 可能继续按松散路径拉取；支持封存读取的调用者也可读已核验段。
        if not remove_chunks and relative.endswith(".chunks.jsonl"):
            continue
        parts = Path(relative).parts
        directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
        try:
            os.unlink(parts[-1], dir_fd=directory)
        finally:
            os.close(directory)
    return True


# LLM: 每根目录只保留有界scandir句柄；句柄被换出或重启后从头枚举，按调用方持久化的名字锚点跳过本轮已检条目，
#   锚点消失则本拍不算走完、下拍从头；只有常规.json候选计入条数，锁旁车只做名字过滤；跳过段只比名字不计时。
#   生产接线传remove_loose=True（读口已切换到封存索引）；False仅供只封存不删原件的诊断/测试调用。
#   已提交manifest的定位器先在同一维护锁下恢复；无新候选也能自愈，缺分段继续失败关闭。
# 函数用途: 在总候选/时间/字节预算内封存一片原终态回执。
def seal_gateway_receipts_slice(paths, *, before: float, max_entries: int = 128, max_ms: float = 50,
                                max_bytes: int = 4 * 1_048_576, remove_loose: bool = True,
                                resume_after: str = '') -> dict:
    from .io import (
        gateway_lock_writers_drained,
        gateway_terminal_references_drained,
        retire_gateway_turn_transition,
    )
    from .multiprocess_processing_recovery import processing_metadata_scope

    if (type(max_entries) is not int or max_entries < 1 or type(max_bytes) is not int or max_bytes < 1
            or type(max_ms) not in (int, float) or not math.isfinite(max_ms) or max_ms <= 0
            or type(before) not in (int, float) or not math.isfinite(before) or type(resume_after) is not str):
        raise ValueError('invalid_gateway_receipt_budget')
    result = {'sealed_requests': 0, 'archived_requests': 0, 'scanned_entries': 0, 'bytes': 0,
              'deferred_requests': [], 'errors': [], 'complete': False, 'resume_after': ''}
    if not paths.terminal.is_dir() and not (paths.root / 'archive' / 'receipts-manifest.json').exists():
        return {**result, 'complete': True}
    deadline = time.monotonic() + max_ms / 1000
    anchor = paths.root / 'archive' / 'receipts-maintenance'
    with locked_json_path(anchor):
        if (anchor.parent / 'receipts-manifest.json').exists():
            _receipt_index(paths, writable=True).close()
        if not paths.terminal.is_dir():
            return {**result, 'complete': True}
        identity = str(paths.root.absolute())
        scan = _RECEIPT_SCANS.get(identity)
        if scan is None:
            scan = _ReceiptScan(_receipt_scan_entries(paths.terminal), resume_after)
            _RECEIPT_SCANS[identity] = scan
        iterator, seeking = scan.entries, scan.seeking
        _RECEIPT_SCANS.move_to_end(identity)
        while len(_RECEIPT_SCANS) > 32:
            _key, old = _RECEIPT_SCANS.popitem(last=False)
            old.close()
        bundles, size, examined, removed = [], 0, [], set()
        try:
            # 恢复锚点有独立固定预算，避免小候选窗口在缓存逐出后永远重扫同一前缀。
            resume_entries = 0
            seen_entries = 0
            while (result['scanned_entries'] < max_entries and seen_entries < max_entries + 256
                   and resume_entries < max_entries + 1024 and time.monotonic() < deadline):
                try:
                    entry = next(iterator)
                except StopIteration:
                    iterator.close()
                    _RECEIPT_SCANS.pop(identity, None)
                    result['complete'] = not seeking
                    if seeking:
                        result['resume_after'] = ''
                    break
                if seeking:
                    resume_entries += 1
                    if entry.name == seeking:
                        seeking = scan.seeking = ''
                    continue
                seen_entries += 1
                examined.append(entry.name)
                if not entry.name.endswith('.json') or not entry.is_file(follow_symlinks=False):
                    continue
                result['scanned_entries'] += 1
                try:
                    with processing_metadata_scope(paths, Path(entry.name).stem):
                        bundle = _receipt_bundle(paths, Path(entry.path), before)
                except _ReceiptSourceDeferred as deferred:
                    result['deferred_requests'].append({
                        'request_id': deferred.request_id,
                        'entry': entry.name,
                        'path': deferred.relative,
                        'reason': deferred.reason,
                    })
                    continue
                if bundle is None:
                    continue
                if not remove_loose and all(
                    lookup_sealed_receipt(paths, relative) == raw for relative, raw in bundle[1]
                ):
                    continue
                weight = sum(len(raw) for relative, raw in bundle[1])
                if weight > _RECEIPT_MAX_SEGMENT_BYTES // 2:
                    result['deferred_requests'].append({
                        'request_id': bundle[0],
                        'entry': entry.name,
                        'path': str(Path(entry.path).relative_to(paths.root)),
                        'reason': 'bundle_exceeds_segment_budget',
                    })
                    continue
                if size + weight > min(max_bytes, _RECEIPT_MAX_SEGMENT_BYTES // 2):
                    examined.pop()
                    result['complete'] = False
                    break
                bundles.append(bundle)
                size += weight
            if bundles:
                _publish_receipt_segment(paths, bundles)
                result['archived_requests'] = len(bundles)
                for key, bundle in bundles:
                    with processing_metadata_scope(paths, key):
                        # 发布是门外长IO；重新取得原T后必须重核在途/结算等保护事实。
                        try:
                            current = _receipt_bundle(paths, paths.terminal / f'{key}.json', before)
                        except _ReceiptSourceDeferred:
                            current = None
                        if not remove_loose or current != (key, bundle):
                            continue
                        terminal_relative = (paths.terminal / f'{key}.json').relative_to(paths.root).as_posix()
                        row = json.loads(dict(bundle)[terminal_relative])
                        has_chunks = any(relative.endswith('.chunks.jsonl') for relative, _ in bundle)
                        chunk_deferred = None
                        if has_chunks:
                            if not supports_sealed_chunk_replay(row):
                                chunk_deferred = 'chunk_reader_drain_unconfirmed'
                            elif not gateway_lock_writers_drained(paths):
                                chunk_deferred = 'chunk_writer_drain_unconfirmed'
                            elif not gateway_terminal_references_drained(paths, key, row):
                                chunk_deferred = 'chunk_reference_drain_unconfirmed'
                        remove_chunks = has_chunks and chunk_deferred is None
                        if _remove_sealed_bundle(paths, bundle, remove_chunks=remove_chunks):
                            result['sealed_requests'] += 1
                            removed.add(f'{key}.json')
                            retire_gateway_turn_transition(paths, key)
                            if chunk_deferred is not None:
                                result['deferred_requests'].append({
                                    'request_id': key, 'entry': f'{key}.json', 'path': terminal_relative,
                                    'reason': chunk_deferred,
                                })
                result['bytes'] = size
            if not result['complete']:
                if seeking and identity in _RECEIPT_SCANS:
                    result['resume_after'] = seeking
                elif not seeking:
                    result['resume_after'] = next((name for name in reversed(examined) if name not in removed), resume_after)
        except (RequestExecutionOutcomeUncertainError, RequestExecutionContextUnavailable,
                ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
            iterator.close()
            _RECEIPT_SCANS.pop(identity, None)
            raise
        except Exception as exc:
            iterator.close()
            _RECEIPT_SCANS.pop(identity, None)
            result['errors'].append({'error_type': type(exc).__name__, 'side_effects_unknown': True})
            result.update(complete=False, resume_after=resume_after)
    return result
