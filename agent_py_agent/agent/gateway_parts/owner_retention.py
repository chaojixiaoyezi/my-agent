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
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from bisect import bisect_right
from collections import OrderedDict
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.json_io import check_io_deadline, locked_json_path
from ..common.memory_headroom import memory_admission_gate
from ..common.nofollow_fs import (
    open_directory_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..contracts.optimization_contracts import require_schema_generation
from ..runtime_errors import DataCorruptionError
from .request_client import supports_sealed_chunk_replay

# S5-7 内存软闸：余量低于放行水位时，空闲至少这么久的非 pinned owner 可以提前按 LRU 逐出（秒）。
OWNER_MEMORY_PRESSURE_IDLE_SECONDS = 15.0
# S5-7 内存软闸：每个保留拍（约 5 秒）最多复核这么多个最冷的空闲 owner（复核含一次持久事实读）。
OWNER_MEMORY_PRESSURE_SCAN_COUNT = 8
# S5-7 内存软闸（B5B）：提前复核后仍须保留的 owner（在途、有持久事实等）这么久之内不再占提前复核名额（秒），
#   否则同一批最冷的保留者每拍都占满名额，后面可逐出的 owner 永远轮不到。
OWNER_MEMORY_PRESSURE_RECHECK_SECONDS = 60.0
# S5-7 内存软闸（B5B）：本拍有提前逐出时，距上次堆归还至少这么久就再归还一次（秒）；平时仍按 owner_agent_idle_seconds 限频。
OWNER_MEMORY_PRESSURE_TRIM_SECONDS = 15.0
# 终态回执归档单个源文件允许读取的最大字节数。
_RECEIPT_MAX_FILE_BYTES = 1_048_576
# 终态回执单个不可变归档段允许累积的最大字节数。
_RECEIPT_MAX_SEGMENT_BYTES = 8 * 1_048_576
_RECEIPT_SCANS: OrderedDict = OrderedDict()
_RECEIPT_SCANS_LOCK = threading.Lock()


class _ReceiptScan:
    def __init__(self, entries, seeking):
        self.entries = entries
        self.seeking = seeking
        self.pending = None

    def __next__(self):
        if self.pending is not None:
            entry, self.pending = self.pending, None
            return entry
        return next(self.entries)

    def close(self):
        self.entries.close()


# 上下文由有界缓存拥有，完成、错误与逐出时关闭生成器，跨片不丢位置也不无限积累FD。
def _receipt_scan_entries(directory):
    with os.scandir(directory) as entries:
        yield from entries


# LLM: 按候选版本复核在途及磁盘硬事实，异常保留实例；登记与池均重检时刻，不能擦除并发新消息。
#   S5-7 内存软闸：共用内存信号（S5-9）显示余量低于放行水位时，再从最冷的空闲非 pinned owner 起按 LRU 提前逐出，
#   空闲下限 OWNER_MEMORY_PRESSURE_IDLE_SECONDS，每拍至多复核 OWNER_MEMORY_PRESSURE_SCAN_COUNT 个，走同一复核与逐出路径；
#   提前复核后保留的 owner 在 OWNER_MEMORY_PRESSURE_RECHECK_SECONDS 内不再占名额（B5B）；本拍有提前逐出时堆归还
#   按更短的 OWNER_MEMORY_PRESSURE_TRIM_SECONDS 限频。闸门未武装或信号未知时不提前逐出。
#   owner_agent_idle_seconds ≤ 0（关闭回收）时两种回收都不做。
# 函数用途: 回收一批已空闲的用户缓存，保留会话、身份、记忆、工具进程和任务文件。
def release_idle_owner_agents(supervisor) -> int:
    from ..owner_wake_discovery import _owner_has_hard_facts

    pool = getattr(supervisor, "_owner_pool", None)
    config = getattr(supervisor._base_agent, "config", None)
    seconds = float(getattr(config, "owner_agent_idle_seconds", 60.0))
    if pool is None or seconds <= 0:
        return 0
    candidates = pool.idle_candidates(seconds)
    released = sum(_release_idle_owner(supervisor, pool, candidate, _owner_has_hard_facts) for candidate in candidates)
    gate = memory_admission_gate()
    examined = {key for key, _agent, _touched in candidates}
    kept = _pressure_kept_owners(supervisor, time.monotonic())
    early = 0
    for candidate in _memory_pressure_candidates(gate, pool, seconds, examined.union(kept)):
        if _release_idle_owner(supervisor, pool, candidate, _owner_has_hard_facts):
            early += 1
        else:
            kept[candidate[0]] = time.monotonic()
    if early:
        gate.note_owner_pressure_evictions(early)
    released += early
    if released:
        _trim_heap_after_release(supervisor, min(seconds, OWNER_MEMORY_PRESSURE_TRIM_SECONDS) if early else seconds)
    return released


# LLM: 每个 supervisor 一份，只由后台保留拍调用（单线程）：键为 owner 键，值为提前复核决定保留它的单调时刻。
#   超过 OWNER_MEMORY_PRESSURE_RECHECK_SECONDS 的项每拍开头剔除；有效期内的键不再作为提前复核候选，
#   所以每个键每个有效期至多登记一次，表长不超过有效期内出现过的空闲 owner 数。常规回收不读也不写这张表。
# 函数用途: 返回剔除过期项后的提前复核保留表（不存在时建一张空表）。
def _pressure_kept_owners(supervisor, now: float) -> dict:
    kept = getattr(supervisor, "_owner_pressure_kept", None)
    if kept is None:
        kept = supervisor._owner_pressure_kept = {}
    for key in [key for key, at in kept.items() if now - at >= OWNER_MEMORY_PRESSURE_RECHECK_SECONDS]:
        del kept[key]
    return kept


# LLM: 原逐条复核原样保留：在途线程、未完成策展、无家目录、持久硬事实为真或读不准都保留实例；登记与池按观察时刻 CAS。
# 函数用途: 复核一个空闲候选并在确认空闲时逐出，返回逐出数（0 或 1）。
def _release_idle_owner(supervisor, pool, candidate, has_hard_facts) -> int:
    key, agent, touched = candidate
    observed_at = time.monotonic()
    if supervisor._active_threads_for_owner(id(agent)):
        return 0
    future = supervisor._curator_inflight.get(id(agent))
    if future is not None and not future.done():
        return 0
    home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    if not home:
        return 0
    try:
        if has_hard_facts(Path(home)):
            return 0
    except Exception:  # noqa: BLE001 无法确认事实时保留，不得误当空闲
        return 0
    if supervisor._registry.discard_idle(key, observed_at) and pool.evict_idle(key, agent, touched):
        supervisor._owner_schedulers.pop(id(agent), None)
        return 1
    return 0


# LLM: 只在共用内存信号确认逼近预算（under_memory_pressure）时给候选；未武装、未知或余量充足都返回空表。
#   候选来自 idle_candidates（只含无人租用的硬实例），按最近使用时刻升序取最冷的若干个，跳过本拍已复核过的；
#   没有可逐出的空闲 owner 时返回空表，压力持续也不会在一拍内反复扫描。
# 函数用途: 返回内存压力下本拍可提前复核的最冷空闲 owner（有上限）。
def _memory_pressure_candidates(gate, pool, seconds: float, examined: set) -> list:
    if gate is None:
        return []
    gate.refresh()
    if not gate.under_memory_pressure():
        return []
    idle = pool.idle_candidates(min(seconds, OWNER_MEMORY_PRESSURE_IDLE_SECONDS))
    coldest = sorted((candidate for candidate in idle if candidate[0] not in examined), key=lambda item: item[2])
    return coldest[:OWNER_MEMORY_PRESSURE_SCAN_COUNT]


# LLM: 只在本轮确实逐出空闲实例后执行；同一 supervisor 距上次归还不足 seconds 秒时跳过。按上次归还时刻判（B5B），
#   不存“下次可归还时刻”：平时传 owner_agent_idle_seconds，内存压力下有提前逐出时传更短的
#   OWNER_MEMORY_PRESSURE_TRIM_SECONDS，常规归还不会把压力下的归还再挡一整个空闲周期。
#   非 Linux/glibc（无 malloc_trim）时连显式全量回收也跳过：那里它只是一次全停顿、不归还任何内存，循环引用留给自动
#   回收；调用失败时静默跳过，回收结果与返回值不变，不读写任何业务状态。
# 函数用途: 先回收被逐出实例的循环引用，再让 glibc 把各 arena 中已释放的整页还给系统（实测 10 个长任务后约 20 MB）。
def _trim_heap_after_release(supervisor, seconds: float) -> None:
    now = time.monotonic()
    last = getattr(supervisor, "_last_heap_trim_at", None)
    if last is not None and now - last < seconds:
        return
    supervisor._last_heap_trim_at = now
    trim = _glibc_malloc_trim()
    if trim is None:
        return
    gc.collect()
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


_RECEIPT_MONTH_DIRECTORY = 'receipts-by-month'
_RECEIPT_SEGMENT_NAME = re.compile(r'receipts-seg-([0-9]{12})[.]jsonl')
_RECEIPT_PARTITION_MONTH = re.compile(r'[0-9]{4}(?:0[1-9]|1[0-2])')


_RECEIPT_STAGING_DIRECTORY = 'receipt-locator-staging'
_RECEIPT_STAGING_FILE = 'unpublished.sqlite3'
_RECEIPT_STAGING_NAMES = (_RECEIPT_STAGING_FILE + '-journal', _RECEIPT_STAGING_FILE)
# 所有者暂存目录逐月清理所用的最早月份序号。
_FIRST_STAGING_MONTH = 1970 * 12


@dataclass(frozen=True)
class GatewayReceiptStagingRetention:
    days: int = 0
    max_entries: int = 0
    max_bytes: int = 0

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.days, self.max_entries, self.max_bytes)):
            raise ValueError('invalid_gateway_receipt_staging_retention')

    @property
    def enabled(self):
        return bool(self.days or self.max_entries or self.max_bytes)


def _staging_family(directory):
    family = {}
    for suffix in ('-wal', '-shm'):
        try:
            os.stat(_RECEIPT_STAGING_FILE + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise DataCorruptionError('gateway_receipt_staging_unexpected_wal')
    for name in _RECEIPT_STAGING_NAMES:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (hasattr(os, 'geteuid') and info.st_uid != os.geteuid())):
            raise DataCorruptionError('gateway_receipt_staging_family_untrusted')
        family[name] = info
    return family


def _unlink_staging_family(directory, family):
    # 持同一封存锁。任一暂存 inode 在核验后改变时整族保留。
    if _staging_family(directory) != family:
        raise BlockingIOError(errno.EAGAIN, 'gateway_receipt_staging_identity_changed')
    for name in family:
        os.unlink(name, dir_fd=directory)
    os.fsync(directory)


def _prepare_receipt_locator_stage(paths, index, staging_time, *, stage_month=None):
    if staging_time is None:
        descriptor, temporary = tempfile.mkstemp(prefix=f'.{index.name}.rebuild-', dir=index.parent)
        os.close(descriptor)
        return Path(temporary)
    month = stage_month or datetime.fromtimestamp(staging_time, timezone.utc).strftime('%Y%m')
    parts = ('archive', _RECEIPT_STAGING_DIRECTORY, month)
    directory = open_directory_beneath(paths.root, parts, create=True, mode=0o700, require_dir_fd=True)
    try:
        family = _staging_family(directory)
        if _RECEIPT_STAGING_FILE not in family:
            if family:
                _unlink_staging_family(directory, family)
            descriptor = os.open(_RECEIPT_STAGING_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
            os.close(descriptor)
    finally:
        os.close(directory)
    return paths.root.joinpath(*parts, _RECEIPT_STAGING_FILE)


def prune_gateway_receipt_staging_slice(paths, policy, *, now, max_entries, max_ms, cursor=None, deadline=None):
    """在既有封存选举锁内，从最近月份起按配置保留从未发表的定位草稿。"""
    result = {'complete': True, 'cursor': {}, 'scanned_entries': 0, 'removed_entries': 0, 'removed_bytes': 0}
    if not policy.enabled:
        return result
    root = paths.root / 'archive' / _RECEIPT_STAGING_DIRECTORY
    if not root.exists():
        return result
    if (type(max_entries) is not int or max_entries < 1 or not math.isfinite(now)
            or not math.isfinite(max_ms) or max_ms <= 0):
        raise ValueError('invalid_gateway_receipt_staging_budget')
    current = datetime.fromtimestamp(now, timezone.utc)
    latest = current.year * 12 + current.month - 1
    policy_key = [policy.days, policy.max_entries, policy.max_bytes, latest]
    position = cursor if isinstance(cursor, dict) and cursor.get('policy') == policy_key else {}
    month = position.get('month', latest)
    kept = position.get('kept', 0)
    size = position.get('bytes', 0)
    if (type(month) is not int or not _FIRST_STAGING_MONTH - 1 <= month <= latest
            or type(kept) is not int or kept < 0 or type(size) is not int or size < 0):
        raise ValueError('invalid_gateway_receipt_staging_cursor')
    max_age = policy.days * 86400
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    with locked_json_path(paths.root / 'archive' / 'receipts-maintenance', blocking=False):
        check_io_deadline(deadline)
        # 发布前或 locator 失去覆盖时不清理草稿。这里不会代替原封存阶段重建。
        manifest = _read_receipt_manifest(paths)
        witness = manifest.get('last_segment', {}).get('locator_path')
        if not isinstance(witness, str) or not witness:
            return {**result, 'deferred_reason': 'committed_receipt_locator_witness_unavailable'}
        row = _sealed_receipt_row(paths, witness, deadline=deadline)
        if row is None or row[0] != manifest['last_segment']['name']:
            raise GatewayArchiveCoveragePending('committed tail lacks its validated locator witness')
        while month >= _FIRST_STAGING_MONTH and result['scanned_entries'] < max_entries:
            if time.monotonic() >= deadline:
                break
            year, offset = divmod(month, 12)
            name = f'{year:04d}{offset + 1:02d}'
            try:
                directory = open_directory_beneath(paths.root, ('archive', _RECEIPT_STAGING_DIRECTORY, name),
                                                   require_dir_fd=True)
            except FileNotFoundError:
                directory = None
            if directory is not None:
                try:
                    family = _staging_family(directory)
                    if family:
                        amount = sum(info.st_size for info in family.values())
                        newest = max(info.st_mtime for info in family.values())
                        expires = max_age > 0 and now - newest > max_age
                        exceeds = ((policy.max_entries > 0 and kept >= policy.max_entries)
                                   or (policy.max_bytes > 0 and size + amount > policy.max_bytes))
                        if expires or exceeds:
                            _unlink_staging_family(directory, family)
                            result['removed_entries'] += 1
                            result['removed_bytes'] += amount
                            parent = open_directory_beneath(paths.root, ('archive', _RECEIPT_STAGING_DIRECTORY),
                                                            require_dir_fd=True)
                            try:
                                if os.path.samestat(os.fstat(directory), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                                    try:
                                        os.rmdir(name, dir_fd=parent)
                                    except OSError as error:
                                        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                                            raise
                                    else:
                                        os.fsync(parent)
                            finally:
                                os.close(parent)
                        else:
                            kept += 1
                            size += amount
                finally:
                    os.close(directory)
            result['scanned_entries'] += 1
            month -= 1
    result['complete'] = month < _FIRST_STAGING_MONTH
    if not result['complete']:
        result['cursor'] = {'policy': policy_key, 'month': month, 'kept': kept, 'bytes': size}
    return result


def _receipt_segment_parts(segment):
    parts = tuple(segment.split('/')) if isinstance(segment, str) else ()
    if len(parts) == 1 and _RECEIPT_SEGMENT_NAME.fullmatch(parts[0]):
        return ('archive', *parts)
    if (len(parts) == 3 and parts[0] == _RECEIPT_MONTH_DIRECTORY
            and _RECEIPT_PARTITION_MONTH.fullmatch(parts[1]) and _RECEIPT_SEGMENT_NAME.fullmatch(parts[2])):
        return ('archive', *parts)
    raise DataCorruptionError('gateway_archive_segment_locator_invalid')


def _receipt_segment_name(sequence, month=''):
    filename = f'receipts-seg-{sequence:012d}.jsonl'
    return f'{_RECEIPT_MONTH_DIRECTORY}/{month}/{filename}' if month else filename


def _receipt_partition_ranges(manifest, sequence):
    ranges = manifest.get('partition_ranges', [])
    if not isinstance(ranges, list) or len(ranges) > 12000:
        raise DataCorruptionError('gateway_archive_partition_ranges_invalid')
    previous = 0
    for item in ranges:
        if (not isinstance(item, list) or len(item) != 2 or type(item[0]) is not int
                or not previous < item[0] < sequence or not isinstance(item[1], str)
                or item[1] and not _RECEIPT_PARTITION_MONTH.fullmatch(item[1])):
            raise DataCorruptionError('gateway_archive_partition_ranges_invalid')
        previous = item[0]
    return ranges


def _read_receipt_manifest(paths):
    raw = read_bytes_beneath(paths.root, ('archive', 'receipts-manifest.json'),
                             max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
    manifest = json.loads(raw) if raw is not None else {}
    if manifest:
        require_schema_generation(manifest)
    return manifest


def _locator_has_manifest_tail(connection, manifest):
    last = manifest.get('last_segment', {})
    path = last.get('locator_path')
    if path is None:
        return True  # 旧 manifest 未记录发表见证，沿原兼容语义。
    if not isinstance(path, str) or not path or not isinstance(last.get('name'), str):
        raise DataCorruptionError('gateway_archive_locator_witness_invalid')
    return connection.execute('SELECT segment FROM receipts WHERE path=?', (path,)).fetchone() == (last['name'],)


_RECEIPT_ROW_SQL = 'SELECT segment,offset,length,digest FROM receipts WHERE path=?'
_RECEIPT_TABLE_SQL = ('CREATE TABLE IF NOT EXISTS receipts(path TEXT PRIMARY KEY, segment TEXT NOT NULL, '
                      'offset INTEGER NOT NULL, length INTEGER NOT NULL, digest TEXT NOT NULL)')


def _receipt_segment_stamp(info):
    return f'{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}'


def _append_rebuilt_segment(connection, paths, segment, *, byte_limit, offset, generation, deadline):
    """读取一个段内位置页；跨预算的单行以小片保存在原 locator 草稿。"""
    parts = _receipt_segment_parts(segment)
    directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
    try:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as source:
            before = os.fstat(source.fileno())
            current = _receipt_segment_stamp(before)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not 0 < before.st_size <= _RECEIPT_MAX_SEGMENT_BYTES or offset >= before.st_size
                    or generation and generation != current):
                raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
            source.seek(offset)
            prefix = connection.execute('SELECT MIN(offset) FROM rebuild_fragment').fetchone()[0]
            rows, consumed, fragment, clear_prefix = [], 0, b'', False
            while len(rows) < 128 and offset + consumed < before.st_size and consumed < byte_limit:
                # 调用方已准入本页，首条有界读取可以完成；时限只阻止开始下一条。
                if consumed and time.monotonic() >= deadline:
                    break
                start = offset + consumed
                line_start = start if prefix is None else prefix
                line_limit = min(2 * _RECEIPT_MAX_FILE_BYTES - (start - line_start), byte_limit - consumed)
                if line_limit <= 0:
                    raise DataCorruptionError('gateway_archive_record_size_invalid')
                line = source.readline(line_limit)
                if not line:
                    raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
                consumed += len(line)
                if not line.endswith(b'\n'):
                    if offset + consumed == before.st_size or len(line) < line_limit:
                        raise DataCorruptionError('gateway_archive_segment_missing_or_invalid')
                    fragment = line
                    break
                if prefix is not None:
                    chunks = connection.execute('SELECT raw FROM rebuild_fragment ORDER BY offset')
                    line = b''.join([*(row[0] for row in chunks), line])
                    prefix, clear_prefix = None, True
                record = json.loads(line)
                require_schema_generation(record)
                body = base64.b64decode(record['body'], validate=True)
                relative, digest = record['path'], record['digest']
                if (type(relative) is not str or not Path(relative).parts or Path(relative).is_absolute()
                        or str(Path(relative)) != relative or '..' in Path(relative).parts
                        or len(body) > _RECEIPT_MAX_FILE_BYTES or hashlib.sha256(body).hexdigest() != digest):
                    raise DataCorruptionError('gateway_archive_record_hash_mismatch')
                rows.append((relative, segment, line_start, len(line), digest))
            if (_receipt_segment_stamp(os.fstat(source.fileno())) != current
                    or _receipt_segment_stamp(os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)) != current):
                raise DataCorruptionError('gateway_archive_segment_changed_during_read')
            end = offset + consumed
            return rows, end, current, end == before.st_size, fragment, clear_prefix
    finally:
        os.close(directory)


def _verify_rebuilt_manifest_tail(paths, manifest, segment, generation, length, records):
    from ..common.nofollow_fs import open_readonly_file_beneath

    parts = _receipt_segment_parts(segment)
    with os.fdopen(open_readonly_file_beneath(paths.root, parts), 'rb') as source:
        before = os.fstat(source.fileno())
        if _receipt_segment_stamp(before) != generation or before.st_size != length:
            raise DataCorruptionError('gateway_archive_segment_changed_during_read')
        # Manifest 的整段摘要只在原小段读完后复核一次，单段上限 8 MiB。
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
        if (_receipt_segment_stamp(os.fstat(source.fileno())) != generation
                or _receipt_segment_stamp(paths.root.joinpath(*parts).lstat()) != generation):
            raise DataCorruptionError('gateway_archive_segment_changed_during_read')
    expected = {'name': segment, 'bytes': length, 'records': records, 'sha256': digest}
    if any(manifest['last_segment'].get(key) != value for key, value in expected.items()):
        raise DataCorruptionError('gateway_archive_segment_manifest_mismatch')



def _prepare_rebuild_progress(connection, fingerprint, sequence):
    with connection:
        connection.execute('BEGIN')
        connection.execute(_RECEIPT_TABLE_SQL)
        connection.execute(
            'CREATE TABLE IF NOT EXISTS rebuild_progress '
            '(id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL, next_seq INTEGER NOT NULL)',
        )
        connection.execute('CREATE TABLE IF NOT EXISTS rebuild_segment_progress '
                           '(id INTEGER PRIMARY KEY CHECK(id=1), next_offset INTEGER, generation TEXT, '
                           'records INTEGER, first_path TEXT)')
        connection.execute('CREATE TABLE IF NOT EXISTS rebuild_fragment (offset INTEGER PRIMARY KEY, raw BLOB)')
    row = connection.execute('SELECT fingerprint,next_seq FROM rebuild_progress WHERE id=1').fetchone()
    if row is not None and row[0] == fingerprint and type(row[1]) is int and 1 <= row[1] <= sequence:
        position = connection.execute(
            'SELECT next_offset,generation,records,first_path FROM rebuild_segment_progress WHERE id=1'
        ).fetchone()
        return row[1], position or (0, '', 0, '')
    if row is not None:
        raise DataCorruptionError('gateway_archive_draft_manifest_changed')
    return 1, (0, '', 0, '')


def _rebuild_receipt_index(paths, index, *, corrupt_identity=None, staging_time=None, rebuild_budget=None):
    """分段和段内字节位置共同续扫。每页只在原证据确认后短提交，全部覆盖才发表。"""
    from ..io.sqlite_pool import open_budgeted_sqlite

    manifest = _read_receipt_manifest(paths)
    require_schema_generation(manifest)
    sequence, count = manifest.get('next_seq'), manifest.get('segment_count')
    if type(sequence) is not int or type(count) is not int or count < 0 or sequence != count + 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    ranges = _receipt_partition_ranges(manifest, sequence)
    start_keys = [item[0] for item in ranges]
    stage_month = next((month for _, month in reversed(ranges) if month), None)
    max_segments, max_bytes, deadline = rebuild_budget or (sequence, math.inf, math.inf)
    explicit_stage = staging_time is not None or bool(ranges)
    if rebuild_budget is not None and staging_time is None:
        staging_time = (index.parent / 'receipts-manifest.json').stat().st_mtime
    check_io_deadline(deadline)
    temporary = _prepare_receipt_locator_stage(paths, index, staging_time, stage_month=stage_month)
    fingerprint = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    retain_draft = False
    publish_legacy_witness = False
    try:
        # 私有草稿沿原维护锁单写；超过扫描时限后只收尾已验证的有界页，SQLite 不等待争用。
        connection = open_budgeted_sqlite(temporary, timeout=0.0)
        try:
            number, position = _prepare_rebuild_progress(connection, fingerprint, sequence)
            offset, generation, records, first_path = position
            examined = consumed = 0
            while number < sequence and examined < max_segments and consumed < max_bytes:
                if time.monotonic() >= deadline:
                    break
                selected = bisect_right(start_keys, number) - 1
                month = ranges[selected][1] if selected >= 0 else ''
                segment = _receipt_segment_name(number, month)
                rows, end, stamp, complete, fragment, clear_prefix = _append_rebuilt_segment(
                    connection, paths, segment, offset=offset, generation=generation,
                    byte_limit=min(max_bytes - consumed, _RECEIPT_MAX_SEGMENT_BYTES), deadline=deadline,
                )
                consumed += end - offset
                records += len(rows)
                if rows and not first_path:
                    first_path = rows[0][0]
                offset, generation = end, stamp
                if complete:
                    examined += 1
                    number += 1
                    if number < sequence:
                        offset, generation, records, first_path = 0, '', 0, ''
                with connection:
                    if clear_prefix:
                        connection.execute('DELETE FROM rebuild_fragment')
                    if fragment:
                        connection.execute('INSERT INTO rebuild_fragment VALUES (?,?)', (end - len(fragment), fragment))
                    connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', rows)
                    connection.execute('INSERT OR REPLACE INTO rebuild_progress VALUES (1,?,?)', (fingerprint, number))
                    connection.execute('INSERT OR REPLACE INTO rebuild_segment_progress VALUES (1,?,?,?,?)',
                                       (offset, generation, records, first_path))
            retain_draft = number < sequence or time.monotonic() >= deadline
            if not retain_draft:
                # 最后一段的 SHA 校验是单独准入的有界工作，校验完沿原发表流程收尾。
                if count:
                    selected = bisect_right(start_keys, count) - 1
                    month = ranges[selected][1] if selected >= 0 else ''
                    segment = _receipt_segment_name(count, month)
                    _verify_rebuilt_manifest_tail(paths, manifest, segment, generation, offset, records)
                if explicit_stage and first_path and 'locator_path' not in manifest['last_segment']:
                    manifest['last_segment']['locator_path'] = first_path
                    publish_legacy_witness = True
                if not _locator_has_manifest_tail(connection, manifest):
                    raise DataCorruptionError('gateway_archive_locator_witness_invalid')
                current = _read_receipt_manifest(paths)
                if hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest() != fingerprint:
                    raise DataCorruptionError('gateway_archive_draft_manifest_changed')
                with connection:
                    connection.execute('BEGIN')
                    connection.execute('DROP TABLE rebuild_fragment')
                    connection.execute('DROP TABLE rebuild_segment_progress')
                    connection.execute('DROP TABLE rebuild_progress')
        finally:
            connection.close()
        if retain_draft:
            raise GatewayArchiveCoveragePending(
                'archive locator rebuild awaits a complete source page or publication',
                scanned_entries=examined, consumed_bytes=consumed,
            )
        if index.is_symlink() or index.parent.is_symlink():
            raise DataCorruptionError('gateway_archive_index_symlink')
        if corrupt_identity is not None:
            _quarantine_receipt_index(paths, index, corrupt_identity)
        os.replace(temporary, index)
        directory = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        if publish_legacy_witness:
            write_bytes_atomic_beneath(paths.root, ('archive', 'receipts-manifest.json'),
                                       json.dumps(manifest, sort_keys=True).encode())
        return examined, consumed
    except FileNotFoundError as exc:
        raise DataCorruptionError('gateway_archive_segment_missing_or_invalid') from exc
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DataCorruptionError('gateway_archive_segment_invalid') from exc
    except BlockingIOError as exc:
        # 源页检查到期时保留已提交的段内锚点。实际争用/I/O 保留原错误分类。
        retain_draft = True
        if not isinstance(exc, GatewayArchiveCoveragePending) and time.monotonic() >= deadline:
            raise GatewayArchiveCoveragePending('archive locator rebuild deadline expired') from exc
        raise
    finally:
        if not retain_draft:
            temporary.unlink(missing_ok=True)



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
def _receipt_index(paths, *, writable=False, staging_time=None, rebuild_budget=None, rebuild_stats=None):
    from ..io.sqlite_pool import open_budgeted_sqlite
    if not writable:
        raise ValueError("gateway receipt index maintenance requires write authority")
    deadline = rebuild_budget[2] if rebuild_budget is not None else None

    def timeout():
        return 0.05 if deadline is None else min(0.05, max(0.0, deadline - time.monotonic()))

    check_io_deadline(deadline)
    connection = None
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    if index.is_symlink() or index.parent.is_symlink():
        raise DataCorruptionError('gateway_archive_index_symlink')
    if index.exists():
        from ..io.sqlite_probe import require_plain_sqlite_files
        require_plain_sqlite_files(index, beneath=paths.root)
        info = index.lstat()
        identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
        try:
            connection = open_budgeted_sqlite(index, index.absolute().as_uri() + '?mode=rw',
                                         uri=True, timeout=timeout())
            columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            code = getattr(error, 'sqlite_errorcode', None)
            if type(code) is not int or code & 0xFF not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                raise
            if not (index.parent / 'receipts-manifest.json').exists():
                raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_REBUILD_SOURCE_UNAVAILABLE: committed manifest missing; effect_outcome=not_started; next_action=preserve index and inspect canonical archive') from error
            # 先完整核验并构建规范分段投影，再隔离坏库并发表；重建失败不动原坏证据。
            examined, consumed = _rebuild_receipt_index(paths, index, corrupt_identity=identity,
                                                       staging_time=staging_time, rebuild_budget=rebuild_budget)
            if rebuild_stats is not None:
                rebuild_stats.update(scanned_entries=examined, bytes=consumed)
            return open_budgeted_sqlite(index, index.absolute().as_uri() + '?mode=rw', uri=True, timeout=timeout())
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        try:
            if ({'path', 'segment', 'offset', 'length', 'digest'} <= columns
                    and _locator_has_manifest_tail(connection, _read_receipt_manifest(paths))):
                return connection
        except BaseException:
            connection.close()
            raise
        connection.close()
    if (index.parent / 'receipts-manifest.json').exists():
        examined, consumed = _rebuild_receipt_index(paths, index, staging_time=staging_time,
                                                   rebuild_budget=rebuild_budget)
        if rebuild_stats is not None:
            rebuild_stats.update(scanned_entries=examined, bytes=consumed)
        return open_budgeted_sqlite(index, index.absolute().as_uri() + '?mode=rw', uri=True, timeout=timeout())
    if not index.exists():
        descriptor = os.open(index, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.close(descriptor)
    connection = open_budgeted_sqlite(index, str(index), timeout=timeout())
    connection.execute(_RECEIPT_TABLE_SQL)
    return connection


class GatewayArchiveCoveragePending(BlockingIOError):
    def __init__(self, reason: str, *, scanned_entries=0, consumed_bytes=0):
        self.scanned_entries = scanned_entries
        self.consumed_bytes = consumed_bytes
        state = 'staged_partial' if consumed_bytes else 'not_started'
        super().__init__(errno.EAGAIN, f'GATEWAY_ARCHIVE_INDEX_PENDING: {reason}; '
                         f'effect_outcome={state}; next_action=retry after archive maintenance')


def _receipt_read_deadline(deadline=None):
    from .io import gateway_cleanup_deadline

    cleanup_deadline = gateway_cleanup_deadline()
    if cleanup_deadline is not None:
        return cleanup_deadline if deadline is None else min(deadline, cleanup_deadline)
    return deadline


def _sealed_receipt_row(paths, relative: str, *, deadline=None):
    from ..io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection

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
    index = manifest.with_name('receipts-index.sqlite3')
    # 规范投影使用 rollback journal。对异常 WAL 家族不打开 SQLite，避免只读连接创建共享内存旁车。
    for suffix in ('-wal', '-shm'):
        try:
            index.with_name(index.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_CORRUPT: unexpected WAL sidecars; '
                                  'effect_outcome=not_started; next_action=inspect archive index in maintenance')
    try:
        with readonly_sqlite_connection(index, blocking=False, deadline=deadline, require_private_directory=False) as connection:
            try:
                row = connection.execute(_RECEIPT_ROW_SQL, (relative,)).fetchone()
                if row is not None:
                    return row
                manifest = _read_receipt_manifest(paths)
                if manifest.get('last_segment', {}).get('locator_path') is None:
                    return None
                # 缺主键时，在同一 SQLite 读代复核尾段发表，避免跨写者代次把未覆盖当作真缺失。
                connection.execute('BEGIN')
                row = connection.execute(_RECEIPT_ROW_SQL, (relative,)).fetchone()
                if row is None and not _locator_has_manifest_tail(connection, manifest):
                    raise GatewayArchiveCoveragePending('committed partition awaits locator publication')
                return row
            except sqlite3.OperationalError as exc:
                if getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_ERROR:
                    columns = {row[1] for row in connection.execute('PRAGMA table_info(receipts)')}
                    if not {'path', 'segment', 'offset', 'length', 'digest'} <= columns:
                        raise GatewayArchiveCoveragePending('incompatible locator schema') from exc
                raise
    except ProjectionReadUnavailableError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise GatewayArchiveCoveragePending('committed manifest has no locator') from exc
        raise
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, 'sqlite_errorcode', None)
        if type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise BlockingIOError(errno.EAGAIN, 'gateway_archive_index_busy') from exc
        raise DataCorruptionError('GATEWAY_ARCHIVE_INDEX_CORRUPT: invalid locator; '
                                  'effect_outcome=not_started; next_action=inspect archive index in maintenance') from exc


def lookup_sealed_receipt(paths, relative: str, *, no_repair: bool = True, deadline=None) -> bytes | None:
    """从已提交封存段读取原回执，不初始化或修复定位器。"""
    deadline = _receipt_read_deadline(deadline)
    check_io_deadline(deadline)
    row = _sealed_receipt_row(paths, relative, deadline=deadline)
    return _read_sealed_receipt_row(paths, relative, row, deadline=deadline)


def _read_sealed_receipt_row(paths, relative, row, *, deadline):
    if row is None:
        return None
    segment, offset, length, digest = row
    parts = _receipt_segment_parts(segment)
    if (not isinstance(digest, str)
            or type(offset) is not int or offset < 0 or type(length) is not int
            or not 0 < length <= 2 * _RECEIPT_MAX_FILE_BYTES):
        raise DataCorruptionError('gateway_archive_index_invalid')
    check_io_deadline(deadline)
    directory = open_directory_beneath(paths.root, parts[:-1], require_dir_fd=True)
    descriptor = -1
    try:
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise DataCorruptionError('gateway_archive_segment_not_single_link_regular')
        os.lseek(descriptor, offset, os.SEEK_SET)
        encoded = bytearray()
        while len(encoded) < length:
            check_io_deadline(deadline)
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
        check_io_deadline(deadline)
        return body
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory)


def sealed_receipt_exists(paths, relative: str) -> bool:
    """只核对现有定位器的主键，缺覆盖按原只读诊断上报。"""
    deadline = _receipt_read_deadline()
    check_io_deadline(deadline)
    return _sealed_receipt_row(paths, relative, deadline=deadline) is not None


# 函数用途: 原件优先判断终态存在；原件缺失时才查同一 Gateway 的封存索引。
def gateway_terminal_exists(paths, name: str) -> bool:
    check_io_deadline(_receipt_read_deadline())
    canonical = paths.terminal / name
    try:
        info = canonical.lstat()
    except FileNotFoundError:
        return sealed_receipt_exists(paths, str(canonical.relative_to(paths.root)))
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DataCorruptionError("规范终态存在性要求原单链接普通文件")
    return True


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


def retire_archived_gateway_turn_locks_slice(paths, *, before, max_entries, max_ms, resume_after='', deadline=None):
    """只从现有归档主键续读，按确切原终态持有原 inode 后逐个清退。"""
    from ..io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection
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
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    if time.monotonic() >= deadline:
        return result
    prefix = paths.terminal.relative_to(paths.root).as_posix() + '/'
    upper = prefix[:-1] + '0'
    start = resume_after if resume_after.startswith(prefix) else prefix
    loaded_locator = False
    try:
        with readonly_sqlite_connection(archive / 'receipts-index.sqlite3', blocking=False, deadline=deadline,
                                        require_private_directory=False) as connection:
            entries = connection.execute(
                'SELECT path FROM receipts WHERE path > ? AND path < ? ORDER BY path LIMIT ?',
                (start, upper, max_entries + 1),
            ).fetchall()
        loaded_locator = True
        for (relative,) in entries[:max_entries]:
            if time.monotonic() >= deadline:
                return result
            result['scanned_entries'] += 1
            filename = relative[len(prefix):]
            if not filename.endswith('.json') or Path(filename).name != filename:
                result['resume_after'] = relative
                continue
            request_id = filename.removesuffix('.json')
            with try_gateway_turn_transition(paths, request_id, create=False) as acquired:
                if acquired:
                    raw = lookup_sealed_receipt(paths, relative, no_repair=True, deadline=deadline)
                    row = json.loads(raw) if raw is not None else None
                    if _aged_archived_terminal(row, request_id, before) and retire_gateway_turn_transition(paths, request_id):
                        result['retired_locks'] += 1
            chunks = tuple(candidate for candidate in _loose_terminal_chunks(paths, request_id)
                           if os.path.lexists(candidate))
            if time.monotonic() >= deadline:
                return result
            if not chunks:
                result['resume_after'] = relative
                continue
            raw = lookup_sealed_receipt(paths, relative, no_repair=True, deadline=deadline)
            row = json.loads(raw) if raw is not None else None
            if not _aged_archived_terminal(row, request_id, before) or not supports_sealed_chunk_replay(row):
                result['resume_after'] = relative
                continue
            # 已从归档验证终态才打开回放门；T已退役时只使用固定回放门。
            with try_gateway_turn_transition(paths, request_id) as acquired:
                if acquired and lookup_sealed_receipt(paths, relative, no_repair=True, deadline=deadline) == raw:
                    result['retired_chunks'] += _remove_reconciled_archived_chunks(paths, request_id, row, chunks)
            result['resume_after'] = relative
        if len(entries) <= max_entries:
            result.update(complete=True, resume_after='')
    except (OSError, ValueError, sqlite3.DatabaseError, DataCorruptionError) as exc:
        budget_expired = (isinstance(exc, BlockingIOError)
                          or isinstance(exc, ProjectionReadUnavailableError)
                          and exc.reason == 'projection_read_deadline')
        if budget_expired and time.monotonic() >= deadline:
            return result
        result['errors'].append({'error_type': type(exc).__name__, 'reason': 'archived_turn_lock_proof_unavailable'})
        result['locator_unavailable'] = not loaded_locator
    return result


def _aged_archived_terminal(row, request_id, before):
    if not isinstance(row, dict):
        return False
    completed = row.get('completed_at')
    return (row.get('id') == request_id and row.get('schema_version') == 'gateway_terminal_request.v1'
            and row.get('turn_phase') == 'closed'
            and row.get('status') in ('done', 'completed', 'work_pending', 'failed', 'cancelled', 'interrupted')
            and type(completed) in (int, float) and math.isfinite(completed) and 0 < completed < before
            and not any(row.get(key) for key in (
                'execution_unknown', 'replay_pending', 'outbox_pending', 'delivery_pending', 'unconsumed',
            )))


# 仅供发布前按单条记录隔离超大源文件，不得用于掩盖段发表、索引或系统调用错误。
class _ReceiptSourceDeferred(Exception):
    def __init__(self, request_id: str, reason: str, relative: str) -> None:
        super().__init__(reason)
        self.request_id = request_id
        self.reason = reason
        self.relative = relative


# LLM: 原terminal schema、指纹、投影stamp与settlement事实共同准入；未知/在途/年轻对象一律保留。
# 函数用途: 在原请求T内捕获一组可封存文件的准确前像。
def _receipt_source(paths, canonical, before, *, deadline):
    from .io import validated_gateway_request_fingerprint
    from .recovery import _terminal_projection_marker_matches

    check_io_deadline(deadline)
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
    check_io_deadline(deadline)
    if not _aged_archived_terminal(row, key, before) or not _terminal_projection_marker_matches(paths, canonical):
        return None
    validated_gateway_request_fingerprint(row, key)
    return raw, row


def _optional_receipt_paths(paths, canonical):
    from .recovery import _terminal_projection_marker_path

    key = canonical.stem
    return (paths.done / canonical.name, paths.failed / canonical.name,
            paths.responses / canonical.name, _terminal_projection_marker_path(paths, key),
            *_loose_terminal_chunks(paths, key))


def _receipt_bundle(paths, canonical, before, *, deadline):
    source = _receipt_source(paths, canonical, before, deadline=deadline)
    if source is None:
        return None
    key = canonical.stem
    bundle = [(canonical.relative_to(paths.root).as_posix(), source[0])]
    for path in _optional_receipt_paths(paths, canonical):
        check_io_deadline(deadline)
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
def _publish_first_flat_locator(paths, rows):
    from ..io.sqlite_pool import open_budgeted_sqlite

    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    temporary = _prepare_receipt_locator_stage(paths, index, None)
    try:
        with closing(open_budgeted_sqlite(temporary, timeout=0.0)) as connection:
            connection.execute(_RECEIPT_TABLE_SQL)
            with connection:
                connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', rows)
        os.replace(temporary, index)
        directory = open_directory_beneath(paths.root, ('archive',), require_dir_fd=True)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_receipt_segment(paths, bundles, *, partition_time=None, certify_locator=False):
    manifest_path = paths.root / 'archive' / 'receipts-manifest.json'
    manifest = _read_receipt_manifest(paths) or {'schema_generation': 1, 'next_seq': 1, 'segment_count': 0}
    sequence = manifest['next_seq']
    if type(sequence) is not int or sequence < 1:
        raise DataCorruptionError('gateway_archive_sequence_invalid')
    month = datetime.fromtimestamp(partition_time, timezone.utc).strftime('%Y%m') if partition_time is not None else ''
    ranges = _receipt_partition_ranges(manifest, sequence)
    if month != (ranges[-1][1] if ranges else ''):
        manifest['partition_ranges'] = [*ranges, [sequence, month]]
    segment = _receipt_segment_name(sequence, month)
    parts = _receipt_segment_parts(segment)
    try:
        existing = read_bytes_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_SEGMENT_BYTES, require_dir_fd=True)
    except FileNotFoundError:
        existing = None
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
        write_bytes_atomic_beneath(paths.root, parts, bytes(encoded))
    # 新版发表见证需要保留上一代 locator；未启用时保持原旧格式的先 manifest、后 locator 顺序。
    witnessed = certify_locator or partition_time is not None or 'partition_ranges' in manifest
    # 旧平铺首段仍先发表 manifest。首次索引直接物化本栈已核的准确行，不重扫刚写完的段。
    first_flat = not witnessed and sequence == 1
    connection = None if first_flat else _receipt_index(paths, writable=True)
    try:
        manifest['segment_count'] = manifest.get('segment_count', 0) + 1
        manifest['last_segment'] = {'name': segment, 'bytes': len(encoded), 'records': len(index_rows),
                                   'sha256': hashlib.sha256(encoded).hexdigest()}
        if witnessed:
            manifest['last_segment']['locator_path'] = index_rows[0][0]
        manifest['next_seq'] = sequence + 1
        write_bytes_atomic_beneath(paths.root, ('archive', manifest_path.name), json.dumps(manifest, sort_keys=True).encode())
        if connection is None:
            _publish_first_flat_locator(paths, index_rows)
        else:
            with connection:
                connection.executemany('INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)', index_rows)
    finally:
        if connection is not None:
            connection.close()


def _bundle_already_sealed(paths, locator, bundle, deadline):
    """已持归档选举锁，复用一个定位器连接核对完整原 bundle。"""
    for relative, raw in bundle:
        check_io_deadline(deadline)
        with closing(locator.execute(_RECEIPT_ROW_SQL, (relative,))) as cursor:
            row = cursor.fetchone()
        if _read_sealed_receipt_row(paths, relative, row, deadline=deadline) != raw:
            return False
    return True


# LLM: 删除前重核所有原件字节且逐层FD不跟链接；索引已发布但原件变化时保留整组，不覆盖新数据。
# 函数用途: 安全移除已确认落入段的松散文件，并将旁车留给带宽限的既有维护扫描。
def _remove_sealed_bundle(paths, locator, canonical, bundle, *, remove_chunks=False, deadline):
    check_io_deadline(deadline)
    included = {relative for relative, _ in bundle}
    if any(os.path.lexists(path) and path.relative_to(paths.root).as_posix() not in included
           for path in _optional_receipt_paths(paths, canonical)):
        return False
    if not _bundle_already_sealed(paths, locator, bundle, deadline):
        return False
    for relative, before in bundle:
        check_io_deadline(deadline)
        parts = Path(relative).parts
        current = read_bytes_beneath(paths.root, parts, max_bytes=_RECEIPT_MAX_FILE_BYTES, require_dir_fd=True)
        if current != before:
            return False
    check_io_deadline(deadline)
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
                                max_bytes: int = 4 * 1_048_576, remove_loose: bool = True, rebuild_only: bool = False,
                                resume_after: str = '', partition_time: float | None = None,
                                staging_time: float | None = None, deadline: float | None = None) -> dict:
    from .io import (
        gateway_lock_writers_drained,
        gateway_terminal_references_drained,
        retire_gateway_turn_transition,
        try_gateway_turn_transition,
    )

    if (type(max_entries) is not int or max_entries < 1 or type(max_bytes) is not int or max_bytes < 1
            or type(max_ms) not in (int, float) or not math.isfinite(max_ms) or max_ms <= 0
            or type(before) not in (int, float) or not math.isfinite(before) or type(resume_after) is not str):
        raise ValueError('invalid_gateway_receipt_budget')
    result = {'sealed_requests': 0, 'archived_requests': 0, 'scanned_entries': 0, 'bytes': 0,
              'deferred_requests': [], 'errors': [], 'complete': False, 'resume_after': ''}
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    if time.monotonic() >= deadline:
        return {**result, 'resume_after': resume_after}
    if not paths.terminal.is_dir() and not (paths.root / 'archive' / 'receipts-manifest.json').exists():
        return {**result, 'complete': True}
    anchor = paths.root / 'archive' / 'receipts-maintenance'
    with locked_json_path(anchor, blocking=False), ExitStack() as resources:
        locator = None
        if (anchor.parent / 'receipts-manifest.json').exists():
            locator = resources.enter_context(closing(_receipt_index(
                paths, writable=True, staging_time=staging_time, rebuild_budget=(max_entries, max_bytes, deadline),
                rebuild_stats=result,
            )))
        if rebuild_only or not paths.terminal.is_dir():
            return {**result, 'complete': True}
        identity = str(paths.root.absolute())
        with _RECEIPT_SCANS_LOCK:
            scan = _RECEIPT_SCANS.pop(identity, None)
        if scan is None:
            scan = _ReceiptScan(_receipt_scan_entries(paths.terminal), resume_after)
        iterator, seeking = scan, scan.seeking
        reached_eof = False
        bundles, replayed, size, examined, removed = [], [], 0, [], set()
        pending = None
        retry_cleanup = False
        # 为本拍已选的页保留发表余量。空页仍可用全拍预算发现第一个候选。
        discovery_started = time.monotonic()
        discovery_deadline = discovery_started + (deadline - discovery_started) * 0.5
        try:
            # 恢复锚点有独立固定预算，避免小候选窗口在缓存逐出后永远重扫同一前缀。
            resume_entries = 0
            seen_entries = 0
            while (result['scanned_entries'] < max_entries and seen_entries < max_entries + 256
                   and resume_entries < max_entries + 1024 and time.monotonic() < deadline):
                if (bundles or replayed) and time.monotonic() >= discovery_deadline:
                    break
                try:
                    entry = next(iterator)
                except StopIteration:
                    iterator.close()
                    reached_eof = True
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
                    with try_gateway_turn_transition(paths, Path(entry.name).stem) as acquired:
                        if not acquired:
                            continue
                        bundle = _receipt_bundle(paths, Path(entry.path), before, deadline=deadline)
                except BlockingIOError:
                    if time.monotonic() < deadline:
                        continue
                    pending = entry
                    examined.pop()
                    break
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
                try:
                    already_sealed = locator is not None and _bundle_already_sealed(paths, locator, bundle[1], deadline)
                except BlockingIOError:
                    pending = entry
                    examined.pop()
                    break
                if already_sealed and not remove_loose:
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
                if size + weight > min(max_bytes - result['bytes'], _RECEIPT_MAX_SEGMENT_BYTES // 2):
                    examined.pop()
                    pending = entry
                    result['complete'] = False
                    break
                (replayed if already_sealed else bundles).append(bundle)
                size += weight
            if time.monotonic() >= deadline and (bundles or replayed):
                iterator.close()
                return {**result, 'complete': False, 'resume_after': resume_after}
            if pending is not None:
                scan.pending = pending
            if bundles:
                if partition_time is None and staging_time is None:
                    _publish_receipt_segment(paths, bundles)
                else:
                    _publish_receipt_segment(paths, bundles, partition_time=partition_time,
                                             certify_locator=staging_time is not None)
                result['archived_requests'] = len(bundles)
            if remove_loose and bundles and locator is None and time.monotonic() < deadline:
                locator = resources.enter_context(closing(_receipt_index(paths, writable=True)))
            if remove_loose:
                for key, bundle in (*replayed, *bundles):
                    if time.monotonic() >= deadline:
                        retry_cleanup = True
                        break
                    with try_gateway_turn_transition(paths, key) as acquired:
                        if not acquired:
                            continue
                        # 发布已经提交。若再次拿不到原T或读预算已耗尽，保持松散原件。
                        try:
                            canonical = paths.terminal / f'{key}.json'
                            current = _receipt_source(paths, canonical, before, deadline=deadline)
                        except BlockingIOError:
                            retry_cleanup = True
                            break
                        except _ReceiptSourceDeferred:
                            current = None
                        terminal_relative = canonical.relative_to(paths.root).as_posix()
                        if current is None or current[0] != dict(bundle)[terminal_relative]:
                            continue
                        row = current[1]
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
                        try:
                            removed_bundle = _remove_sealed_bundle(
                                paths, locator, canonical, bundle, remove_chunks=remove_chunks, deadline=deadline,
                            )
                        except BlockingIOError:
                            retry_cleanup = True
                            break
                        if removed_bundle:
                            result['sealed_requests'] += 1
                            removed.add(f'{key}.json')
                            retire_gateway_turn_transition(paths, key)
                            if chunk_deferred is not None:
                                result['deferred_requests'].append({
                                    'request_id': key, 'entry': f'{key}.json', 'path': terminal_relative,
                                    'reason': chunk_deferred,
                                })
            result['bytes'] += size
            if retry_cleanup:
                iterator.close()
                return {**result, 'complete': False, 'resume_after': resume_after}
            if not result['complete']:
                if seeking and not reached_eof:
                    result['resume_after'] = seeking
                elif not seeking:
                    result['resume_after'] = next((name for name in reversed(examined) if name not in removed), resume_after)
            if not reached_eof:
                with _RECEIPT_SCANS_LOCK:
                    _RECEIPT_SCANS[identity] = scan
                    while len(_RECEIPT_SCANS) > 32:
                        _key, old = _RECEIPT_SCANS.popitem(last=False)
                        old.close()
        except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
            iterator.close()
            raise
        except Exception as exc:
            iterator.close()
            result['errors'].append({'error_type': type(exc).__name__, 'side_effects_unknown': True})
            result.update(complete=False, resume_after=resume_after)
    return result
