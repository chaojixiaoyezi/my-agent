"""旧输入仅冷备份保热件，空客户端outbox可移走；仅写archive，不移动控制操作或锁。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..common.json_io import check_io_deadline, locked_json_path
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..runtime_errors import DataCorruptionError
from ..user_space.directory_paging import directory_page
from .gateway_terminal_segments import (
    compact_legacy_gateway_terminal_slice as compact_legacy_gateway_terminal_slice,
    gateway_terminal_packing_policy,
    lookup_gateway_terminal_segment,
    unpack_segments_to_legacy as unpack_segments_to_legacy,
)
from .io import locked_file_transition, try_gateway_turn_transition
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
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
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


def lookup_runtime_file(paths, directory: str, name: str, *, deadline=None) -> Path | PackedRuntimeFile | None:
    if directory == "client_outbox":
        return _lookup_monthly_file(paths, directory, name, deadline=deadline)
    if directory not in ("input_receipts", "responses", "requests/terminal") or Path(name).name != name:
        raise ValueError("invalid_runtime_archive_key")
    check_io_deadline(deadline)
    hot = paths.root / directory / name
    if os.path.lexists(hot):
        return hot
    if directory == "input_receipts":
        try:
            packed = lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline)
        except (DataCorruptionError, FileNotFoundError):
            old = _lookup_monthly_file(paths, directory, name, deadline=deadline)
            if old is not None:
                return old
            raise
        if packed is not None:
            return PackedRuntimeFile(packed)
        return _lookup_monthly_file(paths, directory, name, deadline=deadline)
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
    if raw is None or hashlib.sha256(raw).hexdigest() != digest:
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
        from .input_delivery_service import GatewayInputReceipt, _validate_prepared_request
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
        if any((folder / f'{key}.json').exists() for folder in (paths.inbox, paths.processing) for key in keys):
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
            digest = hashlib.sha256(raw).hexdigest()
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
def archive_terminal_slice(paths, *, directory: str, before: float, max_entries: int = 128,
                           max_ms: float = 50, retention_days: float = 7,
                           max_bytes: int = 4 * 1048576, deadline: float | None = None) -> dict:
    """封存一片旧终态并移除已核实的松散原件；before不越过七天，跨slice继续原目录枚举。"""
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
    if time.monotonic() >= deadline:
        return result
    if not folder.exists() and not archive.exists():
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
