"""旧输入仅冷备份保热件，空客户端outbox可移走；仅写archive，不移动控制操作或锁。"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timezone
from io import DEFAULT_BUFFER_SIZE
from itertools import islice
from pathlib import Path

from ..common.json_io import (
    check_io_deadline,
    locked_json_path,
    locked_rooted_json_path,
    serialize_private_json_no_newline,
)
from ..common.log_redaction import redact_sensitive_value
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    ensure_private_dir,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    read_bytes_snapshot_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..io.readonly_sqlite import (
    _projection_directory,
    _regular_identity,
)
from ..io.sqlite_scope import (
    ensure_private_sqlite_birth,
)
from ..local_storage import cold_segment_engine
from ..runtime_errors import DataCorruptionError
from ..user_space.directory_paging import directory_page
from .io import (
    _transient_read_failure,
    gateway_record_exists,
    locked_file_transition,
    release_moved_lock_sidecar,
    retire_gateway_turn_transition,
    try_gateway_turn_transition,
)
from .paths import GatewayPaths
from .standalone_sources import StandaloneSourceUnproven

logger = logging.getLogger(__name__)
_RUNTIME_DIRECTORIES = ('input_receipts', 'client_outbox')
_RUNTIME_LOCATOR = 'runtime-files.sqlite3'
_RUNTIME_TABLE_SQL = ('CREATE TABLE IF NOT EXISTS files(directory TEXT, name TEXT, month TEXT, digest TEXT, '
                      'PRIMARY KEY(directory,name))')


class _RuntimeScans:
    max_directories = 32
    max_file_bytes = 1048576
    lock = threading.RLock()
    entries: OrderedDict = OrderedDict()


# 生成器显式拥有上下文；跨slice只保留有界数量，完成、异常和LRU逐出均close，不积累FD。
def _directory_entries(directory):
    with os.scandir(directory) as entries:
        yield from entries


# 显式pending槽避免未启动的回放生成器close不执行finally、漏关原目录句柄。
class _RuntimeIterator:
    def __init__(self, entries):
        self.iterator = entries
        self.pending = None
        # 本轮目录遍历中逐文件拒绝（保留原件）的汇总；轮结束时作为唯一一条带码诊断交出。
        self.kept = None

    def __next__(self):
        if self.pending is not None:
            entry, self.pending = self.pending, None
            return entry
        return next(self.iterator)

    def close(self):
        self.iterator.close()


# LLM: 只表示源文件自身字节/字段在本版本不可归档（如3db9d1300 v3回执、坏JSON、超读上限），重试不会改变；
#   原件保持字节不变、不删不改，不阻断阶段推进。IO、SQLite与冷归档完整性失败不在此列，仍是阶段错误。
# 类用途: 携带已登记原因码的确定性逐文件拒绝。
class _RuntimeFileKept(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _close_scan(key):
    iterator = _RuntimeScans.entries.pop(key, None)
    if iterator is not None:
        iterator.close()


# LLM: 冷目录必须是真目录；链接不能参与读侧降级或写侧重建，缺失与非目录由调用方按存在性处理。
# 函数用途: 返回归档冷目录，缺失或非目录返回None，符号链接按损坏拒绝。
def _cold_directory(paths, directory):
    folder = paths.root / 'archive' / directory
    try:
        mode = folder.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        raise DataCorruptionError('runtime_archive_symlink')
    return folder if stat.S_ISDIR(mode) else None


# LLM: 读侧返回和写侧发布前重核资格检查时绑定的目录；消失、替换或父链链接均拒绝。
# 函数用途: 验证冷目录仍是最初观察到的同一真实目录。
def _verify_cold_bindings(paths, bindings):
    for folder, before in bindings:
        if _cold_directory(paths, folder.name) is None:
            raise DataCorruptionError('runtime_archive_directory_changed')
        descriptor = open_directory_beneath(paths.root, ('archive', folder.name), require_dir_fd=True)
        try:
            if not os.path.samestat(before, os.fstat(descriptor)):
                raise DataCorruptionError('runtime_archive_directory_changed')
        finally:
            os.close(descriptor)


# LLM: 降级只经no-follow目录FD枚举月份并携带inode身份；月份打开时须核此身份，不能换成另一个真空目录。
# 函数用途: 按最新优先列出YYYYMM月份及其最初元数据。
def _cold_months(paths, directory, *, deadline=None):
    folder = _cold_directory(paths, directory)
    if folder is None:
        return []
    months = []
    descriptor = open_directory_beneath(paths.root, ('archive', directory), require_dir_fd=True)
    try:
        with os.scandir(descriptor) as entries:
            for entry in entries:
                check_io_deadline(deadline)
                if len(entry.name) == 6 and entry.name.isascii() and entry.name.isdigit():
                    if entry.is_symlink():
                        raise DataCorruptionError('runtime_archive_symlink')
                    if entry.is_dir(follow_symlinks=False):
                        months.append((entry.name, entry.stat(follow_symlinks=False)))
        _cold_directory(paths, directory)
        if not os.path.samestat(os.fstat(descriptor), folder.lstat()):
            raise DataCorruptionError('runtime_archive_directory_changed')
    finally:
        os.close(descriptor)
    return sorted(months, reverse=True)


# LLM: 降级读取绑定枚举时的月份身份；只读指定名字且不枚举月份内文件，目录替换不能变成不存在。
# 函数用途: 从最新月份开始定位指定运行时文件的冷副本。
def _cold_copy(paths, directory, name, *, deadline=None):
    options = {} if deadline is None else {"deadline": deadline}
    for month, before in _cold_months(paths, directory, **options):
        check_io_deadline(deadline)
        with _cold_month_guard(paths, directory, month, before):
            raw = read_bytes_beneath(
                paths.root, ('archive', directory, month, name),
                max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True,
            )
        if raw is not None:
            return paths.root / 'archive' / directory / month / name
    return None


# LLM: 月份首次打开须等于枚举时身份，退出前完整no-follow重开再核；本函数不扫描文件且必关FD。
# 函数用途: 为降级读取和维护重建绑定同一月份目录，并拒绝前后替换。
@contextmanager
def _cold_month_guard(paths, directory, month, before):
    parts = ('archive', directory, month)
    descriptor = open_directory_beneath(paths.root, parts, require_dir_fd=True)
    try:
        if not os.path.samestat(before, os.fstat(descriptor)):
            raise DataCorruptionError('runtime_archive_directory_changed')
        yield descriptor
        current = open_directory_beneath(paths.root, parts, require_dir_fd=True)
        try:
            if not os.path.samestat(os.fstat(descriptor), os.fstat(current)):
                raise DataCorruptionError('runtime_archive_directory_changed')
        finally:
            os.close(current)
    finally:
        os.close(descriptor)


def _directory_stamp(info):
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _runtime_rebuild_generations(paths):
    result = {}
    for name in _RUNTIME_DIRECTORIES:
        folder = _cold_directory(paths, name)
        if folder is not None:
            descriptor = open_directory_beneath(paths.root, ('archive', name), require_dir_fd=True)
            try:
                result[name] = _directory_stamp(os.fstat(descriptor))
            finally:
                os.close(descriptor)
    return result


def _runtime_leaf_stamp(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _read_rebuild_leaf(paths, parts, descriptor, entry, offset, allowance):
    amount = min(entry.st_size - offset, allowance)
    if entry.st_size > _RuntimeScans.max_file_bytes or entry.st_nlink != 1 or amount < 0:
        raise DataCorruptionError('runtime_archive_source_leaf_invalid')
    with os.fdopen(open_readonly_file_beneath(paths.root, parts), 'rb') as source:
        stamp = _runtime_leaf_stamp(entry)
        if _runtime_leaf_stamp(os.fstat(source.fileno())) != stamp:
            raise DataCorruptionError('runtime_archive_bytes_missing_or_changed')
        source.seek(offset)
        raw = source.read(amount)
        if (len(raw) != amount or _runtime_leaf_stamp(os.fstat(source.fileno())) != stamp
                or _runtime_leaf_stamp(os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)) != stamp):
            raise DataCorruptionError('runtime_archive_bytes_missing_or_changed')
    return raw


def _populate_rebuilt_index(paths, connection, position, bindings, *, budget, deadline):
    """逐项准备有界目录页；同一短事务提交定位行、跨页文件片及最后确认位置。"""
    rows, fragment, clear_fragment = [], b'', False
    examined = consumed = 0
    while position['directory'] < len(_RUNTIME_DIRECTORIES) and examined < budget[0]:
        if time.monotonic() >= deadline or consumed >= budget[1]:
            break
        directory = _RUNTIME_DIRECTORIES[position['directory']]
        parent = ('archive', directory)
        if directory not in bindings:
            position['directory'] += 1
            continue
        month = position.get('month', '')
        if not month:
            names, cursor, complete = directory_page(paths.root, parent, position.get('parent_cursor', {}), 1)
            if complete and not names:
                position['directory'] += 1
                position.pop('parent_cursor', None)
                continue
            position['parent_cursor'] = cursor
            examined += cursor.get('last_scanned', 0)
            if not names:
                continue
            month = names[0]
            if len(month) != 6 or not month.isascii() or not month.isdigit():
                continue
            info = paths.root.joinpath(*parent, month).lstat()
            if stat.S_ISLNK(info.st_mode):
                raise DataCorruptionError('runtime_archive_symlink')
            if stat.S_ISDIR(info.st_mode):
                position.update(month=month, generation=_directory_stamp(info)[:2])
            continue
        folder = paths.root.joinpath(*parent, month)
        info = folder.lstat()
        if _directory_stamp(info)[:2] != position['generation']:
            raise DataCorruptionError('runtime_archive_directory_changed')
        with _cold_month_guard(paths, directory, month, info) as descriptor:
            leaf = position.get('leaf')
            if leaf is not None:
                name, cursor, offset, expected = leaf
                examined += 1
                complete = False
            else:
                names, cursor, complete = directory_page(paths.root, (*parent, month), position.get('month_cursor', {}), 1)
                examined += cursor.get('last_scanned', 0)
                name, offset, expected = (names[0] if names else ''), 0, None
            if name.endswith('.json') and not name.startswith('.'):
                # 本次准入只选一项，目录分页与随后的有界读取共同完成该项。
                entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if stat.S_ISLNK(entry.st_mode):
                    raise DataCorruptionError('runtime_archive_symlink')
                stamp = _runtime_leaf_stamp(entry)
                if expected is not None and expected != stamp:
                    raise DataCorruptionError('runtime_archive_bytes_missing_or_changed')
                if stat.S_ISREG(entry.st_mode):
                    raw = _read_rebuild_leaf(paths, (*parent, month, name), descriptor, entry, offset, budget[1] - consumed)
                    consumed += len(raw)
                    if offset + len(raw) < entry.st_size:
                        position['leaf'] = [name, cursor, offset + len(raw), stamp]
                        fragment = raw
                        break
                    digest = hashlib.sha256()
                    if offset:
                        for (chunk,) in connection.execute('SELECT raw FROM draft_fragment ORDER BY rowid'):
                            digest.update(chunk)
                        clear_fragment = True
                        position.pop('leaf')
                    digest.update(raw)
                    rows.append((directory, name, month, digest.hexdigest()))
            if _directory_stamp(os.fstat(descriptor))[:2] != position['generation']:
                raise DataCorruptionError('runtime_archive_directory_changed')
        position['month_cursor'] = cursor
        if complete:
            for key in ('month', 'month_cursor', 'generation'):
                position.pop(key, None)

    return rows, examined, consumed, fragment, clear_fragment



def _rebuild_index(paths, path, bindings, *, max_entries, max_bytes, deadline):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_probe import require_plain_sqlite_files

    check_io_deadline(deadline)
    temporary = path.with_name(f'.{path.name}.rebuild-draft')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    require_plain_sqlite_files(temporary, beneath=paths.root)
    pending = False
    try:
        with closing(open_budgeted_sqlite(temporary, timeout=0.0)) as connection:
            with connection:
                connection.execute('BEGIN')
                connection.execute(_RUNTIME_TABLE_SQL)
                connection.execute('CREATE TABLE IF NOT EXISTS draft(id INTEGER PRIMARY KEY, position TEXT, rows INTEGER)')
                connection.execute('CREATE TABLE IF NOT EXISTS draft_fragment(raw BLOB)')
            record = connection.execute('SELECT position,rows FROM draft WHERE id=1').fetchone()
            position, row_count = (json.loads(record[0]), record[1]) if record else ({'directory': 0, 'bindings': bindings}, 0)
            if position['bindings'] != bindings:
                raise DataCorruptionError('runtime_archive_rebuild_generation_changed')
            rows, examined, consumed, fragment, clear_fragment = _populate_rebuilt_index(
                paths, connection, position, bindings, budget=(max_entries, max_bytes), deadline=deadline,
            )
            if _runtime_rebuild_generations(paths) != bindings:
                raise DataCorruptionError('runtime_archive_directory_changed')
            complete = position['directory'] == len(_RUNTIME_DIRECTORIES)
            # 扫描到期后只提交已核验的行、片段和位置，沿原草稿事务且不等待 SQLite 锁。
            with connection:
                connection.execute('BEGIN')
                if clear_fragment:
                    connection.execute('DELETE FROM draft_fragment')
                if fragment:
                    connection.execute('INSERT INTO draft_fragment VALUES (?)', (fragment,))
                for directory, name, month, digest in rows:
                    inserted = connection.execute(
                        'INSERT OR IGNORE INTO files VALUES (?,?,?,?)', (directory, name, month, digest),
                    ).rowcount
                    row_count += inserted
                    if not inserted:
                        connection.execute('UPDATE files SET month=?,digest=? WHERE directory=? AND name=? AND month<?',
                                           (month, digest, directory, name, month))
                if complete:
                    connection.execute('DROP TABLE draft_fragment')
                    connection.execute('DROP TABLE draft')
                else:
                    connection.execute('INSERT OR REPLACE INTO draft VALUES(1,?,?)', (json.dumps(position), row_count))
            if not complete:
                pending = True
                return False, examined, consumed
        published = False
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
        else:
            published = True
        temporary.unlink(missing_ok=True)
        if path.is_symlink():
            raise DataCorruptionError('runtime_archive_index_symlink')
        require_plain_sqlite_files(path, beneath=paths.root)
        with closing(open_budgeted_sqlite(path, path.absolute().as_uri() + '?mode=rw', uri=True, timeout=0.0)):
            pass
        if published:
            logger.warning('GATEWAY_ARCHIVE_INDEX_REBUILT root=%s rows=%s', paths.root, row_count)
        return True, examined, consumed
    except BlockingIOError:
        pending = True
        raise
    finally:
        if not pending:
            temporary.unlink(missing_ok=True)


def _index(paths, *, writable=False, deadline=None):
    from ..io.sqlite_pool import open_budgeted_sqlite

    check_io_deadline(deadline)
    archive = paths.root / 'archive'
    if archive.is_symlink():
        raise DataCorruptionError('runtime_archive_symlink')
    path = archive / _RUNTIME_LOCATOR
    if path.is_symlink():
        raise DataCorruptionError('runtime_archive_index_symlink')
    if (archive / 'runtime-files-published.json').is_symlink():
        raise DataCorruptionError('runtime_archive_marker_symlink')
    try:
        path.lstat()
    except FileNotFoundError:
        for published in ('runtime-files-published.json', *_RUNTIME_DIRECTORIES):
            try:
                (archive / published).lstat()
            except FileNotFoundError:
                continue
            raise DataCorruptionError('runtime_archive_index_missing') from None
        if not writable:
            return None
        ensure_private_sqlite_birth(path)
    check_io_deadline(deadline)
    timeout = 0.01 if deadline is None else min(0.01, max(0.0, deadline - time.monotonic()))
    connection = open_budgeted_sqlite(path, str(path) if writable else path.absolute().as_uri() + '?mode=ro',
                                     uri=not writable, timeout=timeout)
    try:
        if writable:
            connection.execute(_RUNTIME_TABLE_SQL)
    except BaseException:
        connection.close()
        raise
    return connection


# LLM: 降级查找须绑定资格检查时的冷目录身份；目录消失或替换不能把已消费输入变成首次请求。
# 函数用途: 通过索引或丢索引时的冷副本查找一个运行时归档文件。
class PackedRuntimeFile(bytes):
    """已经按定位器核验的快照，保留归档调用者使用的文件读取方法。"""

    def read_bytes(self) -> bytes:
        return bytes(self)

    def read_text(self, encoding="utf-8", errors="strict") -> str:
        return self.decode(encoding, errors)


def lookup_runtime_file(paths, directory: str, name: str, *, deadline=None,
                        wait_for_segment_index: bool = False) -> Path | PackedRuntimeFile | None:
    from ..user_space import kept_files

    if directory == "client_outbox":
        return _lookup_monthly_file(paths, directory, name, deadline=deadline)
    if directory not in ("input_receipts", "responses", "requests/terminal") or Path(name).name != name:
        raise ValueError("invalid_runtime_archive_key")
    check_io_deadline(deadline)
    hot = paths.root / directory / name
    if kept_files.active_ref(hot) is not None:
        found = kept_files.read_with_stat(hot)
        if found is not None:
            return PackedRuntimeFile(found[0])
    elif os.path.lexists(hot):
        return hot
    if directory == "input_receipts":
        try:
            packed = lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline,
                                                     wait_for_index=wait_for_segment_index)
        except (DataCorruptionError, FileNotFoundError):
            old = _lookup_monthly_file(paths, directory, name, deadline=deadline)
            if old is not None:
                return old
            raise
        if packed is not None:
            return PackedRuntimeFile(packed)
        old = _lookup_monthly_file(paths, directory, name, deadline=deadline)
        if old is not None:
            return old
    from .owner_retention import lookup_sealed_receipt
    raw = lookup_sealed_receipt(paths, f"{directory}/{name}", deadline=deadline)
    return PackedRuntimeFile(raw) if raw is not None else None


def _lookup_monthly_file(paths, directory: str, name: str, *, deadline=None) -> Path | None:
    if directory not in {'input_receipts', 'client_outbox'} or Path(name).name != name:
        raise ValueError('invalid_runtime_archive_key')
    try:
        connection = _index(paths, deadline=deadline)
    except DataCorruptionError as exc:
        if str(exc) != 'runtime_archive_index_missing':
            raise
        cold_directories = [_cold_directory(paths, candidate)
                            for candidate in ('input_receipts', 'client_outbox')]
        if not any(folder is not None for folder in cold_directories):
            raise
        bindings = [(folder, folder.lstat()) for folder in cold_directories if folder is not None]
        if deadline is None:
            copy = _cold_copy(paths, directory, name)
        else:
            copy = _cold_copy(paths, directory, name, deadline=deadline)
        _verify_cold_bindings(paths, bindings)
        return copy
    if connection is None:
        return None
    try:
        check_io_deadline(deadline)
        row = connection.execute('SELECT month,digest FROM files WHERE directory=? AND name=?', (directory, name)).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    month, digest = row
    if type(month) is not str or len(month) != 6 or not month.isascii() or not month.isdigit():
        raise DataCorruptionError('runtime_archive_month_invalid')
    check_io_deadline(deadline)
    raw = read_bytes_beneath(paths.root, ('archive', directory, month, name),
                             max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True)
    if raw is None or cold_segment_engine.sha256_hex(raw) != digest:
        raise DataCorruptionError('runtime_archive_bytes_missing_or_changed')
    return paths.root / 'archive' / directory / month / name


# 输入保留原T；TUI保留原session transition，且始终再取原JSON锁。所有取锁均非阻塞。
@contextmanager
def _entry_guard(paths, directory, path):
    if directory == 'input_receipts':
        with try_gateway_turn_transition(paths, path.stem) as acquired:
            if not acquired:
                raise BlockingIOError('runtime_retention_turn_busy')
            yield
    else:
        with locked_file_transition(path.with_name(f'.{path.name}.transition'), blocking=False):
            yield


# 客户端outbox存储的是未确认集合，不是每行终态日志；只有规范空集合才是可移动终态。
def _terminal_timestamp(paths, directory, path, row):
    if directory == 'input_receipts':
        from .input_delivery_service import (
            GatewayInputReceipt,
            _is_retired_input_receipt,
            _validate_prepared_request,
        )
        if _is_retired_input_receipt(row):
            return None
        receipt = GatewayInputReceipt.from_dict(row)
        _validate_prepared_request(receipt)
        if receipt.request_id != path.stem or receipt.state != 'consumed' or receipt.reconcile_error:
            return None
        metadata = receipt.prepared_request.get('metadata', {})
        if isinstance(metadata, dict) and any(metadata.get(key) is not None
                                              for key in ('plugin_provenance', 'plugin_execution_policy')):
            # plugin_host.requests仍按key读取原路径且不属于W1；保留其原权威，不能把已消费当无引用。
            return None
        keys = {receipt.request_id, receipt.target_turn_id} - {''}
        if any(Path(key).name != key or "\\" in key or "\x00" in key for key in keys):
            return None
        if any(gateway_record_exists(folder / f'{key}.json') for folder in (paths.inbox, paths.processing) for key in keys):
            return None
    else:
        if row.get('schema_version') not in {'tui_active_input_outbox.v1', 'tui_active_input_outbox.v2',
                                             'tui_active_input_outbox.v3', 'tui_control_operation_outbox.v1'}:
            return None
        if row.get('entries') != {}:
            return None
    timestamp = row.get('updated_at')
    if type(timestamp) not in (int, float) or not math.isfinite(timestamp) or timestamp <= 0:
        return None
    return timestamp


# 先建立首次索引，再fsync发布标记/原字节并提交定位；失败保原件，旧索引丢失禁止重新建空库。
# 读口经封存索引回落后（SCALE-FU-01），input与outbox一样在定位核实、前像重核后移除松散原件；
#   已封存但旧版本保留的原件重走幂等发布后同样移除。plugin来源与仍在inbox/processing的输入不算终态。
def _archive_one(paths, directory, path, *, before, max_bytes, deadline):
    with _entry_guard(paths, directory, path), locked_json_path(path, blocking=False):
        if directory == "input_receipts" and gateway_terminal_packing_policy(paths) is not None:
            # 此 owner 的输入已交给两阶段车道，月度迁移不能抢先删除七天回滚原件。
            return 0, False
        try:
            raw = read_bytes_beneath(paths.root, (directory, path.name),
                                     max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True)
        except ManagedFileReadLimitExceeded as exc:
            raise _RuntimeFileKept('INPUT_RECEIPT_UNREADABLE') from exc
        if raw is None:
            return 0, False
        # 源记录自身解析/校验的拒绝是确定性的：按其登记码保留原件，不进入阶段错误。
        try:
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise DataCorruptionError('runtime_retention_invalid_object')
            timestamp = _terminal_timestamp(paths, directory, path, row)
        except (ValueError, DataCorruptionError, StandaloneSourceUnproven) as exc:
            raise _RuntimeFileKept(getattr(exc, 'reason_code', '') or getattr(exc, 'error_code', '')
                                   or 'INPUT_RECEIPT_UNREADABLE') from exc
        if timestamp is None or timestamp >= before:
            return 0, False
        if len(raw) > max_bytes or time.monotonic() >= deadline:
            return 0, True
        month = datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y%m')
        parts = ('archive', directory, month, path.name)
        existing = read_bytes_beneath(paths.root, parts, max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True)
        if existing is not None and existing != raw:
            raise DataCorruptionError('runtime_archive_conflict')
        check_io_deadline(deadline)
        connection = _index(paths, writable=True, deadline=deadline)
        try:
            marker_parts = ('archive', 'runtime-files-published.json')
            marker = b'{"schema_version":"gateway_runtime_files_published.v1"}\n'
            published = read_bytes_beneath(paths.root, marker_parts,
                max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True)
            if published is None:
                write_bytes_atomic_beneath(paths.root, marker_parts, marker)
            elif published != marker:
                raise DataCorruptionError('runtime_archive_marker_invalid')
            if existing is None:
                write_bytes_atomic_beneath(paths.root, parts, raw)
            digest = cold_segment_engine.sha256_hex(raw)
            with connection:
                connection.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,?)',
                    (directory, path.name, month, digest))
        finally:
            connection.close()
        if time.monotonic() >= deadline:
            return 0, True
        if _lookup_monthly_file(paths, directory, path.name, deadline=deadline) is None:
            raise DataCorruptionError('runtime_archive_publication_missing')
        if read_bytes_beneath(paths.root, (directory, path.name),
                              max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True) != raw:
            return 0, False
        check_io_deadline(deadline)
        parent = open_directory_beneath(paths.root, (directory,), require_dir_fd=True)
        try:
            os.unlink(path.name, dir_fd=parent)
        finally:
            os.close(parent)
        return len(raw), False


# LLM: 维护锁内先修复缺失冷索引，即使没有新终态；修复失败保留源文件并按原报告协议返回错误。
# 函数用途: 有界封存旧运行时文件，并在维护路径修复丢失的归档定位器。
def _archive_kept_inputs_slice(paths, *, cutoff, max_entries, max_bytes, deadline, result):
    from ..user_space import kept_files

    if gateway_terminal_packing_policy(paths) is not None:
        result['complete'] = True
        return
    cutoff_ns = int(cutoff * 1_000_000_000)
    folder = paths.root / 'input_receipts'
    after_mtime_ns, after_key = -1, ''
    reached_end = False
    hit_budget = False
    kept_diag = None
    marker_parts = ('archive', 'runtime-files-published.json')
    marker = b'{"schema_version":"gateway_runtime_files_published.v1"}\n'
    while result['scanned_entries'] < max_entries and time.monotonic() < deadline:
        page_limit = min(max_entries - result['scanned_entries'], 64)
        page, page_reached_end = kept_files.older_than_page(
            folder, cutoff_ns, after_mtime_ns=after_mtime_ns, after_key=after_key,
            limit=page_limit, pattern='*.json',
        )
        if not page:
            reached_end = True
            break
        snapshot = kept_files.read_batch(
            paths.root, [('gateway_input_receipt', name) for name, _, _ in page], scope='gateway',
        )
        pending_index = []
        cas_items = []
        for name, mtime_ns, _ in page:
            if time.monotonic() >= deadline:
                hit_budget = True
                break
            after_mtime_ns, after_key = mtime_ns, name
            result['scanned_entries'] += 1
            entry = snapshot.get(('gateway_input_receipt', name))
            if entry is None:
                continue
            raw, _, rev = entry
            if len(raw) > _RuntimeScans.max_file_bytes:
                result['kept_entries'] += 1
                if kept_diag is None:
                    kept_diag = {'directory': 'input_receipts', 'code': 'INPUT_RECEIPT_UNREADABLE',
                                 'name': name, 'error_type': 'ManagedFileReadLimitExceeded', 'entries': 0}
                kept_diag['entries'] += 1
                continue
            try:
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise DataCorruptionError('runtime_retention_invalid_object')
                timestamp = _terminal_timestamp(paths, 'input_receipts', folder / name, row)
            except (ValueError, DataCorruptionError, StandaloneSourceUnproven) as exc:
                code = getattr(exc, 'reason_code', '') or getattr(exc, 'error_code', '') or 'INPUT_RECEIPT_UNREADABLE'
                result['kept_entries'] += 1
                if kept_diag is None:
                    kept_diag = {'directory': 'input_receipts', 'code': code, 'name': name,
                                 'error_type': type(exc).__name__, 'entries': 0}
                kept_diag['entries'] += 1
                continue
            if timestamp is None or timestamp >= cutoff:
                continue
            if len(raw) > max_bytes - result['bytes']:
                hit_budget = True
                break
            month = datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y%m')
            parts = ('archive', 'input_receipts', month, name)
            try:
                existing = read_bytes_beneath(paths.root, parts, max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True)
            except (OSError, DataCorruptionError) as exc:
                result['errors'].append({'name': name, 'error_type': type(exc).__name__})
                continue
            if existing is not None and existing != raw:
                result['errors'].append({'name': name, 'error_type': 'DataCorruptionError'})
                continue
            pending_index.append((name, month, parts, raw, existing is None, rev))
            result['bytes'] += len(raw)
        if pending_index:
            try:
                check_io_deadline(deadline)
                connection = _index(paths, writable=True, deadline=deadline)
            except BlockingIOError:
                hit_budget = True
                break
            except (OSError, ValueError, DataCorruptionError, sqlite3.Error) as exc:
                result['errors'].append({'name': pending_index[0][0], 'error_type': type(exc).__name__})
            else:
                try:
                    published = read_bytes_beneath(
                        paths.root, marker_parts, max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True,
                    )
                    if published is None:
                        write_bytes_atomic_beneath(paths.root, marker_parts, marker)
                    elif published != marker:
                        raise DataCorruptionError('runtime_archive_marker_invalid')
                    rows_to_insert = []
                    for name, month, parts, raw, need_write, rev in pending_index:
                        try:
                            if need_write:
                                write_bytes_atomic_beneath(paths.root, parts, raw)
                        except (OSError, ValueError, DataCorruptionError) as exc:
                            result['errors'].append({'name': name, 'error_type': type(exc).__name__})
                            continue
                        rows_to_insert.append(('input_receipts', name, month, cold_segment_engine.sha256_hex(raw)))
                        cas_items.append(('gateway_input_receipt', name, rev))
                    if rows_to_insert:
                        with connection:
                            connection.executemany('INSERT OR REPLACE INTO files VALUES(?,?,?,?)', rows_to_insert)
                except (OSError, ValueError, DataCorruptionError, sqlite3.Error) as exc:
                    result['errors'].append({'name': pending_index[0][0], 'error_type': type(exc).__name__})
                    cas_items.clear()
                finally:
                    connection.close()
                if cas_items:
                    deleted = kept_files.delete_batch_cas(paths.root, cas_items, scope='gateway', durable=True)
                    result['archived_entries'] += len(deleted)
        if hit_budget or page_reached_end:
            if not hit_budget:
                reached_end = True
            break
    result['complete'] = reached_end and not hit_budget
    if result['complete'] and kept_diag is not None:
        result['kept'] = kept_diag


def archive_terminal_slice(paths, *, directory: str, before: float, max_entries: int = 128,
                           max_ms: float = 50, retention_days: float = 7,
                           max_bytes: int = 4 * 1048576, deadline: float | None = None) -> dict:
    """封存一片旧终态并移除已核实的松散原件；before不越过七天，跨slice继续原目录枚举。"""
    from ..user_space import kept_files

    if directory not in {'input_receipts', 'client_outbox'}:
        raise ValueError('runtime_retention_directory_not_enabled')
    if (type(max_entries) is not int or max_entries < 1 or type(max_bytes) is not int or max_bytes < 1
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in (before, max_ms, retention_days))
            or max_ms <= 0 or retention_days < 0):
        raise ValueError('invalid_runtime_retention_budget')
    cutoff = min(before, time.time() - retention_days * 86400)
    result = {'archived_entries': 0, 'scanned_entries': 0, 'bytes': 0, 'errors': [], 'complete': False,
              'kept_entries': 0}
    local_deadline = time.monotonic() + max_ms / 1000
    deadline = local_deadline if deadline is None else min(local_deadline, deadline)
    folder = paths.root / directory
    archive = paths.root / 'archive'
    kept_enabled = directory == 'input_receipts' and kept_files.is_enabled(paths.root, scope='gateway')
    if time.monotonic() >= deadline:
        return result
    if not folder.exists() and not kept_enabled and not archive.exists():
        return {**result, 'complete': True}
    key = str(folder.absolute())
    with ExitStack() as guards:
        try:
            guards.enter_context(locked_json_path(archive / 'runtime-files-maintenance', blocking=False))
            guards.enter_context(locked_json_path(archive / f'{directory}-maintenance', blocking=False))
        except BlockingIOError:
            return {**result, 'deferred_reason': 'runtime_archive_maintenance_busy'}
        try:
            if not (archive / _RUNTIME_LOCATOR).exists():
                bindings = _runtime_rebuild_generations(paths)
                if bindings:
                    # 旧版本仍按各自目录锁封存。跨目录恢复先借另一侧原锁，再绑定双域源身份。
                    other = next(name for name in _RUNTIME_DIRECTORIES if name != directory)
                    try:
                        guards.enter_context(locked_json_path(archive / f'{other}-maintenance', blocking=False))
                    except BlockingIOError:
                        return {**result, 'deferred_reason': 'runtime_archive_maintenance_busy'}
                    bindings = _runtime_rebuild_generations(paths)
                    if not bindings:
                        raise DataCorruptionError('runtime_archive_directory_changed')
                    complete, inspected, used = _rebuild_index(
                        paths, archive / _RUNTIME_LOCATOR, bindings, max_entries=max_entries,
                        max_bytes=max_bytes, deadline=deadline,
                    )
                    result['scanned_entries'] = inspected
                    result['bytes'] = used
                    if not complete:
                        return {**result, 'deferred_reason': 'runtime_archive_locator_rebuild_pending'}
        except BlockingIOError:
            return {**result, 'deferred_reason': 'runtime_archive_locator_rebuild_pending'}
        except (OSError, ValueError, DataCorruptionError, sqlite3.Error) as exc:
            with _RuntimeScans.lock:
                _close_scan(key)
            result['errors'].append({'name': _RUNTIME_LOCATOR, 'error_type': type(exc).__name__})
            return {**result, 'complete': True}
        if kept_enabled:
            _archive_kept_inputs_slice(
                paths, cutoff=cutoff, max_entries=max_entries, max_bytes=max_bytes,
                deadline=deadline, result=result,
            )
            if not result['complete'] or not folder.exists():
                return result
            result['complete'] = False
        if not folder.exists():
            return {**result, 'complete': True}
        # 逐层nofollow验证规范根，不能经目录链接把维护扩展到其它空间。
        fd = open_directory_beneath(paths.root, (directory,), require_dir_fd=True)
        os.close(fd)
        return _archive_hot_slice(paths, directory, folder, key, cutoff, max_entries, max_bytes, deadline, result)


def _archive_hot_slice(paths, directory, folder, key, cutoff, max_entries, max_bytes, deadline, result):
    with _RuntimeScans.lock:
        iterator = _RuntimeScans.entries.pop(key, None)
    if iterator is None:
        iterator = _RuntimeIterator(_directory_entries(folder))
    try:
        while result['scanned_entries'] < max_entries and time.monotonic() < deadline:
            try:
                entry = next(iterator)
            except StopIteration:
                result['complete'] = True
                if iterator.kept is not None:
                    result['kept'] = iterator.kept
                break
            result['scanned_entries'] += 1
            if entry.name.startswith('.') or not entry.name.endswith('.json') or not entry.is_file(follow_symlinks=False):
                continue
            try:
                size, exhausted = _archive_one(paths, directory, Path(entry.path), before=cutoff,
                    max_bytes=max_bytes - result['bytes'], deadline=deadline)
                result['bytes'] += size
                result['archived_entries'] += bool(size)
                if exhausted:
                    iterator.pending = entry
                    break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    iterator.pending = entry
                    break
                result['errors'].append({'name': entry.name, 'error_type': type(exc).__name__})
            except _RuntimeFileKept as kept:
                result['kept_entries'] += 1
                if iterator.kept is None:
                    iterator.kept = {'directory': directory, 'code': kept.code, 'name': entry.name,
                                     'error_type': type(kept.__cause__).__name__, 'entries': 0}
                iterator.kept['entries'] += 1
            except (OSError, ValueError, DataCorruptionError, sqlite3.Error) as exc:
                result['errors'].append({'name': entry.name, 'error_type': type(exc).__name__})
    except BaseException:
        iterator.close()
        raise

    if result['complete']:
        iterator.close()
    else:
        with _RuntimeScans.lock:
            _RuntimeScans.entries[key] = iterator
            while len(_RuntimeScans.entries) > _RuntimeScans.max_directories:
                _close_scan(next(iter(_RuntimeScans.entries)))
    return result


_DIRECTORIES = ("input_receipts", "responses", "requests/terminal")
_COHORT_PROJECTIONS = ("requests/done", "requests/failed", "projection_state/terminal_complete")
_COHORT_STREAMS = ("requests/done", "requests/failed", "responses")
# 沿用 owner 回执维护的终态年龄。旧散件另从其自身段发表时间计算冷静期。
_COHORT_RETENTION_SECONDS = 7 * 86400
_INDEX = "terminal-segments.sqlite3"
_SEGMENTS = ("archive", "segments")
_SEGMENT = re.compile(r"(day|week)-\d{4}-\d{2}-\d{2}-[0-9a-f]{32}\.jsonl\Z")
_COMMIT_PREFIX = b'{"published":'
# 单个 Gateway 终态段的默认体积上限。
_DEFAULT_BYTES = 50 * 1024 * 1024
# 单个 Gateway 根可保留的待回收终态散件对数。
_TERMINAL_LOOSE_QUEUE_ENTRIES = 4096
# 单次完成最多访问的旧散件对数，包含队列满时的淘汰。
_TERMINAL_LOOSE_DUE_BATCH_COUNT = 4
# 封存索引（回滚日志）读写双方等对方占锁的原生忙等上限（秒）：写者提交持 PENDING/EXCLUSIVE 时读者有界等完，不零等待即判忙。
_ARCHIVE_INDEX_LOCK_WAIT_SECONDS = 1.0
_terminal_loose_roots_lock = threading.Lock()
_terminal_loose_roots: dict[Path, _TerminalLooseQueue] = {}


class _TerminalLooseQueue:
    def __init__(self, grace_seconds: float):
        self.grace_seconds = grace_seconds
        self.policy_ready = False
        # 仅在原 terminal-segment-scan 锁内访问；只缓存可重扫位置，不缓存待回放正文或发表凭证。
        self.scan_progress: tuple[tuple, str, float] | None = None
        self.lock = threading.Lock()
        self.entries: deque[tuple[float, str]] = deque(maxlen=_TERMINAL_LOOSE_QUEUE_ENTRIES)
        self.names: set[str] = set()

    def remember(self, due: float, name: str) -> bool:
        with self.lock:
            if name in self.names:
                return True
            if len(self.names) == self.entries.maxlen:
                return False
            self.entries.append((due, name))
            self.names.add(name)
            return True


_MAX_BODY = _DEFAULT_BYTES
_MAX_FRAME = 2 * _MAX_BODY
_ROW = ("SELECT segment,offset,length,sha256,original_relpath,packed_at,is_legacy "
        "FROM gw_seg_files WHERE directory=? AND name=?")
_GW_SEG_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS gw_seg_files(directory TEXT,name TEXT,segment TEXT,offset INTEGER,length INTEGER,"
    "sha256 TEXT,original_relpath TEXT,packed_at REAL,is_legacy INTEGER,PRIMARY KEY(directory,name))",
    "CREATE TABLE IF NOT EXISTS gw_seg_tails(bucket TEXT PRIMARY KEY,segment TEXT,size INTEGER)",
    "CREATE TABLE IF NOT EXISTS gw_seg_scan(id INTEGER PRIMARY KEY,state TEXT)",
    "CREATE TABLE IF NOT EXISTS gw_seg_policy(id INTEGER PRIMARY KEY,period TEXT,max_bytes INTEGER)",
    "CREATE TABLE IF NOT EXISTS gw_seg_cohort(name TEXT PRIMARY KEY,completed_at REAL NOT NULL,stream_only INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS gw_seg_cohort_due ON gw_seg_cohort(stream_only,completed_at,name)",
)
_LEGACY_SEG_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS files(directory TEXT,name TEXT,segment TEXT,offset INTEGER,length INTEGER,"
    "sha256 TEXT,original_relpath TEXT,packed_at REAL,is_legacy INTEGER,PRIMARY KEY(directory,name)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS tails(bucket TEXT PRIMARY KEY,segment TEXT,size INTEGER)",
    "CREATE TABLE IF NOT EXISTS scan(id INTEGER PRIMARY KEY,state TEXT)",
    "CREATE TABLE IF NOT EXISTS policy(id INTEGER PRIMARY KEY,period TEXT,max_bytes INTEGER)",
    "CREATE TABLE IF NOT EXISTS terminal_cohort(name TEXT PRIMARY KEY,completed_at REAL NOT NULL,stream_only INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS terminal_cohort_due ON terminal_cohort(stream_only,completed_at,name)",
)
_GW_SEG_READY_ROOTS: set[Path] = set()


def _key(directory, name):
    if not is_gateway_terminal_segment_key(directory, name):
        raise ValueError("invalid_gateway_segment_key")
    return (*directory.split("/"), name)


def is_gateway_terminal_segment_key(directory, name):
    if not isinstance(name, str) or name.startswith(".") or any(char in name for char in ("/", "\\", "\x00")):
        return False
    return (directory in (*_DIRECTORIES, *_COHORT_PROJECTIONS) and len(name) > 5 and name.endswith(".json")
            or directory in _COHORT_STREAMS and len(name) > 13 and name.endswith(".chunks.jsonl"))


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


# LLM: 回滚日志提交期间读者拿不到 SHARED，零等待会把毫秒级提交变成整轮失败；读者在等提交时各占一条单库连接额度，
#   后到者又会因额度暂满被拒。两类暂不可读共用同一有界窗口：调用方截止更紧或显式等索引时到截止为止，否则
#   _ARCHIVE_INDEX_LOCK_WAIT_SECONDS。忙等只在撞锁或额度满时发生，无竞争读路径不变；窗口用尽仍按原错误上报。
# 函数用途: 打开封存索引只读连接，写者提交与连接额度暂满都在有界窗口内等完。
@contextmanager
def _archive_index_connection(index, connect, *, deadline=None, wait_for_index: bool = False):
    from ..common.directory_lock import FILE_LOCK_RETRY_INTERVAL_SECONDS
    from ..io.readonly_sqlite import ProjectionReadUnavailableError
    from ..io.sqlite_pool import SQLITE_READ_CAPACITY_REASONS

    window = time.monotonic() + _ARCHIVE_INDEX_LOCK_WAIT_SECONDS
    if deadline is not None and (wait_for_index or deadline <= window):
        options, window = {"deadline": deadline}, deadline
    else:
        options = {"timeout": _ARCHIVE_INDEX_LOCK_WAIT_SECONDS}
    while True:
        stack = ExitStack()
        try:
            db = stack.enter_context(connect(index, blocking=True, require_private_directory=False, **options))
        except ProjectionReadUnavailableError as exc:
            # 连接池已按自身上限排队等过一轮；窗口未尽就隔一个重试间隔重新排队，不超过同一窗口。
            remaining = window - time.monotonic()
            if exc.reason not in SQLITE_READ_CAPACITY_REASONS or remaining <= 0:
                raise
            time.sleep(min(remaining, FILE_LOCK_RETRY_INTERVAL_SECONDS))
            continue
        with stack:
            yield db
        return


def _archived_rows(paths):
    """段里每条记录都自带去处、摘要和提交位：定位表没了就照它们重新登记，归档过的请求不会变成“没有这回事”。"""
    damaged = 0
    for segment in sorted(os.listdir(paths.root.joinpath(*_SEGMENTS))):
        if not _SEGMENT.fullmatch(segment):
            continue
        with os.fdopen(open_readonly_file_beneath(paths.root, (*_SEGMENTS, segment)), "rb") as source:
            offset = 0
            while head := source.readline(DEFAULT_BUFFER_SIZE):  # 正文之前的字段不到一千字节，都在这一段里
                part, length = head, len(head)
                while not part.endswith(b"\n") and (part := source.readline(DEFAULT_BUFFER_SIZE)):
                    length += len(part)
                # 提交位为 0 的整帧和中断留下的半截尾帧都没有发表过。
                if part.endswith(b"\n") and head.startswith(_COMMIT_PREFIX + b"1,"):
                    try:
                        record = json.loads(head[:head.index(b',"body":')] + b"}")
                        directory, _, name = record["original_relpath"].rpartition("/")
                        row = (directory, name, segment, offset, length, record["sha256"], record["original_relpath"],
                               record["packed_at"], int(record["is_legacy"]))
                    # keep: 计入 GATEWAY_SEGMENT_FRAMES_DAMAGED；段文件原样留着，只有这一条登记不回来。
                    except (ValueError, KeyError):
                        damaged += 1
                    else:
                        yield row
                offset += length
    if damaged:
        logger.warning("GATEWAY_SEGMENT_FRAMES_DAMAGED count=%s 归档里有读不懂的记录，已跳过，其余照常登记", damaged)


def _set_aside_damaged_segment_index(paths, index, error, *, force: bool = False) -> bool:
    """定位表坏了就改名留着，下一次打开按段文件重建；不然每个人的答复都卡在这一份表上。"""
    from .recovery_pending_index import _set_aside_damaged_projection, structurally_damaged

    if not force and not structurally_damaged(error):
        return False
    with (_projection_directory(index, read_only=True, require_private_directory=False) as (parent, _),
          locked_json_path(index, blocking=False)):
        _set_aside_damaged_projection(index, parent, _regular_identity(index, require_owner=True), error)
    return True


# LLM: 共享库的连接默认给 sqlite3.Row：它和元组比较永远不等，也写不进 JSON。续点、定位器都按元组比对和保存。
# 类用途: 让终态段索引的查询一律返回普通元组。
class _PlainRows:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def execute(self, sql: str, params=()):
        cursor = self._conn.cursor()
        cursor.row_factory = None
        return cursor.execute(sql, params)


class _GatewaySegHandle:
    """将终态段索引的短写事务与池化读连接委托给 gateway_state.sqlite3。"""

    def __init__(self, root: Path):
        self._root = root
        self._txn_cm = None
        self._active_conn: sqlite3.Connection | None = None

    def __enter__(self):
        from ..user_space import kept_files

        self._txn_cm = kept_files.transaction(self._root, scope="gateway", durable=True)
        self._active_conn = self._txn_cm.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        cm, self._txn_cm, self._active_conn = self._txn_cm, None, None
        if cm is not None:
            return cm.__exit__(exc_type, exc, tb)
        return False

    def execute(self, sql: str, params=()):
        if self._active_conn is not None:
            return _PlainRows(self._active_conn).execute(sql, params)
        from ..user_space import kept_files

        with kept_files._borrow_read_connection(self._root, "gateway") as conn:
            return _MaterializedCursor(_PlainRows(conn).execute(sql, params).fetchall())

    def executemany(self, sql: str, seq):
        if self._active_conn is not None:
            return self._active_conn.executemany(sql, seq)
        raise RuntimeError("gateway_segment_executemany_requires_transaction")


class _MaterializedCursor:
    def __init__(self, rows: list):
        self._rows = rows
        self._pos = 0

    def fetchone(self):
        if self._pos < len(self._rows):
            row = self._rows[self._pos]
            self._pos += 1
            return row
        return None

    def fetchall(self):
        rest = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rest


def _unlink_legacy_segment_index(index: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{index}{suffix}").unlink(missing_ok=True)


def _migrate_legacy_segment_index(paths: GatewayPaths) -> None:
    """单次 durable 事务把旧 archive/terminal-segments.sqlite3 迁入 gateway_state.sqlite3，提交后再删旧文件。"""
    from ..user_space import kept_files
    from .recovery_pending_index import structurally_damaged

    index = paths.root / "archive" / _INDEX
    try:
        st = index.lstat()
    # absent: 旧 archive/terminal-segments.sqlite3 不存在，无需迁移。
    except FileNotFoundError:
        return
    if st.st_size == 0:
        _set_aside_damaged_segment_index(paths, index, ValueError("preexisting_empty_segment_index"), force=True)
        return
    files_rows, tails_rows, scan_rows, policy_rows, cohort_rows = [], [], [], [], []
    try:
        with closing(sqlite3.connect(str(index), timeout=_ARCHIVE_INDEX_LOCK_WAIT_SECONDS)) as src:
            tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "files" in tables:
                files_rows = src.execute(
                    "SELECT directory,name,segment,offset,length,sha256,original_relpath,packed_at,is_legacy FROM files"
                ).fetchall()
            if "tails" in tables:
                tails_rows = src.execute("SELECT bucket,segment,size FROM tails").fetchall()
            if "scan" in tables:
                scan_rows = src.execute("SELECT id,state FROM scan").fetchall()
            if "policy" in tables:
                policy_rows = src.execute("SELECT id,period,max_bytes FROM policy").fetchall()
            if "terminal_cohort" in tables:
                cohort_rows = src.execute("SELECT name,completed_at,stream_only FROM terminal_cohort").fetchall()
    except sqlite3.DatabaseError as exc:
        if not structurally_damaged(exc):
            raise
        _set_aside_damaged_segment_index(paths, index, exc)
        return
    with kept_files.transaction(paths.root, scope="gateway", durable=True) as db:
        for statement in _GW_SEG_SCHEMA:
            db.execute(statement)
        if files_rows:
            db.executemany("INSERT OR IGNORE INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,?)", files_rows)
        if tails_rows:
            db.executemany("INSERT OR IGNORE INTO gw_seg_tails VALUES(?,?,?)", tails_rows)
        if scan_rows:
            db.executemany("INSERT OR IGNORE INTO gw_seg_scan VALUES(?,?)", scan_rows)
        if policy_rows:
            db.executemany("INSERT OR IGNORE INTO gw_seg_policy VALUES(?,?,?)", policy_rows)
        if cohort_rows:
            db.executemany("INSERT OR IGNORE INTO gw_seg_cohort VALUES(?,?,?)", cohort_rows)
    _unlink_legacy_segment_index(index)


def _segments_dir_stamp(paths: GatewayPaths) -> tuple | None:
    folder = paths.root.joinpath(*_SEGMENTS)
    try:
        info = folder.lstat()
    # absent: archive/segments 目录不存在，没有需要扫描的段文件。
    except FileNotFoundError:
        return None
    entries = []
    with os.scandir(folder) as it:
        for entry in it:
            if _SEGMENT.fullmatch(entry.name):
                st = entry.stat(follow_symlinks=False)
                entries.append((entry.name, st.st_size, st.st_mtime_ns))
    entries.sort()
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, tuple(entries))


def _ensure_gw_seg_ready(paths: GatewayPaths) -> None:
    from ..user_space import kept_files

    root_key = Path(os.path.realpath(paths.root))
    legacy_index = paths.root / "archive" / _INDEX
    if _present(legacy_index):
        _migrate_legacy_segment_index(paths)
    with _terminal_loose_roots_lock:
        if root_key in _GW_SEG_READY_ROOTS:
            return
    with kept_files.transaction(paths.root, scope="gateway", durable=True) as db:
        for statement in _GW_SEG_SCHEMA:
            db.execute(statement)
        has_scan = db.execute("SELECT 1 FROM gw_seg_scan WHERE id=1").fetchone() is not None
        has_files = db.execute("SELECT 1 FROM gw_seg_files LIMIT 1").fetchone() is not None
        if not has_scan and (has_files or not _present(paths.root / "archive" / "segments")):
            db.execute("INSERT OR IGNORE INTO gw_seg_scan VALUES(1,?)", (json.dumps({"seed_after": None}),))
            has_scan = True
    if not has_scan:
        # 扫段文件并攒齐待插行全部在写事务外完成，避免持网关写锁做磁盘 IO。
        while True:
            before_stamp = _segments_dir_stamp(paths)
            rows = list(_archived_rows(paths)) if before_stamp is not None else []
            if _segments_dir_stamp(paths) != before_stamp:
                continue
            with kept_files.transaction(paths.root, scope="gateway", durable=True) as db:
                if db.execute("SELECT 1 FROM gw_seg_scan WHERE id=1").fetchone() is not None:
                    break
                if _segments_dir_stamp(paths) != before_stamp:
                    continue
                restored = 0
                if rows:
                    restored = db.executemany(
                        "INSERT OR REPLACE INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,?)", rows
                    ).rowcount
                db.execute("INSERT OR IGNORE INTO gw_seg_scan VALUES(1,?)", (json.dumps({"seed_after": ""}),))
            logger.warning(
                "GATEWAY_SEGMENT_INDEX_REBUILT path=%s records=%s",
                kept_files.db_path_for_root(paths.root, "gateway"),
                max(restored, 0),
            )
            break
    with _terminal_loose_roots_lock:
        _GW_SEG_READY_ROOTS.add(root_key)


@contextmanager
def _segment_index(paths, *, write=False, deadline=None, wait_for_index: bool = False):
    from ..runtime_db.recovery_guard import sqlite_attempt_busy_timeout
    from ..user_space import kept_files

    check_io_deadline(deadline)
    gw_db = kept_files.db_path_for_root(paths.root, "gateway")
    legacy_index = paths.root / "archive" / _INDEX
    if not write:
        archived = _present(paths.root / "archive" / "segments")
        has_legacy = _present(legacy_index)
        has_gw = os.path.exists(gw_db)
        if not archived and not has_legacy and not has_gw:
            yield None
            return
        now = time.monotonic()
        window = now + _ARCHIVE_INDEX_LOCK_WAIT_SECONDS
        if deadline is not None and (wait_for_index or deadline <= window):
            wait_ms = max(0, int((deadline - now) * 1000))
        else:
            wait_ms = max(0, int(_ARCHIVE_INDEX_LOCK_WAIT_SECONDS * 1000))
        try:
            if has_legacy or (archived and not has_gw):
                _ensure_gw_seg_ready(paths)
            with kept_files._borrow_read_connection(paths.root, "gateway") as db, sqlite_attempt_busy_timeout(db, wait_ms):
                if archived:
                    has_table = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gw_seg_files'"
                    ).fetchone()
                    has_rows = (has_table is not None
                                and db.execute("SELECT 1 FROM gw_seg_files LIMIT 1").fetchone() is not None)
                    if not has_rows:
                        need_rebuild = True
                    else:
                        need_rebuild = False
                else:
                    need_rebuild = False
                if not need_rebuild:
                    yield _PlainRows(db)
                    check_io_deadline(deadline)
                    return
            with _terminal_loose_roots_lock:
                _GW_SEG_READY_ROOTS.discard(Path(os.path.realpath(paths.root)))
            _ensure_gw_seg_ready(paths)
            with kept_files._borrow_read_connection(paths.root, "gateway") as db, sqlite_attempt_busy_timeout(db, wait_ms):
                yield _PlainRows(db)
        except sqlite3.Error as exc:
            if (exc.sqlite_errorcode & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise BlockingIOError("gateway_terminal_segment_index_busy") from exc
            raise DataCorruptionError("gateway_terminal_segment_index_unreadable") from exc
        check_io_deadline(deadline)
        return
    os.close(open_directory_beneath(paths.root, ("archive",), create=True, require_dir_fd=True))
    try:
        _ensure_gw_seg_ready(paths)
        yield _GatewaySegHandle(paths.root)
    except sqlite3.Error as exc:
        if (exc.sqlite_errorcode & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise BlockingIOError("gateway_terminal_segment_index_busy") from exc
        raise


def _segment_lookup(paths, db, query, params=()):
    """未建终态段表且无旧段时认作尚未启用，避免干扰共享库其他表。"""
    if db is None:
        return None
    try:
        return db.execute(query, params).fetchone()
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
            raise
        if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gw_seg_files'").fetchone() is None
                and not _present(paths.root / "archive" / "segments")):
            return None
        return db.execute(query, params).fetchone()


def export_terminal_segments_to_legacy(paths: GatewayPaths) -> int:
    """将 gateway_state.sqlite3 中的 gw_seg_* 表导出为旧版 archive/terminal-segments.sqlite3（供回滚读回）。"""
    from ..user_space import kept_files

    gw_db = kept_files.db_path_for_root(paths.root, "gateway")
    if not os.path.exists(gw_db):
        return 0
    with kept_files._borrow_read_connection(paths.root, "gateway") as src:
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "gw_seg_files" not in tables:
            return 0
        files_rows = src.execute(
            "SELECT directory,name,segment,offset,length,sha256,original_relpath,packed_at,is_legacy FROM gw_seg_files"
        ).fetchall()
        tails_rows = src.execute("SELECT bucket,segment,size FROM gw_seg_tails").fetchall() if "gw_seg_tails" in tables else []
        scan_rows = src.execute("SELECT id,state FROM gw_seg_scan").fetchall() if "gw_seg_scan" in tables else []
        policy_rows = src.execute("SELECT id,period,max_bytes FROM gw_seg_policy").fetchall() if "gw_seg_policy" in tables else []
        cohort_rows = src.execute("SELECT name,completed_at,stream_only FROM gw_seg_cohort").fetchall() if "gw_seg_cohort" in tables else []
    target = paths.root / "archive" / _INDEX
    target.parent.mkdir(parents=True, exist_ok=True)
    _unlink_legacy_segment_index(target)
    with closing(sqlite3.connect(str(target), timeout=_ARCHIVE_INDEX_LOCK_WAIT_SECONDS)) as dst:
        with dst:
            for stmt in _LEGACY_SEG_SCHEMA:
                dst.execute(stmt)
            if files_rows:
                dst.executemany("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?)", files_rows)
            if tails_rows:
                dst.executemany("INSERT OR REPLACE INTO tails VALUES(?,?,?)", tails_rows)
            if scan_rows:
                dst.executemany("INSERT OR REPLACE INTO scan VALUES(?,?)", scan_rows)
            if policy_rows:
                dst.executemany("INSERT OR REPLACE INTO policy VALUES(?,?,?)", policy_rows)
            if cohort_rows:
                dst.executemany("INSERT OR REPLACE INTO terminal_cohort VALUES(?,?,?)", cohort_rows)
            dst.execute("PRAGMA user_version=2")
    return len(files_rows)


def gateway_terminal_packing_policy(paths, *, deadline=None):
    """读取该 owner 最近一次显式发表的分桶与切段参数。"""
    from ..user_space import kept_files

    if kept_files.is_enabled(paths.root, scope="gateway"):
        return None
    with _segment_index(paths, deadline=deadline) as db:
        return _segment_lookup(paths, db, "SELECT period,max_bytes FROM gw_seg_policy WHERE id=1")


def _release_terminal_loose_root(root, queue):
    with _terminal_loose_roots_lock:
        if _terminal_loose_roots.get(root) is queue:
            del _terminal_loose_roots[root]


def start_gateway_terminal_packing(paths, *, deadline, loose_grace_seconds=0.0):
    """在 Gateway 开始受理前初始化终态写口与重启后的散件回收队列。"""
    from ..user_space import kept_files

    if kept_files.is_enabled(paths.root, scope="gateway"):
        return
    with _terminal_loose_roots_lock:
        queue = _terminal_loose_roots.get(paths.root)
        seed = queue is None
        if seed:
            queue = _TerminalLooseQueue(loose_grace_seconds)
            _terminal_loose_roots[paths.root] = queue
            # 路径别名共享队列，生命周期归持有启动路径的 Gateway。
            weakref.finalize(paths, _release_terminal_loose_root, paths.root, queue).atexit = False
        if queue.policy_ready:
            return
    if seed:
        try:
            with os.scandir(paths.terminal) as entries:
                # 每份规范散件可对应一个 .lock，给目录项留出配对槽位。
                for entry in islice(entries, 2 * _TERMINAL_LOOSE_QUEUE_ENTRIES):
                    if is_gateway_terminal_segment_key("requests/terminal", entry.name) and entry.is_file(follow_symlinks=False):
                        # 到期以 canonical 的完成时间为准，逐件核验以保持启动扫描有界。
                        if not queue.remember(0.0, entry.name):
                            break
        except FileNotFoundError:
            pass
    # 启动时索引暂忙不影响后续完成请求读取本次配置；下一启动片仍可重试原索引。
    if gateway_terminal_packing_policy(paths, deadline=deadline) is None:
        with _segment_index(paths, write=True, deadline=deadline) as db, db:
            db.execute("INSERT OR IGNORE INTO gw_seg_policy VALUES(1,?,?)", ("day", _DEFAULT_BYTES))
    with _terminal_loose_roots_lock:
        queue.policy_ready = True


def _decode(frame, *, deadline=None):
    record = json.loads(frame)
    check_io_deadline(deadline)
    if (not isinstance(record, dict) or record.get("schema_version") != "gateway_terminal_segment.v1"
            or not frame.startswith((_COMMIT_PREFIX + b"0,", _COMMIT_PREFIX + b"1,"))):
        raise ValueError("invalid_gateway_segment_schema")
    relative = record["original_relpath"]
    directory, name = relative.rsplit("/", 1)
    _key(directory, name)
    raw = base64.b64decode(record["body"], validate=True)
    check_io_deadline(deadline)
    packed = record["packed_at"]
    if (not frame.endswith(b"\n") or len(raw) > _MAX_BODY or type(packed) not in (int, float)
            or not math.isfinite(packed) or type(record["is_legacy"]) is not bool
            or cold_segment_engine.sha256_hex(raw) != record["sha256"]):
        raise ValueError("invalid_gateway_segment_record")
    check_io_deadline(deadline)
    return record, raw


def _read_row(paths, row, relative, *, stamp_only=False, deadline=None, expected_raw=None):
    segment, offset, length, digest, original, packed, legacy = row
    if (not isinstance(segment, str) or not _SEGMENT.fullmatch(segment) or original != relative
            or type(offset) is not int or offset < 0 or type(length) is not int or not 0 < length <= _MAX_FRAME):
        raise DataCorruptionError("gateway_terminal_segment_locator_invalid")
    try:
        fd = open_readonly_file_beneath(paths.root, (*_SEGMENTS, segment))
    except FileNotFoundError as exc:
        raise DataCorruptionError("gateway_terminal_segment_file_missing") from exc
    with os.fdopen(fd, "rb") as source:
        if os.fstat(fd).st_nlink != 1:
            raise DataCorruptionError("gateway_terminal_segment_multiple_links")
        source.seek(offset)
        if deadline is None:
            frame = source.read(length)
        else:
            frame = bytearray()
            while len(frame) < length:
                check_io_deadline(deadline)
                block = source.read1(min(DEFAULT_BUFFER_SIZE, length - len(frame)))
                if not block:
                    break
                frame.extend(block)
    check_io_deadline(deadline)
    try:
        record, raw = _decode(frame, deadline=deadline)
        if (len(frame) != length or record["sha256"] != digest or record["original_relpath"] != relative
                or record["packed_at"] != packed or record["is_legacy"] != legacy):
            raise ValueError("gateway_terminal_segment_locator_mismatch")
        if expected_raw is not None and raw != expected_raw:
            raise DataCorruptionError("gateway_terminal_segment_publication_missing")
        if stamp_only:
            if type(record.get("source_mtime_ns")) is not int or record["source_mtime_ns"] <= 0:
                raise ValueError("gateway_terminal_segment_source_stamp_invalid")
            return {"size": len(raw), "mtime_ns": record["source_mtime_ns"]}
        return raw
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise DataCorruptionError("gateway_terminal_segment_readback_invalid") from exc


def lookup_gateway_terminal_segment(paths, directory, name, *, deadline=None, stamp_only=False,
                                    wait_for_index: bool = False):
    from ..user_space import kept_files

    if kept_files.is_enabled(paths.root, scope="gateway") and not kept_files.has_archive(paths.root):
        return None
    relative = "/".join(_key(directory, name))
    with _segment_index(paths, deadline=deadline, wait_for_index=wait_for_index) as db:
        row = _segment_lookup(paths, db, _ROW, (directory, name))
    check_io_deadline(deadline)
    return _read_row(paths, row, relative, stamp_only=stamp_only, deadline=deadline) if row is not None else None


def _append(paths, bucket, tail, frame, max_bytes):
    parent = open_directory_beneath(paths.root, _SEGMENTS, create=True, require_dir_fd=True)
    try:
        segment, offset = tail or ("", 0)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if segment:
            if not _SEGMENT.fullmatch(segment) or type(offset) is not int or offset <= 0:
                raise DataCorruptionError("gateway_terminal_segment_tail_invalid")
            fd = os.open(segment, flags, dir_fd=parent)
            with os.fdopen(fd, "r+b") as target:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < offset:
                    raise DataCorruptionError("gateway_terminal_segment_committed_prefix_missing")
                if info.st_size == offset and (not max_bytes or offset + len(frame) <= max_bytes):
                    target.seek(offset)
                    cold_segment_engine.write_frame_chunks(target, (frame,))
                    return segment, offset
        # 中断可能留下未登记的尾部。给下一条记录另开段，永不截断原有段。
        segment = cold_segment_engine.segment_name(bucket, ".jsonl")
        fd = os.open(segment, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as target:
            cold_segment_engine.write_frame_chunks(target, (frame,))
        os.fsync(parent)
        return segment, 0
    finally:
        os.close(parent)


def _frame(directory, name, raw, mtime_ns, legacy, now, max_bytes):
    relative = "/".join(_key(directory, name))
    if len(raw) > _MAX_BODY or max_bytes < 0:
        raise ValueError("gateway_terminal_segment_size_exceeded")
    digest = cold_segment_engine.sha256_hex(raw)
    record = dict(published=0, schema_version="gateway_terminal_segment.v1", original_relpath=relative,
                  sha256=digest, packed_at=now, is_legacy=legacy, source_mtime_ns=mtime_ns)
    frame = cold_segment_engine.encode_json_frame(record, raw=raw, body_key="body")
    if max_bytes and len(frame) > max_bytes:
        raise ValueError("gateway_terminal_record_exceeds_segment_limit")
    return directory, relative, digest, raw, frame


def _confirm_frame(paths, row):
    # 只改固定的一字节提交位。它让丢失 SQLite 后的离线展开也能识别事务回滚遗留的完整尾帧。
    segment, offset = row[:2]
    parent = open_directory_beneath(paths.root, _SEGMENTS, require_dir_fd=True)
    try:
        fd = os.open(segment, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DataCorruptionError("gateway_terminal_segment_identity_invalid")
            header = os.pread(fd, len(_COMMIT_PREFIX) + 2, offset)
            if header == _COMMIT_PREFIX + b"0,":
                if os.pwrite(fd, b"1", offset + len(_COMMIT_PREFIX)) != 1:
                    raise OSError("gateway_terminal_segment_commit_write_incomplete")
            elif header != _COMMIT_PREFIX + b"1,":
                raise DataCorruptionError("gateway_terminal_segment_commit_bit_invalid")
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _publish(paths, members, *, legacy, now, period, max_bytes, deadline=None, database=None, cohort=None):
    """同组定位、宽限期与后续清理任务在同一短事务中可见。"""
    bucket = cold_segment_bucket(period, now)
    frames = [(_frame(directory, name, raw, stamp, legacy, now, max_bytes), name)
              for directory, name, raw, stamp in members]
    rows, added = [], []
    connection = nullcontext(database) if database is not None else _segment_index(paths, write=True, deadline=deadline)
    with connection as db:
        # 同 owner、同桶的一次追加最多一对。fsync 完成后才打开 SQLite 写事务。
        with locked_json_path(paths.root / "archive" / bucket, blocking=False):
            check_io_deadline(deadline)
            tail = db.execute("SELECT segment,size FROM gw_seg_tails WHERE bucket=?", (bucket,)).fetchone()
            for (directory, relative, digest, raw, frame), name in frames:
                row = db.execute(_ROW, (directory, name)).fetchone()
                if row is None:
                    segment, offset = _append(paths, bucket, tail, frame, max_bytes)
                    tail = (segment, offset + len(frame))
                    row = segment, offset, len(frame), digest, relative, now, int(legacy)
                    added.append((directory, name, *row))
                if _read_row(paths, row, relative) != raw:
                    raise DataCorruptionError("gateway_terminal_segment_source_changed",
                                              record_family="gateway_terminal", invariant="segment_source_changed")
                rows.append(row)
            if added or cohort is not None:
                with db:
                    if added:
                        db.executemany("INSERT INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,?)", added)
                        db.execute("INSERT OR REPLACE INTO gw_seg_tails VALUES(?,?,?)", (bucket, *tail))
                    if cohort is not None:
                        db.execute("INSERT INTO gw_seg_cohort VALUES(?,?,0) ON CONFLICT(name) DO UPDATE "
                                   "SET stream_only=0 WHERE stream_only<>0", cohort)
            for row in rows:
                _confirm_frame(paths, row)
    return rows, len(added)


def _verify_publication(paths, members, rows):
    # 原件回收前重开正式定位器。提交在已被替换或移走的 SQLite inode 上不能作为删原件证明。
    with _segment_index(paths) as db:
        for (directory, name, raw, mtime_ns), row in zip(members, rows, strict=True):
            current = _segment_lookup(paths, db, _ROW, (directory, name))
            if current != row:
                raise DataCorruptionError("gateway_terminal_segment_publication_missing")
            # 冷件须能接替 marker 的精确指纹。正文与时间戳取自同一次读取，不能以热件可读代替。
            stamped = name.endswith(".json") and directory in (
                "requests/terminal", "responses", "requests/done", "requests/failed",
            )
            observed = _read_row(paths, current, f"{directory}/{name}", stamp_only=stamped, expected_raw=raw)
            if stamped and mtime_ns is not None and observed != {"size": len(raw), "mtime_ns": mtime_ns}:
                raise DataCorruptionError("gateway_terminal_segment_stamp_mismatch",
                                          record_family="gateway_terminal", invariant="segment_stamp_mismatch")


def _snapshot(paths, parts, *, max_bytes=_MAX_BODY):
    return read_bytes_snapshot_beneath(paths.root, parts, max_bytes=max_bytes, require_dir_fd=True)


def _remove_verified(paths, parts, before):
    parent = open_directory_beneath(paths.root, parts[:-1], expected_identities=before.parents,
                                    require_dir_fd=True)
    try:
        expected = (*cold_segment_engine.file_stamp(before.stat)[:5], 1)
        cold_segment_engine.unlink_verified_leaf(
            parent, parts[-1], expected, changed=DataCorruptionError("gateway_terminal_hot_generation_changed"),
        )
    finally:
        os.close(parent)


def _in_flight(paths, name):
    return any(gateway_record_exists(folder / name) for folder in (paths.inbox, paths.processing))


def _legacy_unlink_permission(rows, unlink_guard, unlink_scope):
    """一组在同一许可内删除，以组内最新的旧件发表时刻计算冷静期。"""
    packed_at = max((row[-2] for row in rows if row[-1]), default=None)
    if unlink_guard is None:
        return True
    return unlink_scope.enter_context(cold_segment_engine.unlink_permission(unlink_guard, packed_at))


def _matching_consumed_input_payload(payload, published):
    """只接受同一结算的原始序列化。重试时间与回退代次来自不同写者，以已提交原帧为准。"""
    if not published or payload.get("state") != "consumed":
        return None
    try:
        original = json.loads(published)
    except ValueError:
        return None
    stamp = original.get("updated_at") if isinstance(original, dict) else None
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
        return None
    # 与 write_consumed_gateway_input_locked 的重试口径一致；其余字段仍须逐字节相同。
    expected = {**payload, "updated_at": stamp}
    digest = expected.get("prepared_payload_digest")
    if expected.pop("terminal_segment_generation", digest) != digest:
        return None
    if "terminal_segment_generation" in original:
        expected["terminal_segment_generation"] = digest
    return expected if serialize_private_json_no_newline(expected).encode("utf-8") == published else None


def _confirmed_consumed_input(payload, raw):
    matched = _matching_consumed_input_payload(payload, raw)
    if matched is None:
        raise DataCorruptionError("gateway_terminal_input_replay_conflict")
    return matched


def consumed_input_fallback_locked(paths, receipt):
    """调用方持原输入 T。未打包、写口让步和提交后中断都不能把首次时间改成重试时间。"""
    from ..user_space import kept_files
    from .io import gateway_cleanup_deadline
    from .owner_retention import lookup_sealed_receipt

    payload = receipt.to_dict()
    name = receipt.request_id + ".json"
    deadline = gateway_cleanup_deadline()
    raw = lookup_gateway_terminal_segment(paths, "input_receipts", name, deadline=deadline)
    if raw is None:
        raw = lookup_sealed_receipt(paths, f"input_receipts/{name}", deadline=deadline)
    if raw is None:
        monthly = _lookup_monthly_file(paths, "input_receipts", name, deadline=deadline)
        if monthly is not None:
            raw = read_bytes_beneath(
                paths.root, monthly.relative_to(paths.root).parts,
                max_bytes=_RuntimeScans.max_file_bytes, require_dir_fd=True,
            )
    published = _confirmed_consumed_input(payload, raw) if raw is not None else None
    directory = paths.root / "input_receipts"
    hot_path = directory / name
    if kept_files.active_ref(hot_path) is not None:
        found = kept_files.read_with_stat(hot_path)
        if found is None:
            return published is not None, published
        hot_content = found[0]
    else:
        if not _present(directory):
            if published is not None:
                return True, published
            # 未启用打包时，第一次消费可能还没有创建回执目录。沿用受信根下的私有目录入口。
            ensure_private_dir(directory, canonical_root=paths.root)
        hot = _snapshot(paths, _key("input_receipts", name))
        if hot is None:
            return published is not None, published
        hot_content = hot.content
    old = json.loads(hot_content)
    if not isinstance(old, dict) or old.get("request_id") != receipt.request_id or (
            old.get("prepared_payload_digest") != receipt.prepared_payload_digest):
        raise DataCorruptionError("gateway_terminal_input_identity_changed")
    if old.get("state") == "consumed":
        _confirmed_consumed_input(payload, hot_content)
        if published is None or raw == hot_content:
            return True, None
    return False, published


def _pack_input_locked(paths, name, *, now, period, max_bytes, grace, allow_unlink, unlink_guard, unlink_scope,
                       deadline=None, database=None):
    parts = _key("input_receipts", name)
    path = paths.root.joinpath(*parts)
    first = _snapshot(paths, parts)
    if first is None:
        return 0, 0
    value = json.loads(first.content)
    if not isinstance(value, dict) or _terminal_timestamp(paths, "input_receipts", path, value) is None:
        return 0, 0
    target = value.get("target_turn_id")
    if target is not None and not isinstance(target, str):
        raise ValueError("gateway_terminal_input_target_invalid")
    with ExitStack() as held:
        if target and target != path.stem:
            _key("input_receipts", target + ".json")
            if not held.enter_context(try_gateway_turn_transition(paths, target)):
                return 0, 0
        held.enter_context(locked_json_path(path, blocking=False))
        before = _snapshot(paths, parts)
        if (before is None or before.content != first.content or _in_flight(paths, name)
                or (target and _in_flight(paths, target + ".json"))):
            return 0, 0
        legacy = value.get("terminal_segment_generation") != value["prepared_payload_digest"]
        raw = before.content
        # 旧进程可能在索引事务提交后、确认位或清退前退出，回退热件比原帧多一个注记。
        # 复用同一提交的正文；后续仍须重读索引、核验帧、清退前比对热件自身版本。
        if database is not None:
            row = database.execute(_ROW, ("input_receipts", name)).fetchone()
            if row is not None and not row[-1] and row[3] != cold_segment_engine.sha256_hex(raw):
                published = _read_row(paths, row, f"input_receipts/{name}", deadline=deadline)
                if _matching_consumed_input_payload(value, published) is not None:
                    raw = published
        members = [("input_receipts", name, raw, before.stat.st_mtime_ns)]
        rows, created = _publish(paths, members,
                                 legacy=legacy, now=now, period=period, max_bytes=max_bytes, deadline=deadline,
                                 database=database)
        row = rows[0]
        if not allow_unlink or row[-1] and now - row[-2] < grace:
            return int(created), 0
        _verify_publication(paths, members, rows)
        if not _legacy_unlink_permission(rows, unlink_guard, unlink_scope):
            return int(created), 0
        _remove_verified(paths, parts, before)
    release_moved_lock_sidecar(path)
    if raw != before.content:
        logger.warning("GATEWAY_TERMINAL_INPUT_RETIRED reason=published_fallback_replay")
    return int(created), 1


def _pack_pair_locked(paths, name, *, now, period, max_bytes, grace, allow_unlink=True, unlink_guard=None,
                      unlink_scope=None, deadline=None, database=None, loose_grace=0.0, defer_loose=None):
    from .durable_commit import TERMINAL_COMMIT_TOKEN
    from .owner_retention import _aged_archived_terminal
    from .recovery import _same_terminal_response, _terminal_projection_current_marker
    from .response_renderer import validate_gateway_terminal_envelope_report

    canonical = paths.terminal / name
    response = paths.responses / name
    if _in_flight(paths, name) or not (_present(canonical) or _present(response)):
        return 0, 0
    for directory, path in (("requests/terminal", canonical), ("responses", response)):
        if not _present(path) and lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline) is None:
            return 0, 0
    with locked_json_path(canonical, blocking=False), locked_json_path(response, blocking=False):
        items = []
        for directory in ("requests/terminal", "responses"):
            parts = _key(directory, name)
            snapshot = _snapshot(paths, parts)
            raw = (lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline)
                   if snapshot is None else snapshot.content)
            if raw is None:
                return 0, 0
            items.append((directory, parts, snapshot, raw))
        terminal, projected = (json.loads(item[3]) for item in items)
        marker = _terminal_projection_current_marker(paths, canonical)
        if (not marker or marker.get("capability_closeout_pending", False) is not False
                or not _aged_archived_terminal(terminal, canonical.stem, float("inf"))
                or not validate_gateway_terminal_envelope_report(terminal, request_id=canonical.stem).payload
                or not isinstance(projected, dict) or projected.get("id") != canonical.stem
                or marker.get(TERMINAL_COMMIT_TOKEN) != terminal.get(TERMINAL_COMMIT_TOKEN)
                or not _same_terminal_response(paths, canonical.stem, projected, terminal["terminal_response"])):
            return 0, 0
        token = terminal.get(TERMINAL_COMMIT_TOKEN)
        legacy = not (token and terminal.get("terminal_segment_generation") == token)
        hot = [item for item in items if item[2] is not None]
        members = [(directory, name, raw, snap.stat.st_mtime_ns) for directory, _, snap, raw in hot]
        rows, created = _publish(paths, members, legacy=legacy, now=now, period=period, max_bytes=max_bytes,
                                 deadline=deadline, database=database, cohort=(name, terminal["completed_at"]))
        if not legacy and loose_grace > 0:
            due = float(terminal["completed_at"]) + loose_grace
            if due > now and (defer_loose is None or defer_loose(due)):
                return created, 0
        if not allow_unlink or any(row[-1] and (grace is None or now - row[-2] < grace) for row in rows):
            return created, 0
        _verify_publication(paths, members, rows)
        if _in_flight(paths, name) or _terminal_projection_current_marker(paths, canonical) != marker:
            return created, 0
        if not _legacy_unlink_permission(rows, unlink_guard, unlink_scope):
            return created, 0
        # 先移投影。中断时 canonical 仍可被既有恢复链补出 response。
        for _, parts, snapshot, _ in reversed(hot):
            _remove_verified(paths, parts, snapshot)
    for path in (canonical, response):
        release_moved_lock_sidecar(path)
    retire_gateway_turn_transition(paths, canonical.stem)
    return created, len(hot)


def write_consumed_gateway_input_locked(paths, receipt, *, period, max_bytes):
    """持原输入 T 的结算写者直接发表 consumed；旧热状态仅在段与索引可读后移走。"""
    from .input_delivery_service import GatewayInputReceipt, _validate_prepared_request
    from .io import (
        _mark_gateway_request_started,
        _return_inbox_after_receipt,
        gateway_cleanup_deadline,
    )
    from .recovery_pending_index import record_canonical_change
    payload = receipt.to_dict()
    name = receipt.request_id + ".json"
    parts = _key("input_receipts", name)
    path = paths.root.joinpath(*parts)
    deadline = gateway_cleanup_deadline()
    if _terminal_timestamp(paths, "input_receipts", path, payload) is None:
        return False
    with ExitStack() as held:
        target = receipt.target_turn_id
        if target and target != receipt.request_id:
            _key("input_receipts", target + ".json")
            if not held.enter_context(try_gateway_turn_transition(paths, target)):
                return False
        held.enter_context(locked_json_path(path, blocking=False))
        if _in_flight(paths, name) or (target and _in_flight(paths, target + ".json")):
            return False
        hot = _snapshot(paths, parts)
        if hot is not None:
            old = GatewayInputReceipt.from_dict(json.loads(hot.content))
            _validate_prepared_request(old)
            if old.request_id != receipt.request_id or old.prepared_payload_digest != receipt.prepared_payload_digest:
                raise DataCorruptionError("gateway_terminal_input_identity_changed")
            if old.state == "consumed":
                # 既存终态可能早于升级，留给原维护回收；回退写口仍要核对首次发表时间。
                return False
        previous = lookup_gateway_terminal_segment(paths, "input_receipts", name, deadline=deadline)
        if previous is None:
            raw = serialize_private_json_no_newline(payload).encode("utf-8")
            record_canonical_change(path, deadline=deadline)
            _mark_gateway_request_started()
        else:
            # 段已提交、进程在删除旧热前像前退出。用已发表正文判定同一次结算。
            _confirmed_consumed_input(payload, previous)
            raw = previous
        members = [("input_receipts", name, raw, time.time_ns())]
        rows, _ = _publish(paths, members, legacy=False, now=time.time(),
                           period=period, max_bytes=max_bytes, deadline=deadline)
        _verify_publication(paths, members, rows)
        if hot is not None:
            _remove_verified(paths, parts, hot)
    release_moved_lock_sidecar(path)
    _return_inbox_after_receipt(path, payload, inbox_paths=paths)
    return True


def _retry_loose_terminal(paths, entry, *, now, period, max_bytes, grace):
    due, name = entry
    deferred = []

    def remember(retry_at):
        deferred.append(retry_at)
        return True

    try:
        with try_gateway_turn_transition(paths, name[:-5]) as acquired:
            if not acquired or _in_flight(paths, name):
                return due
            _, unlinked = _pack_pair_locked(
                paths, name, now=now, period=period, max_bytes=max_bytes, grace=None,
                loose_grace=grace, defer_loose=remember,
            )
            if deferred:
                return deferred[0]
            if not unlinked and _present(paths.terminal / name):
                if due > 0:
                    return due
                from .durable_commit import TERMINAL_COMMIT_TOKEN
                from .response_renderer import read_gateway_terminal_envelope_report

                # 821 启动在响应/完成回执之前：仅原规范件带本代令牌时保留候选位置，旧件仍归原整理循环。
                source = read_gateway_terminal_envelope_report(paths.terminal / name)
                if source.source_error is not None:
                    raise source.source_error
                token = source.payload.get(TERMINAL_COMMIT_TOKEN)
                if token and source.payload.get("terminal_segment_generation") == token:
                    return due
    except (BlockingIOError, TimeoutError):
        return due
    except (OSError, sqlite3.Error):
        return due
    except (ValueError, DataCorruptionError) as exc:
        from ..observability.health_metrics import TERMINAL_CLOSEOUT

        # 原因码都是一个下划线连成的词；带路径、空格或正文的异常文字不能进健康计数，只记类型。
        code = str(exc).partition(":")[0]
        reason = code if code.isascii() and code.isidentifier() else type(exc).__name__
        TERMINAL_CLOSEOUT.add(f"loose_kept:{reason}")
        logger.warning("gateway_terminal_loose_reclaim_rejected error_type=%s reason=%s request_hash=%s "
                       "action=kept_for_maintenance", type(exc).__name__, reason,
                       hashlib.sha256(name[:-5].encode()).hexdigest()[:16])
    return None


def _settle_loose_candidate(paths, queue, entry, *, now, period, max_bytes, grace):
    retry = _retry_loose_terminal(paths, entry, now=now, period=period, max_bytes=max_bytes, grace=grace)
    with queue.lock:
        if retry is None:
            queue.names.remove(entry[1])
        else:
            queue.entries.append((retry, entry[1]))


def _reclaim_due_loose_terminals(paths, queue, *, now, period, max_bytes, limit):
    with queue.lock:
        due = []
        for _ in range(limit):
            if not queue.entries or queue.entries[0][0] > now:
                break
            due.append(queue.entries.popleft())
    for entry in due:
        _settle_loose_candidate(paths, queue, entry, now=now, period=period, max_bytes=max_bytes,
                                grace=queue.grace_seconds)


def _make_loose_queue_room(paths, queue, name, *, now, period, max_bytes) -> int:
    with queue.lock:
        if name in queue.names or len(queue.names) < queue.entries.maxlen or not queue.entries:
            return 0
    if not _present(paths.terminal / name):
        return 0
    with queue.lock:
        if name in queue.names or len(queue.names) < queue.entries.maxlen or not queue.entries:
            return 0
        oldest = queue.entries.popleft()
    _settle_loose_candidate(paths, queue, oldest, now=now, period=period, max_bytes=max_bytes, grace=0.0)
    return 1


def pack_completed_gateway_terminal(paths: GatewayPaths, request_id: str, *, period: str = "day",
                                    max_bytes: int = _DEFAULT_BYTES, now: float | None = None) -> tuple[int, int]:
    """供新请求投影结清后的生产者调用。老记录由维护按当前宽限期回收。"""
    name = request_id + ".json"
    _key("requests/terminal", name)
    timestamp = time.time() if now is None else now
    with _terminal_loose_roots_lock:
        queue = _terminal_loose_roots.get(paths.root)
    limit = _TERMINAL_LOOSE_DUE_BATCH_COUNT
    if queue is not None:
        limit -= _make_loose_queue_room(paths, queue, name, now=timestamp, period=period, max_bytes=max_bytes)

    def defer_loose(due):
        # 队头暂忙时，新件仍持原请求转移锁及完整的发表核验，可就地落回立即清理。
        return queue.remember(due, name)

    with try_gateway_turn_transition(paths, request_id) as acquired:
        outcome = (0, 0)
        if acquired:
            outcome = _pack_pair_locked(paths, name, now=timestamp, period=period, max_bytes=max_bytes, grace=None,
                                        loose_grace=queue.grace_seconds if queue is not None else 0.0,
                                        defer_loose=defer_loose if queue is not None else None)
    if queue is not None:
        _reclaim_due_loose_terminals(paths, queue, now=timestamp, period=period, max_bytes=max_bytes, limit=limit)
    return outcome


def _seed_terminal_cohort(paths, db, name):
    from .owner_retention import _aged_archived_terminal

    directory = "requests/terminal"
    row = db.execute(_ROW, (directory, name)).fetchone()
    terminal = json.loads(_read_row(paths, row, f"{directory}/{name}"))
    if _aged_archived_terminal(terminal, name[:-5], float("inf")):
        with db:
            db.execute("INSERT OR IGNORE INTO gw_seg_cohort VALUES(?,?,0)", (name, terminal["completed_at"]))


def _unique_native_stream(paths, db, request_id, loose, *, snapshot=None):
    """唯一允许的重叠是上次中断留下的同路径、同来源时间、逐字节相同的原生段。"""
    from .owner_retention import _RECEIPT_MAX_FILE_BYTES, _sealed_receipt_row
    from .progress_reader import request_progress_candidates

    candidates = request_progress_candidates(paths, request_id)
    if loose not in candidates[1:] or any(_present(path) for path in candidates if path != loose):
        return False
    for path in candidates[1:]:
        relative = path.relative_to(paths.root).as_posix()
        directory, _, leaf = relative.rpartition("/")
        # 正常 lookup 在同一键上优先原生段；这里不能让它掩盖另一份旧回执。
        if _sealed_receipt_row(paths, relative) is not None:
            return False
        row = _segment_lookup(paths, db, _ROW, (directory, leaf))
        if row is None:
            continue
        if path != loose:
            return False
        try:
            if snapshot is None:
                snapshot = _snapshot(paths, _key(directory, leaf), max_bytes=_RECEIPT_MAX_FILE_BYTES)
            if snapshot is None or row[3] != hashlib.sha256(snapshot.content).hexdigest():
                return False
            stamped = _read_row(paths, row, relative, stamp_only=True, expected_raw=snapshot.content)
        except (ManagedFileReadLimitExceeded, DataCorruptionError):  # keep: cohort_streams_ambiguous is counted by both callers; a row that cannot be read back keeps the loose stream
            return False
        if stamped["mtime_ns"] != snapshot.stat.st_mtime_ns:
            return False
    return True


def _new_native_stream(paths, db, terminal, streams, new_stream_since, result):
    """首个 K0 导入只确定候选；当前读者的所有来源都不能有另一份。"""
    if new_stream_since is None:
        return False
    accepted = terminal.get("created_at") or terminal.get("submitted_at")
    if (type(accepted) not in (int, float) or not 0 < accepted < math.inf
            or accepted > terminal["completed_at"]):
        return False
    activated = new_stream_since()
    if type(activated) not in (int, float) or not 0 < activated <= accepted:
        return False
    if (len(streams) != 1
            or not _unique_native_stream(paths, db, terminal["id"], paths.root.joinpath(*streams[0]))):
        result["cohort_streams_ambiguous"] += 1
        return False
    return True


def _retire_terminal_cohort_locked(paths, db, name, *, stream_only, before, now, period, max_bytes, grace,
                                   allow_unlink, unlink_guard, unlink_scope, result, replay, new_stream_since=None):
    from .durable_commit import TERMINAL_COMMIT_TOKEN
    from .io import gateway_terminal_references_drained
    from .owner_retention import (
        _RECEIPT_MAX_FILE_BYTES,
        _RECEIPT_MAX_SEGMENT_BYTES,
        _aged_archived_terminal,
        _lookup_legacy_sealed_receipt,
    )
    from .permission_bridge import progress_tail_has_dependent_receipt
    from .progress_reader import ProgressArchiveUnavailable, progress_matches_without_loose
    from .recovery import (
        _same_gateway_terminal_outcome,
        _terminal_projection_current_marker,
        gateway_terminal_projection_folder,
    )
    from .request_client import supports_sealed_chunk_replay

    request_id = name[:-5]
    canonical = paths.terminal / name
    response = paths.responses / name
    # 合包冷静期内，原终态对仍在原位。保留其它成员，直到两份精确原件均已回收。
    if _in_flight(paths, name) or _present(canonical) or _present(response):
        return
    primary, primary_rows = [], []
    for directory in ("requests/terminal", "responses"):
        row = db.execute(_ROW, (directory, name)).fetchone()
        if row is None or row[-1] and now - row[-2] < grace:
            return
        primary_rows.append(row)
        primary.append((directory, name, _read_row(paths, row, f"{directory}/{name}"), None))
    terminal = json.loads(primary[0][2])
    if not _aged_archived_terminal(terminal, request_id, before):
        return
    marker = _terminal_projection_current_marker(paths, canonical)
    if (marker is None or marker.get("capability_closeout_pending", False) is not False
            or marker.get(TERMINAL_COMMIT_TOKEN) != terminal.get(TERMINAL_COMMIT_TOKEN)):
        return
    expected = gateway_terminal_projection_folder(paths, terminal["terminal_response"])
    if marker.get("projection_folder") != expected.name:
        return

    stream = f"{request_id}.chunks.jsonl"
    streams = [(directory, stream) for directory in _COHORT_STREAMS if _present(paths.root / directory / stream)]
    sealed = supports_sealed_chunk_replay(terminal)
    # 非 sealed_v1 的新流经同一发表、验读、删除路径；当前版和 1208 从冷段读回，1117 看不到（主人已接受）。
    native = bool(streams) and not sealed and _new_native_stream(paths, db, terminal, streams,
                                                                   new_stream_since, result)
    replayable = bool(streams) and (sealed or native)
    if replayable and any(progress_tail_has_dependent_receipt(paths, request_id, paths.root / directory / stream)
                          for directory, _ in streams):
        result["cohort_streams_retained_for_receipt"] += len(streams)
        replayable = False
    # 引用复核以原生命周期证明为前置条件，旧写者尚未退出时保持松散流。
    drained = replayable and gateway_terminal_references_drained(paths, request_id, terminal)
    targets = [] if stream_only else [(directory, name) for directory in _COHORT_PROJECTIONS]
    if drained:
        targets.extend(streams)
    projection_limit = min(max_bytes or _MAX_BODY, _MAX_BODY)
    removed = []
    stream_pending = replayable and not drained
    try:
        with ExitStack() as held:
            snapshots, members = [], []
            for directory, leaf in targets:
                parts = _key(directory, leaf)
                path = paths.root.joinpath(*parts)
                if not _present(path):
                    continue
                is_projection = leaf == name
                if is_projection:
                    held.enter_context(locked_json_path(path, blocking=False))
                source_limit = projection_limit if is_projection else _RECEIPT_MAX_FILE_BYTES
                try:
                    snapshot = _snapshot(paths, parts, max_bytes=source_limit)
                except ManagedFileReadLimitExceeded:
                    if is_projection:
                        raise
                    # 1203 的同路径回放一次只读一份完整正文，硬限 1 MiB。超限流保留原路径，
                    # 不进入旧定位器，也不阻止其余关联件回收或让已排空请求无限重试。
                    result["cohort_streams_retained_for_legacy_limit"] += 1
                    continue
                if snapshot is None:
                    continue
                if (is_projection and directory != _COHORT_PROJECTIONS[-1]
                        and not _same_gateway_terminal_outcome(terminal, json.loads(snapshot.content), paths=paths)):
                    raise DataCorruptionError("gateway_terminal_cohort_projection_conflict")
                snapshots.append((parts, snapshot))
                members.append((directory, leaf, snapshot.content, snapshot.stat.st_mtime_ns))
            rows = []
            if members:
                rows, created = _publish(paths, members, legacy=any(row[-1] for row in primary_rows), now=now,
                                         period=period, max_bytes=max_bytes, database=db)
                result["cohort_packed"] += created
                if any(row[-1] and now - row[-2] < grace for row in rows):
                    return
                _verify_publication(paths, [*primary, *members], [*primary_rows, *rows])
                if (_in_flight(paths, name) or _present(canonical) or _present(response)
                        or _terminal_projection_current_marker(paths, canonical) != marker):
                    return
            if not allow_unlink:
                return
            # 1203 的 sealed_v1 客户端只读旧 locator。已在新段的流须由原写口补封并回读后才能移走。
            uncovered_streams = {}
            for parts, snapshot in snapshots:
                # 只有 sealed_v1 客户端按旧定位器回放；新流不另写逐请求回执。
                if parts[-1] != stream or not sealed:
                    continue
                relative = "/".join(parts)
                legacy_copy = _lookup_legacy_sealed_receipt(paths, relative, deadline=None)
                if legacy_copy == snapshot.content:
                    continue
                if legacy_copy is not None:
                    raise DataCorruptionError("gateway_legacy_chunk_replay_conflict")
                uncovered_streams[parts] = 2 * len(snapshot.content) + 512  # 含 base64 与回执头的保守上界。
            # 即使旧文件已经不存在，冻结时也保留 cohort 与回合锁的清退责任。
            if not _legacy_unlink_permission([*primary_rows, *rows], unlink_guard, unlink_scope):
                return
            for parts, cost in uncovered_streams.items():
                relative = "/".join(parts)
                if (replay["bytes"] + cost <= _RECEIPT_MAX_SEGMENT_BYTES
                        and relative not in replay["pending"].get(request_id, ())):
                    replay["pending"].setdefault(request_id, {})[relative] = cost
                    replay["bytes"] += cost
            remove_streams = not drained or gateway_terminal_references_drained(paths, request_id, terminal)
            for parts, snapshot in snapshots:
                if parts[-1] == stream and (not remove_streams or parts in uncovered_streams):
                    stream_pending = True
                    continue
                if parts[-1] == stream:
                    loose = paths.root.joinpath(*parts)
                    if progress_tail_has_dependent_receipt(paths, request_id, loose):
                        result["cohort_streams_retained_for_receipt"] += 1
                        continue
                    if native:
                        with _segment_index(paths) as fresh:
                            unique = _unique_native_stream(paths, fresh, request_id, loose, snapshot=snapshot)
                        if not unique:
                            result["cohort_streams_ambiguous"] += 1
                            continue
                    try:
                        matches = progress_matches_without_loose(paths, request_id, loose, snapshot.content)
                    except ProgressArchiveUnavailable as exc:
                        if exc.__cause__ and _cohort_replay_transient(exc.__cause__):
                            raise BlockingIOError("progress_retirement_read_busy") from exc
                        matches = False
                    if not matches:
                        result["cohort_streams_ambiguous"] += 1
                        continue
                _remove_verified(paths, parts, snapshot)
                removed.append(parts)
                result["cohort_unlinked"] += 1
    finally:
        for parts in removed:
            release_moved_lock_sidecar(paths.root.joinpath(*parts))
    retire_gateway_turn_transition(paths, request_id)
    with db:
        if stream_pending:
            db.execute("UPDATE gw_seg_cohort SET stream_only=1 WHERE name=? AND stream_only=0", (name,))
        else:
            db.execute("DELETE FROM gw_seg_cohort WHERE name=?", (name,))


def _cohort_replay_transient(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(exc, TimeoutError) or _transient_read_failure(exc) or (
        type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    )


def _isolate_cohort_replay(pending, isolated, result, request_id, stage, exc, relative=None):
    pending.pop(request_id)
    isolated.add(request_id)
    # 异常说明保留协议原因。系统异常的路径不进入维护结果。
    detail = exc.strerror if isinstance(exc, OSError) else str(exc)
    result["errors"].append({
        "path": relative or "archive/receipts-index.sqlite3",
        "request_id": request_id,
        "stage": stage,
        "error_code": "GATEWAY_COHORT_REPLAY_ISOLATED",
        "reason": str(redact_sensitive_value(detail or type(exc).__name__))[:240],
        "error_type": type(exc).__name__,
        "effect_outcome": "hot_stream_retained",
        "next_action": "修复对应段帧或旧回执定位记录，后续维护会重新验证并尝试发布。",
    })


def _publish_cohort_replay(paths, db, pending, ready, isolated, result, *, now, max_entries, deadline):
    from .owner_retention import (
        _RECEIPT_MAX_FILE_BYTES,
        _RECEIPT_MAX_SEGMENT_BYTES,
        _publish_packed_chunk_replay_slice,
    )

    errors = (ValueError, OSError, sqlite3.Error, DataCorruptionError)
    bundles = []
    for request_id, relatives in list(pending.items()):
        if time.monotonic() >= deadline:
            break
        relative = None
        try:
            if not isinstance(relatives, dict) or not 0 < len(relatives) <= len(_COHORT_STREAMS):
                raise DataCorruptionError("gateway_legacy_replay_pending_members_invalid")
            members = []
            for candidate in relatives:
                check_io_deadline(deadline)
                directory, _, name = candidate.rpartition("/")
                if (directory not in _COHORT_STREAMS or name != f"{request_id}.chunks.jsonl"
                        or not is_gateway_terminal_segment_key(directory, name)):
                    raise DataCorruptionError("gateway_legacy_replay_pending_key_invalid")
                relative = candidate
                row = db.execute(_ROW, (directory, name)).fetchone()
                if row is None:
                    raise DataCorruptionError("gateway_legacy_replay_pending_record_missing")
                if type(row[2]) is not int or not 0 < row[2] <= 2 * _RECEIPT_MAX_FILE_BYTES:
                    raise DataCorruptionError("gateway_legacy_replay_pending_frame_size_invalid")
                raw = _read_row(paths, row, relative)
                if len(raw) > _RECEIPT_MAX_FILE_BYTES:
                    raise DataCorruptionError("gateway_legacy_replay_pending_body_size_invalid")
                members.append((relative, raw))
                relatives[relative] = 2 * len(raw) + 512
        except errors as exc:
            if not _cohort_replay_transient(exc):
                _isolate_cohort_replay(pending, isolated, result, request_id, "read_packed_stream", exc, relative)
            continue
        bundles.append((request_id, members))
    if not bundles:
        return

    def publish(batch):
        check_io_deadline(deadline)
        published, verified = _publish_packed_chunk_replay_slice(
            paths, batch, now=now, rebuild_budget=(max_entries, _RECEIPT_MAX_SEGMENT_BYTES, deadline),
        )
        result["cohort_replay_published"] += published
        for request_id in verified:
            ready.append(request_id)
            del pending[request_id]

    try:
        publish(bundles)
    except errors as exc:
        if _cohort_replay_transient(exc):
            return
        if len(bundles) == 1:
            _isolate_cohort_replay(pending, isolated, result, bundles[0][0], "publish_sealed_replay", exc)
            return
        # 批发布遇到一条坏旧回执时，最多按当前有界批次逐请求重试一次。
        for bundle in bundles:
            if time.monotonic() >= deadline:
                break
            try:
                publish([bundle])
            except errors as item_error:
                if not _cohort_replay_transient(item_error):
                    _isolate_cohort_replay(pending, isolated, result, bundle[0], "publish_sealed_replay", item_error)



def compact_legacy_gateway_terminal_slice(paths: GatewayPaths, *, max_entries: int = 128, max_ms: int = 75,
                                          period: str = "day", max_bytes: int = 50 * 1024 * 1024,
                                          unlink_grace_seconds: float,
                                          loose_grace_seconds: float = 0.0,
                                          now: float | None = None,
                                          allow_unlink: bool = True,
                                          unlink_guard: Callable[[float | None], AbstractContextManager[bool]] | None = None,
                                          new_stream_since: Callable[[], float | None] | None = None) -> dict:
    """每片保存目录续点。首次发表时间决定宽限期，源文件 mtime 不参与计算。

    new_stream_since 返回本户首个 K0 导入的时刻。之后受理的非 sealed_v1 请求只是候选，仍须另外通过清退复核。
    """
    timestamp = time.time() if now is None else now
    cold_segment_bucket(period, timestamp)
    if (min(max_entries, max_ms, max_bytes, unlink_grace_seconds) < 0
            or not math.isfinite(unlink_grace_seconds)
            or loose_grace_seconds < 0 or not math.isfinite(loose_grace_seconds)):
        raise ValueError("invalid_gateway_terminal_slice_budget")
    deadline = time.monotonic() + max_ms / 1000
    result = dict(scanned_entries=0, packed=0, unlinked=0, cohort_packed=0, cohort_unlinked=0, cohort_replay_published=0,
                  cohort_streams_retained_for_legacy_limit=0, cohort_streams_ambiguous=0,
                  cohort_streams_retained_for_receipt=0, skipped=0, errors=[],
                  complete=False)
    if not max_entries or not max_ms:
        return result
    # 只有成对终态才合并；孤立 response 始终留给原请求恢复链。
    directories = ("input_receipts", "requests/terminal", "responses")
    if not paths.root.is_dir():
        result["complete"] = True
        return result
    from ..user_space import kept_files

    if kept_files.is_enabled(paths.root, scope="gateway"):
        has_loose = kept_files.has_archive(paths.root) or any(
            (paths.root / d).is_dir() for d in directories
        )
        if not has_loose:
            result["complete"] = True
            return result
    try:
        with _segment_index(paths, write=True, deadline=deadline) as db, locked_json_path(
            paths.root / "archive" / "terminal-segment-scan", blocking=False,
        ):
            policy = db.execute("SELECT period,max_bytes FROM gw_seg_policy WHERE id=1").fetchone()
            if policy != (period, max_bytes):
                with db:
                    db.execute("INSERT INTO gw_seg_policy VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET "
                               "period=excluded.period,max_bytes=excluded.max_bytes", (period, max_bytes))
            existing = db.execute("SELECT state FROM gw_seg_scan WHERE id=1").fetchone()
            with _terminal_loose_roots_lock:
                queue = _terminal_loose_roots.get(paths.root)
            # 只合并持有同一个库、同一份已提交续点的常驻扫描。重启从持久位置重扫，不遗漏旧页。
            from ..user_space import kept_files as _gw_kept

            basis = (_regular_identity(_gw_kept.db_path_for_root(paths.root, "gateway"), require_owner=True), existing)
            progress = queue.scan_progress if queue is not None else None
            if progress is not None and progress[0] != basis:
                queue.scan_progress = progress = None
            state = json.loads(progress[1] if progress else existing[0]) if existing else {}
            cursor_only = (state.get("seed_after", "") is None and not state.get("replay_pending")
                           and not state.get("replay_ready"))
            idx = state.get("directory", 0)
            cursor = state.get("cursor", {})
            pending = state.get("pending", [])
            finished = state.get("finished", False)
            cohort_after = state.get("cohort_after", (0, ""))
            seed_after = state.get("seed_after", "")
            before = timestamp - _COHORT_RETENTION_SECONDS
            from .io import gateway_lock_writers_drained
            from .owner_retention import _RECEIPT_MAX_FILE_BYTES

            replay_pending = state.get("replay_pending", {})
            replay_time = state.get("replay_time", timestamp)
            replay_ready = state.get("replay_ready", [])
            replay_isolated = set()
            # 旧游标只有路径。验读前用合法单流上界记账，成功验读后以真实正文计算。
            max_replay_cost = 2 * _RECEIPT_MAX_FILE_BYTES + 512
            for request_id, relatives in list(replay_pending.items()):
                if isinstance(relatives, list) and all(isinstance(relative, str) for relative in relatives):
                    relatives = dict.fromkeys(relatives, max_replay_cost)
                    replay_pending[request_id] = relatives
                if not isinstance(relatives, dict) or any(
                    type(cost) is not int or not 0 < cost <= max_replay_cost for cost in relatives.values()
                ):
                    _isolate_cohort_replay(replay_pending, replay_isolated, result, request_id, "read_pending_cursor",
                                           DataCorruptionError("gateway_legacy_replay_pending_cost_invalid"))
            writers_drained = gateway_lock_writers_drained(paths)
            if replay_pending and writers_drained:
                _publish_cohort_replay(paths, db, replay_pending, replay_ready, replay_isolated, result,
                                       now=replay_time, max_entries=max_entries, deadline=deadline)
            if not replay_pending:
                replay_time = timestamp
            replay = {"pending": replay_pending, "bytes": sum(
                sum(costs.values()) for costs in replay_pending.values()
            )}

            stream_since = None
            if new_stream_since is not None:
                # 启用时刻只在遇到到期的非 sealed_v1 流时读，同一片只读一次；空闲片不读。
                since_cache = []

                def stream_since():
                    if not since_cache:
                        since_cache.append(new_stream_since())
                    return since_cache[0]

            def retire_cohort(name, stream_only):
                # 截止时间只控制准入。单请求的段帧、展示件和流都有数量和大小上限，
                # 已准入的请求可以完成验读和发表，避免大件每片都从头读。
                if time.monotonic() >= deadline:
                    return False
                result["scanned_entries"] += 1
                if name[:-5] in replay_isolated:
                    return True
                try:
                    _key("requests/terminal", name)
                    with ExitStack() as unlink_scope, try_gateway_turn_transition(paths, name[:-5]) as acquired:
                        if acquired:
                            _retire_terminal_cohort_locked(paths, db, name, stream_only=stream_only, before=before,
                                                           now=timestamp, period=period, max_bytes=max_bytes,
                                                           grace=unlink_grace_seconds, unlink_guard=unlink_guard,
                                                           allow_unlink=allow_unlink, unlink_scope=unlink_scope,
                                                           result=result, replay=replay,
                                                           new_stream_since=stream_since)
                except (ValueError, TypeError, OSError, sqlite3.Error, DataCorruptionError) as exc:
                    if not _cohort_replay_transient(exc):
                        result["errors"].append({"path": f"requests/terminal/{name}", "reason": str(exc),
                                                 "error_type": type(exc).__name__})
                # 暂时故障也推进本轮游标。未完成的请求仍在正式待处理表中，下轮重验。
                return True

            def next_due(stream_only, after):
                return db.execute("SELECT completed_at,name FROM gw_seg_cohort WHERE stream_only=? "
                                  "AND completed_at<? AND (completed_at,name)>(?,?) "
                                  "ORDER BY completed_at,name LIMIT 1", (stream_only, before, *after)).fetchone()

            # 首片仍走原巡检；长目录或旧索引跨片时，已发布主件的到期投影不必等到目录尾。
            # 预取续点独立于轮尾复核：本轮稍后才移走的主件仍要在轮尾取得一次清退机会。
            early_after = state.get("early_after", (0, ""))
            early_count = 0
            if (idx < len(directories) and (idx or cursor or pending or seed_after)
                    and allow_unlink and not replay_pending and not replay_ready and not state.get("sweep_first")):
                for _ in range(max(1, min(32, max_entries // 2))):
                    if time.monotonic() >= deadline:
                        break
                    row = next_due(0, early_after)
                    if row is None or not retire_cohort(row[1], 0):
                        break
                    early_after = row
                    early_count += 1

            # 老索引只按原主键补登一页。结束后常规回收只遍历到期待清理键。
            if seed_after is not None and early_count < max_entries:
                names = db.execute("SELECT name FROM gw_seg_files WHERE directory='requests/terminal' AND name>? "
                                   "ORDER BY name LIMIT ?", (seed_after, min(max_entries - early_count, 32))).fetchall()
                for (name,) in names:
                    if time.monotonic() >= deadline:
                        break
                    result["scanned_entries"] += 1
                    try:
                        _key("requests/terminal", name)
                        _seed_terminal_cohort(paths, db, name)
                    except (ValueError, OSError, DataCorruptionError) as exc:
                        result["errors"].append({"path": f"requests/terminal/{name}", "reason": str(exc),
                                                 "error_type": type(exc).__name__})
                    seed_after = name
                if not names:
                    seed_after = None
            while time.monotonic() < deadline and result["scanned_entries"] < max_entries:
                if replay_ready and writers_drained:
                    name = replay_ready[0] + ".json"
                    # 发布队列可先于关联件清理落盘。重试要沿当前阶段核对所有仍在位的成员。
                    phase = db.execute("SELECT stream_only FROM gw_seg_cohort WHERE name=?", (name,)).fetchone()
                    if phase is not None and not retire_cohort(name, phase[0]):
                        break
                    replay_ready.pop(0)
                    continue
                if idx >= len(directories):
                    stream_only = idx - len(directories)
                    row = None
                    if not stream_only or writers_drained:
                        row = next_due(stream_only, cohort_after)
                    if row is None:
                        cohort_after = (0, "")
                        if not stream_only:
                            idx += 1
                            continue
                        idx = 0
                        result["complete"] = seed_after is None and (not writers_drained or not replay["pending"])
                        break
                    _, name = row
                    if not retire_cohort(name, stream_only):
                        break
                    cohort_after = row
                    continue
                directory = directories[idx]
                if not pending:
                    if finished:
                        idx += 1
                        cursor, finished = {}, False
                        continue
                    from ..user_space import kept_files as _kept_mod

                    dir_path = paths.root.joinpath(*directory.split("/"))
                    if _kept_mod.active_dir(dir_path) is not None and not dir_path.is_dir():
                        idx += 1
                        cursor, finished = {}, False
                        continue
                    pending, cursor, finished = directory_page(
                        paths.root, tuple(directory.split("/")), cursor, min(32, max_entries - result["scanned_entries"]),
                    )
                    if not pending:
                        continue
                name = pending.pop(0)
                result["scanned_entries"] += 1
                if not name.endswith(".json") or name.startswith("."):
                    continue
                try:
                    _key(directory, name)
                    if directory == "responses" and gateway_record_exists(paths.terminal / name):
                        continue
                    with ExitStack() as unlink_scope, try_gateway_turn_transition(paths, name[:-5]) as acquired:
                        if not acquired or _in_flight(paths, name):
                            result["skipped"] += 1
                            continue
                        operation = _pack_input_locked if idx == 0 else _pack_pair_locked
                        grace_options = {"loose_grace": loose_grace_seconds} if idx != 0 else {}
                        packed, unlinked = operation(paths, name, now=timestamp, period=period,
                                                     max_bytes=max_bytes, grace=unlink_grace_seconds, deadline=None,
                                                     database=db, allow_unlink=allow_unlink,
                                                     unlink_guard=unlink_guard, unlink_scope=unlink_scope,
                                                     **grace_options)
                        result["packed"] += packed
                        result["unlinked"] += unlinked
                        result["skipped"] += int(not packed and not unlinked)
                except (ValueError, TypeError, OSError, sqlite3.Error, DataCorruptionError, StandaloneSourceUnproven) as exc:
                    result["skipped"] += 1
                    if isinstance(exc, (BlockingIOError, TimeoutError)):
                        # 原件仍在，下一轮完整扫描会重试。继续点留给本轮尚未检查的文件。
                        if time.monotonic() >= deadline:
                            break
                    else:
                        reason = exc.invariant if isinstance(exc, DataCorruptionError) else ""
                        result["errors"].append({"path": f"{directory}/{name}", "reason": reason or type(exc).__name__})
            state = dict(directory=idx, cursor=cursor, pending=pending, finished=finished,
                         cohort_after=cohort_after, seed_after=seed_after, replay_pending=replay["pending"],
                         replay_ready=replay_ready)
            if idx < len(directories) and not result["complete"] and early_after[1]:
                state["early_after"] = early_after
                # 一条预算或单个大件已耗光时间时，下片一定先续原巡检。
                if early_count and result["scanned_entries"] == early_count:
                    state["sweep_first"] = True
            # 时间只属于未发表的回放批次。空队列不能让每次安静扫描都重写游标。
            if replay["pending"]:
                state["replay_time"] = replay_time
            saved = json.dumps(state)
            if not existing or existing[0] != saved:
                if (progress and 0 <= timestamp - progress[2] < 60.0 and cursor_only
                        and not replay["pending"] and not replay_ready and seed_after is None):
                    queue.scan_progress = (basis, saved, progress[2])
                else:
                    with db:
                        db.execute("INSERT OR REPLACE INTO gw_seg_scan VALUES(1,?)", (saved,))
                    if queue is not None:
                        queue.scan_progress = ((basis[0], (saved,)), saved, timestamp)
            elif progress and progress[1] != saved:
                queue.scan_progress = (basis, saved, progress[2])
    except (OSError, ValueError, sqlite3.Error, DataCorruptionError) as exc:
        result["errors"].append({"path": _INDEX, "reason": type(exc).__name__})
    return result


# LLM: H17D-01 第一个退出点：_publish 的 SQLite 事务已提交、尚未把段帧提交位改成 1 时退出。索引是提交权威，提交位只是丢失
#   SQLite 时识别回滚尾帧的离线后备：提交位仍为 0、但索引里同一路径的定位器正指向这一帧（段名、偏移、摘要、原路径都相同）的帧
#   已经提交。索引里没有、或指向别处的 0 位帧仍是事务回滚遗留，照旧跳过。
# 函数用途: 判断一帧提交位为 0 的段帧是否已由正式索引提交。
def _frame_committed_by_index(index, segment, offset, record):
    if index is None:
        return False
    directory, name = record["original_relpath"].rsplit("/", 1)
    row = index.execute(_ROW, (directory, name)).fetchone()
    return (row is not None and row[0] == segment and row[1] == offset and row[3] == record["sha256"]
            and row[4] == record["original_relpath"])


# LLM: H17D-01 第二个退出点：write_consumed_gateway_input_locked 已发表 consumed 段帧、尚未删掉旧热前像（queued 等）时退出。
#   同一原输入的旧热前像不是内容冲突：热件与段帧须都是合法输入回执、同一 request_id（与文件名一致）、同一
#   prepared_payload_digest，且热件尚未 consumed、段帧已是 consumed，才按已发表正文覆盖；任一项不符仍按冲突拒绝。
# 函数用途: 判断热原件是否是已发表 consumed 输入回执的同一请求旧前像。
def _superseded_input_preimage(parts, hot, published):
    if tuple(parts[:-1]) != ("input_receipts",):
        return False
    from .input_delivery_service import GatewayInputReceipt, _validate_prepared_request

    try:
        old = GatewayInputReceipt.from_dict(json.loads(hot))
        new = GatewayInputReceipt.from_dict(json.loads(published))
        _validate_prepared_request(old)
        _validate_prepared_request(new)
    except (ValueError, TypeError, KeyError, AttributeError, DataCorruptionError, StandaloneSourceUnproven):
        return False
    return (old.state != "consumed" and new.state == "consumed" and old.request_id == new.request_id
            and parts[-1] == new.request_id + ".json"
            and old.prepared_payload_digest == new.prepared_payload_digest)


def unpack_segments_to_legacy(paths: GatewayPaths, *, since_ts: float | None = None) -> dict:
    """离线展开。段自身带完整路径和摘要；已有不同内容的热原件始终保留。"""
    if since_ts is not None and not math.isfinite(since_ts):
        raise ValueError("invalid_gateway_unpack_timestamp")
    result = dict(restored=0, unchanged=0, conflicts=0, invalid=0)
    index = None

    def restore_segment(name):
        fd = open_readonly_file_beneath(paths.root, (*_SEGMENTS, name))
        with os.fdopen(fd, "rb") as source:
            if os.fstat(fd).st_nlink != 1:
                raise ValueError("gateway_terminal_segment_multiple_links")
            while True:
                offset = source.tell()
                frame = source.readline(_MAX_FRAME + 1)
                if not frame:
                    break
                if len(frame) > _MAX_FRAME:
                    result["invalid"] += 1
                    while frame and not frame.endswith(b"\n"):
                        frame = source.readline(_MAX_FRAME + 1)
                    continue
                try:
                    record, raw = _decode(frame)
                    if since_ts is not None and record["packed_at"] < since_ts:
                        continue
                    if not record["published"] and not _frame_committed_by_index(index, name, offset, record):
                        continue
                    parts = tuple(record["original_relpath"].split("/"))
                    with locked_rooted_json_path(paths.root, parts):
                        current = _snapshot(paths, parts)
                        content = current.content if current is not None else None
                        if content is not None and content != raw and _superseded_input_preimage(parts, content, raw):
                            write_bytes_atomic_beneath(paths.root, parts, raw)
                            outcome = "restored"
                        else:
                            outcome = cold_segment_engine.restore_missing_copy(
                                content, raw, lambda: write_bytes_atomic_beneath(paths.root, parts, raw),
                            )
                        result[outcome] += 1
                except (OSError, ValueError, AttributeError, KeyError, TypeError, sqlite3.Error):
                    result["invalid"] += 1

    def count_segment_error(_name, _exc):
        result["invalid"] += 1

    try:
        folder = open_directory_beneath(paths.root, _SEGMENTS, require_dir_fd=True)
    except FileNotFoundError:
        return result
    try:
        with ExitStack() as held:
            try:
                index = held.enter_context(_segment_index(paths))
            except (DataCorruptionError, BlockingIOError):
                # 索引缺失或读不了时只认段帧自身的提交位，与原离线展开一致。
                index = None
            cold_segment_engine.scan_segments(
                folder, lambda name: bool(_SEGMENT.fullmatch(name)), restore_segment,
                on_error=count_segment_error, errors=(OSError, ValueError),
            )
    finally:
        os.close(folder)
    return result
