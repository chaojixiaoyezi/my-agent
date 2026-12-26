"""按域导入小型 owner 状态。生产尚未开放迁移；未封住所有旧写者时保留原件。

首迁顺序：runtime 写准备意图 → 绑定私有库 → 单库提交 → runtime 确认见证。
未确认时不开放新写。没有跨 WAL 原子提交，也不把同户车道当作写锁。
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path

from ..common import json_io, step_looks
from ..common.nofollow_fs import (
    NoFollowPathError,
    _SnapshotLeafChanged,
    inspect_file_snapshot_beneath,
    list_names_beneath,
    open_directory_beneath,
    open_private_lock_beneath,
    read_bytes_snapshot_beneath,
)
from ..io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    _projection_directory,
    _regular_file_stat,
    _verify_sidefiles,
    readonly_sqlite_connection,
)
from ..io.sqlite_connection import (
    SQLITE_JOURNAL_SIZE_LIMIT_BYTES,
    TrackedSQLiteConnection,
    sqlite_error_details,
)
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_schema import schema_fingerprint
from ..io.sqlite_scope import (
    SQLiteCommitDurability,
    ensure_private_sqlite_birth,
    scoped_budgeted_connection,
    sqlite_commit_durability,
    sqlite_connection_scope,
    sqlite_owner_lane,
)
from ..local_storage.segment_store import _SCHEMA as _SEGMENT_DDL
from ..runtime_db.repository import RuntimeRepository
from ..runtime_db.schema import runtime_db_path
from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
from .owner_state_row_schema import DDL as _FR_DDL

_LOG = logging.getLogger(__name__)
_FILE = "owner_state.sqlite3"
_FR_FINGERPRINT = schema_fingerprint(("owner_state.file_rows.v1", _FR_DDL))
# 第 2 步：本户月段目录与定位表（segment_store 原 DDL），与文件行共用 fr_schema 盖章。
_SEGMENT_FINGERPRINT = schema_fingerprint(("owner_state.segments.v1", _SEGMENT_DDL))
_PREPARE = "owner_state_preparing"
_WITNESS = "owner_state_epoch"
_MISSING = "OWNER_STATE_MISSING_WITH_WITNESS"
# 导入状态库与见证写事务的 SQLite 忙等上限。
_OWNER_STATE_BUSY_TIMEOUT_MS = 3000
# 小域一轮的目录项预算，亦限制单片最多触达的户数。
_OWNER_STATE_MAX_ENTRIES = 512
# 小域一轮最多采集的旧文件与一致数据库快照总字节数。
_OWNER_STATE_MAX_BYTES = 8 * 1024 * 1024
# 小域一次导入或按版写入的行数上限，超过时整批保留待处理。
_OWNER_STATE_MAX_ROWS = 8192
# 进程内已迁域提示的文件身份上限，满后整表丢弃。
_MOVED_CACHE_MAX_ENTRIES = 4096
_MOVED: dict[tuple, tuple[str, frozenset[tuple[str, int]]]] = {}
# 路由投影与已迁提示分开。按户摘掉整个槽，在途读者只能回填已脱离的旧槽。
_ROUTE_SLOTS: dict[Path, dict] = {}


class OwnerStateError(RuntimeError):
    def __init__(self, code: str, *, detail: str | None = None):
        self.code = code
        super().__init__(code if detail is None else f"{code}: {detail}")
        if code == _MISSING:
            _LOG.error("%s: 见证存在，暂停导入；需核对并恢复同户、同代的状态库与日志", code)


class _ReadBusy(OwnerStateError):
    def __init__(self):
        super().__init__("OWNER_STATE_READ_BUSY")


class AccessDenied(OwnerStateError):
    """拒绝不是未迁移。业务方须中止本户操作，不能回写旧件。"""


@dataclass(frozen=True)
class Refusal:
    code: str

    def __bool__(self):
        raise AccessDenied(self.code)


def _denial(error):
    if isinstance(error, AccessDenied):
        return error.code
    if isinstance(error, PermissionError) or (isinstance(error, ProjectionReadUnavailableError)
            and error.reason in ("projection_permission_repair_required", "projection_path_access_denied")):
        return "OWNER_STATE_PERMISSION_DENIED"
    raise error


@dataclass(frozen=True)
class Source:
    pattern: str
    sqlite: bool = False
    # 仅在全部写者都已改造时声明 json_io；none 表示存在无锁写者，缺省为未知。
    writer_lock: str | None = None


@dataclass(frozen=True, order=True)
class Row:
    key: str
    revision: int
    value: bytes


@dataclass(frozen=True)
class Domain:
    name: str
    layout_version: int
    sources: tuple[Source, ...]
    importer: Callable[[str, bytes | sqlite3.Connection], Iterable[Row]]
    verifier: Callable[[str, bytes | sqlite3.Connection], tuple[int, str]]
    exporter: Callable[[Iterable[Row]], Iterable[tuple[str, bytes]]]
    # 交付给导出器时必须明确声明，即便该域没有未结项（显式返回空序列）。
    export_live: Callable[[Iterable[Row]], Iterable[tuple[str, bytes]]] | None = None

    # 旧 JSON 没有逐行版本，只有域 CAS。必须显式定义无版差量的合并语义；
    # 不得向回导 JSON 注入伪修订，也不得改变有版域的单调性。
    unversioned_delta: Callable[[tuple[Row, ...], tuple[Row, ...], str], Iterable[Row]] | None = None

    # 仅显式登记的整文件域：旧版在回导后可用单一文件重写整个集合。
    whole_file_after_export: bool = False

    def __post_init__(self):
        if self.unversioned_delta is not None and (len(self.sources) != 1 or self.sources[0].sqlite
                or any(ch in self.sources[0].pattern for ch in "*?[")):
            raise ValueError("OWNER_STATE_SINGLE_SOURCE_REQUIRED")
        if self.whole_file_after_export and (self.unversioned_delta is None or self.sources[0].writer_lock != "json_io"):
            raise ValueError("OWNER_STATE_SINGLE_SOURCE_REQUIRED")
        if (not re.fullmatch("[a-z][a-z0-9_]{0,47}", self.name) or self.name.startswith("sqlite")
                or type(self.layout_version) is not int or self.layout_version < 1
                or not 1 <= len(self.sources) <= _OWNER_STATE_MAX_ENTRIES):
            raise ValueError("OWNER_STATE_INVALID_DOMAIN")


@dataclass(frozen=True)
class _LocalStoreDomain:
    """原位域只登记工作区，既不采集整个 local.db，也不接管正文。"""
    whole_file_after_export = False
    name: str = "local_store_short_body"
    layout_version: int = 1
    sources: tuple[Source, ...] = ()


LOCAL_STORE_SHORT_BODY = _LocalStoreDomain()


@dataclass(frozen=True)
class Result:
    state: str
    rev: int = 0
    changed: bool = False
    retained: int = 0


@dataclass(frozen=True)
class _Snapshot:
    stamp: tuple[int, int, int, int, str]
    rows: tuple[Row, ...]
    digest: str


def canonical_digest(rows: Iterable[Row]) -> tuple[int, str]:
    ordered = sorted(rows)
    digest = hashlib.sha256()
    for row in ordered:
        digest.update(json.dumps([row.key, row.revision, row.value.hex()], separators=(",", ":")).encode())
    return len(ordered), digest.hexdigest()


def _checked_rows(rows, limit=_OWNER_STATE_MAX_ROWS):
    rows = tuple(islice(rows, limit + 1))
    if len(rows) > limit or len({r.key for r in rows}) != len(rows):
        raise OwnerStateError("OWNER_STATE_ROW_LIMIT_OR_DUPLICATE")
    for row in rows:
        if (not isinstance(row.key, str) or not row.key or type(row.revision) is not int
                or not 0 <= row.revision < 2**63 or not isinstance(row.value, bytes)):
            raise OwnerStateError("OWNER_STATE_INVALID_ROW")
    return tuple(sorted(rows))


def _names(root, domain):
    names = {}
    remaining = _OWNER_STATE_MAX_ENTRIES
    for source in domain.sources:
        parts = source.pattern.split("/")
        if (any(p in ("", ".", "..") or "\\" in p for p in parts)
                or "\x00" in source.pattern or "**" in source.pattern
                or any(set(p) & set("*?[") for p in parts[:-1])):
            raise ValueError("OWNER_STATE_INVALID_SOURCE")
        leaf = parts[-1]
        if set(leaf) & set("*?["):
            entries = list_names_beneath(root, tuple(parts[:-1]), limit=remaining + 1)
            remaining -= len(entries)
            leaves = [name for name in entries if fnmatchcase(name, leaf)]
        else:
            remaining -= 1
            leaves = [leaf]
        if remaining < 0:
            raise OwnerStateError("OWNER_STATE_SOURCE_LIMIT")
        for item in leaves:
            name = "/".join([*parts[:-1], item])
            if (name in names or name.casefold().startswith((_FILE, "runtime.db"))
                    or name.endswith(("-wal", "-shm", "-journal", ".lock"))):
                raise ValueError("OWNER_STATE_SOURCE_OVERLAP")
            names[name] = source.sqlite
    return names


def _legacy_mode(info):
    # 只兼容旧属主的只读共享位，不能将组/其它用户的写权限带入新库。
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise AccessDenied("OWNER_STATE_PERMISSION_DENIED")


def _private_source(info):
    _legacy_mode(info)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AccessDenied("OWNER_STATE_SOURCE_UNVERIFIED")


def _legacy_source(root, name, *, sqlite=False, parents=None, parents_only=False):
    # 快照原语核身份，不核权限；另核本户内各级，不能只看直接父目录。
    parts = tuple(name.split("/"))
    for depth in range(len(parts)):
        try:
            fd = open_directory_beneath(root, parts[:depth], require_dir_fd=True,
                                        expected_identities=parents[:depth + 1] if parents else None)
        except FileNotFoundError as exc:
            if parents:
                raise _ReadBusy() from None
            # 只认本层新查的相对目录缺失；根、已验前缀或重名而无法定位的异常仍交快照判断。
            if (depth and exc.errno == errno.ENOENT and exc.filename == parts[depth - 1]
                    and exc.filename not in parts[:depth - 1]):
                return False
            return
        try:
            _legacy_mode(os.fstat(fd))
            if depth + 1 == len(parts) and not parents_only:
                for suffix in (("", "-wal", "-shm", "-journal", ".lock") if sqlite else ("", ".lock")):
                    try:
                        info = os.stat(parts[-1] + suffix, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    _private_source(info)
        finally:
            os.close(fd)


def _legacy_lock_birth(root, name):
    """前台和重导共用同一把 JSON 锁；核实原件，不收紧或修复已有旁锁。"""
    def existing_or_new(_create):
        _legacy_source(root, name)
        fd = open_private_lock_beneath(root, tuple((name + ".lock").split("/")))
        try:
            _private_source(os.fstat(fd))
        except BaseException:
            os.close(fd)
            raise
        return fd

    return existing_or_new


def _stamp(info, data):
    # 导出的临时文件还可处于已登记的双链接阶段；各入口独立核对允许的链接数。
    _legacy_mode(info)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, hashlib.sha256(data).hexdigest()


def _source_leaf(root, name, budget, *, recheck=False):
    parts = tuple(name.split("/"))
    try:
        if _legacy_source(root, name) is False:
            return None
        snap = read_bytes_snapshot_beneath(root, parts, max_bytes=budget, require_dir_fd=True)
        if snap is not None:
            _legacy_source(root, name, parents=snap.parents)
        return snap
    except FileNotFoundError as exc:
        # 正常初始缺叶由快照返回 None；打开后失去名字不能算一次确认的缺失。
        raise _ReadBusy() from exc
    except _SnapshotLeafChanged as exc:
        if exc.cleanup_failed:
            raise OwnerStateError("OWNER_STATE_SOURCE_UNVERIFIED") from exc
        raise _ReadBusy() from exc
    except NoFollowPathError as exc:
        # 未分型的路径异常也可能来自同一叶的版本漂移。仅补看一次身份，绝不取用失败样本。
        if recheck:
            raise OwnerStateError("OWNER_STATE_SOURCE_UNVERIFIED") from exc
        try:
            current = inspect_file_snapshot_beneath(root, parts, require_dir_fd=True)
        except FileNotFoundError as missing:
            raise _ReadBusy() from missing
        except NoFollowPathError as failure:
            raise OwnerStateError("OWNER_STATE_SOURCE_UNVERIFIED") from failure
        if current is not None:
            _private_source(current.stat)
        raise _ReadBusy() from exc


@contextmanager
def _read_source(root, name, sqlite, budget):
    if not sqlite:
        snap = _source_leaf(root, name, budget)
        if snap is None:
            yield None
        else:
            yield _stamp(snap.stat, snap.content), snap.content, len(snap.content)
        return

    # SQLite 由原只读门核目录链、主库和侧车；另开裸 FD 再关闭会释放进程内该 inode 的锁。
    # 独立短租取包含已提交 WAL 的一致页像，不能只散列主文件或使用旧连接的缓存。
    path = root / name
    with ExitStack() as scope:
        try:
            _, verify = scope.enter_context(_projection_directory(path, read_only=True, require_private_directory=False))
        except FileNotFoundError:
            yield None
            return
        _legacy_source(root, name, sqlite=True)
        before = _regular_file_stat(path, require_owner=True)
        if before is None:
            if any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")):
                raise OwnerStateError("OWNER_STATE_SOURCE_DB_MISSING")
            yield None
            return
        with sqlite_connection_scope(False), readonly_sqlite_connection(
                path, stable_wal_snapshot=True, require_private_directory=False) as db:
            db.execute("BEGIN")
            try:
                size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
                if not 0 < size <= budget or not hasattr(db, "serialize"):
                    raise OwnerStateError("OWNER_STATE_SNAPSHOT_UNAVAILABLE")
                data = db.serialize()
                verify()
                _legacy_source(root, name, sqlite=True)
                after = _regular_file_stat(path, require_owner=True)
                if (len(data) != size or after is None or _identity(after) != _identity(before)
                        or (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                        != (before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
                    raise OwnerStateError("OWNER_STATE_SOURCE_CHANGED")
                yield _stamp(before, data), db, len(data)
            finally:
                db.rollback()


def _snapshots(root, domain, *, check_only=False):
    result = {}
    remaining, rows_left = _OWNER_STATE_MAX_BYTES, _OWNER_STATE_MAX_ROWS
    for name, sqlite in _names(root, domain).items():
        with _read_source(root, name, sqlite, remaining) as source:
            if source is None:
                continue
            stamp, value, size = source
            remaining -= size
            if check_only:
                result[name] = stamp
                continue
            try:
                rows = _checked_rows(domain.importer(name, value), rows_left)
                verified = domain.verifier(name, value)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                if sqlite:
                    raise
                # 只复核报错这一叶；即便已经换成好版本也交下一片重采整批。
                again = _source_leaf(root, name, remaining + size, recheck=True)
                if again is None or _stamp(again.stat, again.content) != stamp:
                    raise _ReadBusy() from exc
                raise OwnerStateError("OWNER_STATE_SOURCE_INVALID") from exc
            rows_left -= len(rows)
            count, digest = canonical_digest(rows)
            if verified != (count, digest):
                raise OwnerStateError("OWNER_STATE_DIGEST_MISMATCH")
            result[name] = _Snapshot(stamp, rows, digest)
    return result


def _identity(info):
    return info.st_dev, info.st_ino


def _runtime_info(root):
    path = runtime_db_path(root)
    info = _regular_file_stat(path, require_owner=True)
    if info:
        _legacy_mode(info)
        for suffix in ("-wal", "-shm", "-journal", ".generation.lock"):
            try:
                side = _regular_file_stat(path.with_name(path.name + suffix), require_owner=True,
                                          transient_unlinked=True)
            except BlockingIOError as exc:
                raise _ReadBusy() from exc
            if side:
                _legacy_mode(side)
                # 运行库的代次锁有独立私有契约；拒绝而非让写门顺手 chmod。
                if suffix == ".generation.lock" and side.st_mode & 0o077:
                    raise AccessDenied("OWNER_STATE_GENERATION_LOCK_NOT_PRIVATE")
    return info


@dataclass(frozen=True)
class _Owner:
    path: Path
    parent_fd: int
    verify: Callable[[], None]
    runtime_id: tuple[int, int] | None
    key: str

    def check(self):
        self.verify()
        info = _runtime_info(self.path.parent)
        if not info or self.runtime_id != _identity(info):
            raise OwnerStateError("OWNER_STATE_WITNESS_DB_CHANGED")

    def _main_file(self, ticket):
        info = _regular_file_stat(self.path, require_owner=True)
        if info is not None and stat.S_IMODE(info.st_mode) != 0o600:
            raise PermissionError("OWNER_STATE_NOT_PRIVATE")
        if ticket and (not info or not ticket.epoch.endswith(f":{info.st_dev}:{info.st_ino}")):
            raise OwnerStateError(_MISSING)
        return info

    def _birth_journal(self):
        try:
            return os.stat(_FILE + "-journal", dir_fd=self.parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def _check_birth_sidefiles(self, ticket):
        # 首次转 WAL 时能观测到刚被 SQLite 摘链的 rollback journal。
        # 在同一次 stat 上区分失链与多链；不能事后重查或从异常字符串猜测。
        journal = self._birth_journal()
        for suffix in ("-wal", "-shm"):
            try:
                info = _regular_file_stat(self.path.with_name(_FILE + suffix), require_owner=True,
                                          transient_unlinked=True)
            except BlockingIOError as exc:
                # 另一进程的最后一个连接关闭时 SQLite 正在摘除 WAL/SHM：短暂失链只算忙，不当成状态库丢失。
                raise _ReadBusy() from exc
            if info is not None and stat.S_IMODE(info.st_mode) != 0o600:
                raise OwnerStateError(_MISSING)
        if journal is None:
            return
        if (not stat.S_ISREG(journal.st_mode) or stat.S_IMODE(journal.st_mode) != 0o600
                or journal.st_uid != os.geteuid() or journal.st_nlink not in (0, 1)):
            raise OwnerStateError(_MISSING)
        # 仍有单链接时留给 SQLite 原生恢复，不能因上次中断永远 busy。
        if journal.st_nlink == 0:
            self.check()
            self._main_file(ticket)
            raise _ReadBusy()

    def state_file(self, ticket: _Ticket | None = None):
        try:
            info = self._main_file(ticket)
            if ticket and not ticket.published and ticket.epoch.count(":") == 3 and self.parent_fd is not None:
                self._check_birth_sidefiles(ticket)
            else:
                try:
                    _verify_sidefiles(self.path, transient_unlinked=True)
                except BlockingIOError as exc:
                    raise _ReadBusy() from exc
            return info
        except (OSError, ValueError) as exc:
            if ticket:
                raise OwnerStateError(_MISSING) from exc
            raise


@contextmanager
def _owner(root):
    root = Path(root)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("OWNER_STATE_INVALID_ROOT")
    if root.parts[-3:-1] == ("owners", "local"):
        logical = ("local", "main" if root.name == "main" else "user", root.name)
    elif root.parts[-5:-3] == ("owners", "providers") and root.parent.name in ("users", "groups"):
        logical = root.parts[-3:]
    else:
        raise ValueError("OWNER_STATE_INVALID_ROOT")
    path = root / _FILE
    with _projection_directory(path, read_only=True, require_private_directory=False) as (fd, verify):
        info = _runtime_info(root)
        runtime_id = _identity(info) if info else None
        key = hashlib.sha256(json.dumps((logical, _identity(os.fstat(fd)), runtime_id)).encode()).hexdigest()
        yield _Owner(path, fd, verify, runtime_id, key)


@dataclass(frozen=True)
class _Ticket:
    epoch: str
    published: bool


@contextmanager
def _runtime(owner):
    owner.check()
    path = runtime_db_path(owner.path.parent)
    _verify_sidefiles(path)
    repo = RuntimeRepository(path, existing_only=True, existing_write_busy_timeout_ms=_OWNER_STATE_BUSY_TIMEOUT_MS)
    with sqlite_commit_durability(SQLiteCommitDurability.PRE_EFFECT), repo.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        owner.check()
        yield db
        owner.check()


def _ticket(db, owner):
    marks = dict(db.execute("SELECT key,value FROM metadata WHERE key IN (?,?)", (_WITNESS, _PREPARE)))
    if not marks:
        if owner._main_file(None) is None:
            _verify_sidefiles(owner.path)
            return None
        # 冷读可能先读到旧标记页，随后另一个导入者已完成出生。沿写端再核一次。
        raise OwnerStateError("OWNER_STATE_WITNESS_MISSING")
    if len(marks) != 1:
        raise OwnerStateError("OWNER_STATE_WITNESS_CONFLICT")
    epoch = next(iter(marks.values()))
    published = _WITNESS in marks
    if (not isinstance(epoch, str) or not re.fullmatch(owner.key + r":[0-9a-f]{32}(?::[0-9]+:[0-9]+)?", epoch)):
        raise OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
    ticket = _Ticket(epoch, published)
    if published or epoch.count(":") != 1:
        owner.state_file(ticket)
    return ticket


def _sqlite_busy(exc):
    # 清理失败可能含有独立故障，不能被业务首因的 BUSY 覆盖。
    return (getattr(exc, "sqlite_cleanup_error", None) is None
            and sqlite_error_details(exc).get("category") in ("busy", "locked"))


def _activation_interrupted(exc):
    from ..runtime_db.recovery_guard import classify_sqlite_operational_error

    if (getattr(exc, "sqlite_cleanup_error", None) is not None
            or getattr(exc.__cause__, "sqlite_cleanup_error", None) is not None):
        return False
    if isinstance(exc, ProjectionReadUnavailableError):
        return exc.retryable and classify_sqlite_operational_error(exc) != "integrity_review"
    if isinstance(exc, sqlite3.Error):
        return (classify_sqlite_operational_error(exc) == "bounded_backoff"
                or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT)
    return (isinstance(exc, (BlockingIOError, InterruptedError, TimeoutError))
            or isinstance(exc, OSError) and exc.errno in (errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.ETIMEDOUT))


# 函数用途: 看见证用的只读连接；正在看这个人（readonly_probe_scope）时就用那一个，不为问一句再开一次库。
@contextmanager
def _witness_reader(repo, owner_root):
    from .kept_files import current_readonly_probe_connection

    _, probing = current_readonly_probe_connection(owner_root)
    if probing is not None:
        yield probing
        return
    with repo._runtime_connection() as db:
        yield db


def _read_ticket(owner):
    # 现存见证投影零等待；本片读不到就交还调用方，不重试、不走首次建库。
    repo = RuntimeRepository(runtime_db_path(owner.path.parent), read_only=True, existing_only=True)
    try:
        with _witness_reader(repo, owner.path.parent) as db:
            owner.check()
            ticket = _ticket(db, owner)
            owner.check()
            return ticket
    except ProjectionReadUnavailableError as exc:
        if exc.retryable is not True or exc.effect_scope != "projection_read":
            raise
        code = exc.sqlite_errorcode
        changed = exc.reason == "projection_generation_changed" and code is None
        busy = (exc.reason == "sqlite_read_busy" and exc.database == repo.db_path.name
                and exc.operation in ("open", "query") and type(code) is int
                and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                and (exc.__cause__ is None or _sqlite_busy(exc.__cause__)))
        if not (changed or busy):
            raise
        raise _ReadBusy() from exc
    except sqlite3.Error as exc:
        if not _sqlite_busy(exc):
            raise
        raise _ReadBusy() from exc
    except BlockingIOError as exc:
        if exc.errno != errno.EAGAIN:
            raise
        raise _ReadBusy() from exc


@contextmanager
def _admission(owner):
    # 仅捕获准入开库、BEGIN 和读取见证期间的原生忙码。写入、提交及归还不能改报未执行。
    admitted = False
    try:
        with _runtime(owner) as db:
            ticket = _ticket(db, owner)
            admitted = True
            yield db, ticket
    except sqlite3.Error as exc:
        if admitted or not _sqlite_busy(exc):
            raise
        raise _ReadBusy() from exc


def _admit(owner, *, create=False):
    if owner.runtime_id is None:
        if create or owner.state_file() is not None:
            raise OwnerStateError("OWNER_STATE_WITNESS_DB_MISSING")
        return None
    if not create:
        # 空户发现不得为缺失的运行库、代次锁或 owner_state 建文件。
        try:
            return _read_ticket(owner)
        except OwnerStateError as exc:
            if exc.code != "OWNER_STATE_WITNESS_MISSING":
                raise
        with _admission(owner) as (_, ticket):
            return ticket

    with _admission(owner) as (db, ticket):
        if ticket is None:
            epoch = f"{owner.key}:{uuid.uuid4().hex}"
            db.execute("INSERT INTO metadata(key,value) VALUES (?,?)", (_PREPARE, epoch))

    # 准备记录先落盘。若只建了空文件即中断，只能沿该记录认领未写入的私有空库。
    with _admission(owner) as (db, ticket):
        if ticket is None:
            raise OwnerStateError("OWNER_STATE_WITNESS_MISSING")
        if ticket.published or ticket.epoch.count(":") != 1:
            return ticket
        info = owner.state_file()
        if info is None:
            ensure_private_sqlite_birth(owner.path, parent_fd=owner.parent_fd)
            os.fsync(owner.parent_fd)
            info = owner.state_file()
        if info is None or info.st_size or any(os.path.lexists(f"{owner.path}{s}") for s in ("-wal", "-journal", "-shm")):
            raise OwnerStateError("OWNER_STATE_BIRTH_INCONSISTENT")
        bound = f"{ticket.epoch}:{info.st_dev}:{info.st_ino}"
        db.execute("UPDATE metadata SET value=? WHERE key=? AND value=?", (bound, _PREPARE, ticket.epoch))
        return _Ticket(bound, False)


def _publish(owner, ticket):
    if ticket.published:
        return
    with _runtime(owner) as db:
        live = _ticket(db, owner)
        if live is None or live.epoch != ticket.epoch:
            raise OwnerStateError("OWNER_STATE_WITNESS_CONFLICT")
        if not live.published:
            db.execute("UPDATE metadata SET key=? WHERE key=? AND value=?", (_WITNESS, _PREPARE, ticket.epoch))


def _configure(db, first, *, busy_timeout_ms=None):
    db.execute(f"PRAGMA busy_timeout={_OWNER_STATE_BUSY_TIMEOUT_MS if busy_timeout_ms is None else busy_timeout_ms}")
    if first and db.execute("PRAGMA page_count").fetchone()[0] == 0:
        # 小域一次通常只补几行。只在空库、进入 WAL 前选页；既有库不改页、不 VACUUM。
        db.execute("PRAGMA page_size=1024")
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
        raise OwnerStateError("OWNER_STATE_WAL_UNAVAILABLE")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    db.execute("PRAGMA wal_autocheckpoint=1000")


@contextmanager
def _state(owner, ticket, *, write=False, nonblocking=False):
    from ..runtime_db.recovery_guard import retry_transient_sqlite_busy

    def verify():
        owner.check()
        info = owner.state_file(ticket)
        if ticket.published and not info.st_size:
            raise OwnerStateError(_MISSING)

    def connect():
        return open_budgeted_sqlite(
            owner.path, owner.path.as_uri() + "?mode=rw", uri=True, factory=TrackedSQLiteConnection,
            before_connect=verify, timeout=0 if nonblocking else _OWNER_STATE_BUSY_TIMEOUT_MS / 1000,
        )

    verify()
    try:
        with scoped_budgeted_connection(owner.path, "owner_state", connect, prepare=lambda db: verify()) as db:
            verify()
            if nonblocking:
                _configure(db, not ticket.published, busy_timeout_ms=0)
            else:
                retry_transient_sqlite_busy(lambda: _configure(db, not ticket.published), budget_seconds=1)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                verify()
                empty = db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None
                if empty and ticket.published:
                    raise OwnerStateError(_MISSING)
                if not empty:
                    row = db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone()
                    if row != (ticket.epoch,):
                        raise OwnerStateError(_MISSING if ticket.published else "OWNER_STATE_IDENTITY_CHANGED")
                yield db, empty
                verify()
                db.commit()
            except BaseException:
                db.rollback()
                raise
    except sqlite3.Error as exc:
        if ticket.published and sqlite_error_details(exc).get("category") not in ("busy", "locked"):
            raise OwnerStateError(_MISSING) from exc
        raise


def _init(db, epoch):
    db.execute("CREATE TABLE owner_header(id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT NOT NULL, committed_rev INTEGER NOT NULL)")
    db.execute("INSERT INTO owner_header VALUES(1,?,0)", (epoch,))
    db.execute("""CREATE TABLE meta(
        domain TEXT PRIMARY KEY, layout_version INTEGER NOT NULL, state TEXT NOT NULL,
        epoch TEXT NOT NULL, imported_at REAL NOT NULL, rev INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE domain_sources(
        domain TEXT REFERENCES meta(domain), source TEXT, dev INTEGER, ino INTEGER, size INTEGER,
        mtime_ns INTEGER, sha256 TEXT, row_count INTEGER, digest TEXT, phase TEXT NOT NULL,
        PRIMARY KEY(domain,source)) WITHOUT ROWID""")
    _install_file_row_step(db)


def _file_row_schema_current(db):
    try:
        row = db.execute("SELECT fingerprint FROM fr_schema WHERE step=1").fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: fr_schema":
            raise
        return False
    if row != (_FR_FINGERPRINT,):
        # 指纹不符和缺少步骤不能混同，不能给未知结构重新盖章。
        raise OwnerStateError("OWNER_STATE_FR_SCHEMA_MISMATCH", detail="未改动；须核实本户已记录的结构版本后再安装。")
    return True


def _create_file_row_tables(db):
    for statement in _FR_DDL:
        db.execute(statement)


def _install_file_row_step(db):
    # 加表与盖章同事务；两个安装者同时发现缺席时，靠取得写票后的二次检查收敛。
    if not db.in_transaction:
        raise OwnerStateError("OWNER_STATE_FR_TRANSACTION_REQUIRED")
    if _file_row_schema_current(db):
        return False
    _create_file_row_tables(db)
    db.execute("INSERT INTO fr_schema(step,fingerprint) VALUES(1,?)", (_FR_FINGERPRINT,))
    return True


def _segment_schema_current(db):
    """月段目录是文件行之后的独立第 2 步；缺席返回 False，指纹不符拒绝，不给未知结构盖章。"""
    if not _file_row_schema_current(db):
        return False
    row = db.execute("SELECT fingerprint FROM fr_schema WHERE step=2").fetchone()
    objects = dict(db.execute("SELECT name,type FROM sqlite_master WHERE name IN "
                              "('segment_catalog','segment_lookup','segment_by_part')"))
    if row is None and not objects:
        return False
    # 无戳的既有对象不能由 IF NOT EXISTS 追认；有戳但缺表/索引也不是空户。
    if (row != (_SEGMENT_FINGERPRINT,) or
            objects != {"segment_catalog": "table", "segment_lookup": "table", "segment_by_part": "index"}):
        raise OwnerStateError("OWNER_STATE_FR_SCHEMA_MISMATCH", detail="未改动；须核实本户已记录的月段结构版本后再安装。")
    return True


def _install_segment_step(db):
    # 只由后台打包在已持写票的同一事务内安装；读路径和前台从不建表。
    if not db.in_transaction:
        raise OwnerStateError("OWNER_STATE_FR_TRANSACTION_REQUIRED")
    if not _file_row_schema_current(db):
        raise OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
    if _segment_schema_current(db):
        return False
    for statement in _SEGMENT_DDL:
        db.execute(statement)
    db.execute("INSERT INTO fr_schema(step,fingerprint) VALUES(2,?)", (_SEGMENT_FINGERPRINT,))
    return True


def _confirmed_file_row_ticket(owner):
    ticket = _read_ticket(owner) if owner.runtime_id else None
    if not ticket or not ticket.published:
        raise OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
    return ticket


@contextmanager
def _file_row_snapshot(owner, ticket, *, blocking=True):
    with readonly_sqlite_connection(owner.path, blocking=blocking, stable_wal_snapshot=True,
                                    require_private_directory=False) as db:
        db.execute("BEGIN")
        if db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone() != (ticket.epoch,):
            raise OwnerStateError(_MISSING)
        yield db
        owner.check()
        owner.state_file(ticket)


def install_file_row_schema(root: Path) -> bool:
    """只升级当前已取得见证的户。重复安装仅查固定头和指纹，不进入写车道。"""
    root = Path(root)
    with _owner(root) as owner:
        ticket = _confirmed_file_row_ticket(owner)
        with _file_row_snapshot(owner, ticket) as db:
            if _file_row_schema_current(db):
                return False
        with sqlite_owner_lane(root), _state(owner, ticket, write=True) as (db, _):
            return _install_file_row_step(db)


def _export_pending(db, ticket):
    if db.execute("SELECT 1 FROM meta WHERE state IN ('exporting','exported') LIMIT 1").fetchone():
        return True
    return _file_row_schema_current(db) and db.execute(
        "SELECT 1 FROM fr_watermark w JOIN fr_namespace n ON n.id=w.ns WHERE w.kind='export' AND n.epoch=? LIMIT 1",
        (ticket.epoch,)).fetchone() is not None


@contextmanager
def segment_catalog(root: Path):
    """后台打包的一页：一次核验见证、头纪元和导回未挂起并装好分片步骤，交出不在事务中的私有连接。

    连接只交给 SegmentStore 自管短事务（忙即失败，不等待）；调用方删原件前用 check 再核同一见证与主件。
    """
    root = Path(root)
    with _owner(root) as owner:
        ticket = _confirmed_file_row_ticket(owner)
        with sqlite_owner_lane(root):
            with _state(owner, ticket, write=True, nonblocking=True) as (db, _):
                if _export_pending(db, ticket):
                    raise OwnerStateError("OWNER_STATE_EXPORT_PENDING")
                _install_file_row_step(db)
                _install_segment_step(db)

            def check():
                owner.check()
                info = owner.state_file(ticket)
                if info is None or not info.st_size:
                    raise OwnerStateError(_MISSING)

            conn = open_budgeted_sqlite(owner.path, owner.path.as_uri() + "?mode=rw", uri=True,
                                        factory=TrackedSQLiteConnection, before_connect=check, timeout=0)
            try:
                conn.execute("PRAGMA busy_timeout=0")
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("PRAGMA foreign_keys=ON")
                if conn.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone() != (ticket.epoch,):
                    raise OwnerStateError(_MISSING)
                yield conn, check
                check()
            finally:
                conn.close()


@contextmanager
def segment_reader(root: Path):
    """读当前物理 owner 的已发布、同 epoch 的分片快照；不让状态库给自己签发见证，不创建表。"""
    root = Path(root)
    with _owner(root) as owner:
        if owner.state_file() is None:
            yield None
            return
        ticket = _confirmed_file_row_ticket(owner)
        with _file_row_snapshot(owner, ticket, blocking=False) as db:
            yield db if _segment_schema_current(db) else None


def _status(db, domain, ticket):
    row = db.execute("SELECT state,rev,layout_version,epoch FROM meta WHERE domain=?", (domain.name,)).fetchone()
    if not row:
        return Result("idle")
    if row[2:] != (domain.layout_version, ticket.epoch):
        raise OwnerStateError("OWNER_STATE_LAYOUT_OR_EPOCH_MISMATCH")
    count = db.execute("SELECT COUNT(*) FROM domain_sources WHERE domain=? AND phase IN ('retained','retiring','verified')", (domain.name,)).fetchone()[0]
    return Result(row[0], row[1], retained=count)


def _bump(db, domain, rev, state):
    if db.execute("UPDATE meta SET rev=rev+1,state=? WHERE domain=? AND rev=?",
                  (state, domain.name, rev)).rowcount != 1:
        raise OwnerStateError("OWNER_STATE_REV_CONFLICT")
    db.execute("UPDATE owner_header SET committed_rev=committed_rev+1 WHERE id=1")


def _merge(db, domain, rows, *, delta):
    table = f"{domain.name}_rows"
    changed = False
    for row in rows:
        previous = db.execute(f"SELECT revision,value FROM {table} WHERE key=?", (row.key,)).fetchone()
        if previous is not None:
            if previous == (row.revision, row.value):
                continue
            if delta and previous[0] > row.revision:
                continue
            if previous[0] >= row.revision:
                raise OwnerStateError("OWNER_STATE_ROW_CONFLICT")
        db.execute(f"INSERT INTO {table} VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                   "revision=excluded.revision,value=excluded.value", (row.key, row.revision, row.value))
        if db.execute(f"SELECT revision,value FROM {table} WHERE key=?", (row.key,)).fetchone() != (row.revision, row.value):
            raise OwnerStateError("OWNER_STATE_ROW_MISMATCH")
        changed = True
    return changed


def _read_all(db, domain):
    return _checked_rows(Row(*r) for r in db.execute(f"SELECT key,revision,value FROM {domain.name}_rows"))


def _patch(db, domain, batch, removed=()):
    """仅供无内生版本的单源域；调用方已在同一写事务核对域修订。"""
    table = f"{domain.name}_rows"
    if any(row.revision != 0 for row in batch) or set(removed).intersection(row.key for row in batch):
        raise OwnerStateError("OWNER_STATE_INVALID_PATCH")
    changed = False
    for key in removed:
        if db.execute(f"DELETE FROM {table} WHERE key=? AND revision=0", (key,)).rowcount != 1:
            raise OwnerStateError("OWNER_STATE_ROW_CONFLICT")
        changed = True
    for row in batch:
        changed |= bool(db.execute(f"INSERT INTO {table} VALUES(?,0,?) ON CONFLICT(key) DO UPDATE SET "
                                   "value=excluded.value WHERE revision=0 AND value<>excluded.value",
                                   (row.key, row.value)).rowcount)
        if db.execute(f"SELECT revision,value FROM {table} WHERE key=?", (row.key,)).fetchone() != (0, row.value):
            raise OwnerStateError("OWNER_STATE_ROW_MISMATCH")
    if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > _OWNER_STATE_MAX_ROWS:
        raise OwnerStateError("OWNER_STATE_ROW_LIMIT_OR_DUPLICATE")
    return changed


def _verify_and_merge(db, domain, snap) -> bool:
    # 先逐源核对事务内回读与事务外已验摘要的有序元组。主表可有更高修订，
    # 不能拿合并后的行数或某个旧源的摘要冒充逐源证明。
    table = f"{domain.name}_incoming"
    db.execute(f"CREATE TEMP TABLE {table}(key TEXT PRIMARY KEY, revision INTEGER, value BLOB) WITHOUT ROWID")
    db.executemany(f"INSERT INTO {table} VALUES (?,?,?)",
                   ((row.key, row.revision, row.value) for row in snap.rows))
    actual = tuple(Row(*r) for r in db.execute(f"SELECT key,revision,value FROM {table} ORDER BY key"))
    if actual != snap.rows:
        raise OwnerStateError("OWNER_STATE_DIGEST_MISMATCH")
    db.execute(f"DROP TABLE temp.{table}")
    if domain.unversioned_delta is None:
        return _merge(db, domain, actual, delta=True)
    previous = db.execute("SELECT row_count,digest,phase FROM domain_sources WHERE domain=? AND source=?",
                          (domain.name, domain.sources[0].pattern)).fetchone()
    current = _read_all(db, domain)
    # 旧名尚未退、且现行表仍等于上次源：旧写者一次完整的替换。
    # 已退后重现的 JSON 则是新差量，不能用其缺键删掉表中其他事实。
    if previous is None or previous[-1] == "exported":
        desired = actual
    elif previous[-1] == "retained" and canonical_digest(current) == previous[:2]:
        if not domain.whole_file_after_export and {r.key for r in current} - {r.key for r in actual}:
            raise OwnerStateError("OWNER_STATE_DELETE_UNCONFIRMED")
        desired = actual
    else:
        desired = _checked_rows(domain.unversioned_delta(current, actual, previous[-1]))
    after = {r.key: r for r in desired}
    before = {r.key: r for r in current}
    changed = _patch(db, domain, [r for r in desired if before.get(r.key) != r], before.keys() - after.keys())
    if _read_all(db, domain) != desired:
        raise OwnerStateError("OWNER_STATE_ROW_MISMATCH")
    # 无版输入有可能是增量而非合并结果，退源时必须验证整个已接收后像。
    db.execute("""CREATE TABLE IF NOT EXISTS unversioned_receipts(
        domain TEXT PRIMARY KEY REFERENCES meta(domain),source_sha TEXT NOT NULL,merged_digest TEXT NOT NULL)""")
    db.execute("""INSERT INTO unversioned_receipts VALUES(?,?,?) ON CONFLICT(domain) DO UPDATE SET
                  source_sha=excluded.source_sha,merged_digest=excluded.merged_digest""",
               (domain.name, snap.stamp[-1], canonical_digest(desired)[1]))
    return changed


def _reimport(db, domain, snaps, previous):
    # 缺源不是删除凭证。仅授权的整文件在旧版写回后能表达缺键删除。
    if (not previous or not previous.keys() <= snaps.keys()
            or any(record[-1] != "exported" for record in previous.values())):
        raise OwnerStateError("OWNER_STATE_EXPORT_SOURCE_INCOMPLETE")
    if domain.whole_file_after_export:
        # 单源、同 epoch、同一写锁；下方 _verify_and_merge 仍逐行回读并记录整图摘要。
        # 此处不预写，保留 exported 阶段供其走全量替换；任一步失败连同清单删除回滚。
        db.execute("DELETE FROM export_targets WHERE domain=?", (domain.name,))
        return
    rows = _checked_rows(row for snap in snaps.values() for row in snap.rows)
    keys = {row.key for row in rows}
    if any(key not in keys for key, in db.execute(f"SELECT key FROM {domain.name}_rows")):
        raise OwnerStateError("OWNER_STATE_EXPORT_DELETE_UNCONFIRMED")
    db.executemany(f"INSERT INTO {domain.name}_rows VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                   "revision=excluded.revision,value=excluded.value",
                   ((row.key, row.revision, row.value) for row in rows))
    actual = db.execute(f"SELECT key,revision,value FROM {domain.name}_rows")
    if canonical_digest(Row(*r) for r in actual) != canonical_digest(rows):
        raise OwnerStateError("OWNER_STATE_DIGEST_MISMATCH")
    db.execute("DELETE FROM export_targets WHERE domain=?", (domain.name,))


def _fixed_json_sources(domain):
    return all(not s.sqlite and re.fullmatch(r"(?:[a-z0-9_][a-z0-9_-]*/)*[a-z0-9_][a-z0-9_-]*\.json", s.pattern)
               for s in domain.sources)


def _apply(db, domain, ticket, current, snaps, *, workspace=None):
    previous = {r[0]: r[1:] for r in db.execute(
        "SELECT source,dev,ino,size,mtime_ns,sha256,row_count,digest,phase FROM domain_sources WHERE domain=?",
        (domain.name,))}
    pending = {name for name, record in previous.items() if record[-1] in ("retiring", "verified")}
    if pending:
        # 只接收域原先声明的发布入口，不能将暂名或通配枚举结果当成新源。
        if not _fixed_json_sources(domain) or any(s.writer_lock != "json_io" for s in domain.sources):
            return Result("source_unverified", current.rev, retained=current.retained)
        # 无行修订的单源增量可能是累计数；退源结束前无法区分绝对量与差量。
        if domain.unversioned_delta is not None:
            return current
    if current.state == "exported":
        if domain is LOCAL_STORE_SHORT_BODY:
            # 已整户回导并换代。新一代只为重新过门的工作区负责。
            db.execute("DELETE FROM local_store_short_body_rows")
        else:
            _reimport(db, domain, snaps, previous)
    if not current.rev:
        db.execute("INSERT INTO meta VALUES (?,?,?,?,?,0)",
                   (domain.name, domain.layout_version, "imported", ticket.epoch, time.time()))
        db.execute(f"CREATE TABLE {domain.name}_rows(key TEXT PRIMARY KEY, revision INTEGER NOT NULL, value BLOB NOT NULL) WITHOUT ROWID")
    changed = current.state != "imported"
    if domain is LOCAL_STORE_SHORT_BODY:
        changed = _merge(db, domain, (workspace,), delta=False) or changed
        if db.execute("SELECT 1 FROM local_store_short_body_rows LIMIT 1 OFFSET ?",
                      (_OWNER_STATE_MAX_ROWS,)).fetchone():
            raise OwnerStateError("OWNER_STATE_ROW_LIMIT_OR_DUPLICATE")
    for name, snap in snaps.items():
        signature = (*snap.stamp, len(snap.rows), snap.digest, "retained")
        if name in pending:
            # 原名另经正常快照、域解析和摘要核验。只按修订更新行，不改旧清单、
            # 授权或阶段。重放同一原名时没有行变化就不推进 CAS 版本。
            if previous[name][:-1] != signature[:-1]:
                changed |= _verify_and_merge(db, domain, snap)
            continue
        if previous.get(name) == signature:
            continue
        if name in previous and previous[name][-1] in ("absent", "retired"):
            _LOG.info("OWNER_STATE_SOURCE_REAPPEARED domain=%s", domain.name)
        _verify_and_merge(db, domain, snap)
        db.execute("""INSERT INTO domain_sources VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(domain,source)
            DO UPDATE SET dev=excluded.dev,ino=excluded.ino,size=excluded.size,mtime_ns=excluded.mtime_ns,
            sha256=excluded.sha256,row_count=excluded.row_count,digest=excluded.digest,phase=excluded.phase""",
                   (domain.name, name, *signature))
        changed = True
    # 缺文件不是业务删除。保留上次版本，等待有修订号的变更；绝不补种。
    for name in previous.keys() - snaps.keys() - pending:
        if previous[name][-1] not in ("absent", "retired"):
            db.execute("UPDATE domain_sources SET phase='absent' WHERE domain=? AND source=?", (domain.name, name))
            changed = True
    if changed:
        _bump(db, domain, current.rev, "imported")
    return Result("imported", current.rev + int(changed), changed, len(snaps) + len(pending - snaps.keys()))


def _confirm(owner, domain, ticket, result, snaps):
    # 这里不是退旧授权：复核末次 stat 与按名字删除之间不能排除换代；保留全部原件。
    try:
        latest = _snapshots(owner.path.parent, domain, check_only=True)
    except (OSError, sqlite3.Error, ValueError, OwnerStateError):
        latest = None
    if latest == {name: snap.stamp for name, snap in snaps.items()}:
        return result
    _LOG.warning("OWNER_STATE_DELTA_PENDING domain=%s", domain.name)
    with _state(owner, ticket, write=True) as (db, _):
        current = _status(db, domain, ticket)
        if current.rev != result.rev:
            return current
        _bump(db, domain, result.rev, "delta_pending")
    return Result("delta_pending", result.rev + 1, True, result.retained)


def activate(root: Path, domain: Domain | _LocalStoreDomain, *, ready: bool = False,
             reason: str = "fence_not_ready", workspace: Row | None = None) -> Result:
    """只在调用方明确放行时推进；小域预读和散列不持有写事务。

    busy 留待下一片重采，source_invalid 等域纠正格式，source_unverified 等重新核实来源。
    三者均不授权写入或退源；已提交后才发现变化仍走 delta_pending。
    """
    if ready is not True:
        _LOG.info("OWNER_STATE_FENCED domain=%s reason=%s", domain.name, reason)
        return Result("fenced")
    try:
        if domain is LOCAL_STORE_SHORT_BODY:
            if type(workspace) is not Row or workspace.revision != 1:
                raise OwnerStateError("LOCAL_STORE_WORKSPACE_REQUIRED")
            _checked_rows((workspace,))
            return _activate(root, domain, workspace=workspace)
        if workspace is not None or domain.name == LOCAL_STORE_SHORT_BODY.name:
            raise OwnerStateError("LOCAL_STORE_DOMAIN_REQUIRED")
        return _activate(root, domain)
    except _ReadBusy:
        # 见证只读、第二次准入和状态库租约均可能撞到同一轮创建。
        return Result("busy")
    except (AccessDenied, PermissionError, ProjectionReadUnavailableError) as exc:
        return Result(_denial(exc))
    finally:
        # 抛错或 busy 之前也可能已提交准备记录。
        invalidate_routes(Path(root))


def _require_reupgrade(owner, ticket):
    with _runtime(owner) as witness:
        if (_ticket(witness, owner) != ticket
                or witness.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()):
            raise OwnerStateError("OWNER_STATE_EXPORT_PENDING")
        if not storage_headers(witness)[1]:
            raise OwnerStateError("OWNER_STATE_REUPGRADE_REQUIRED")


def _activate(root, domain, *, workspace=None):
    with _owner(root) as owner, ExitStack() as locks:
        ticket = _admit(owner)
        if workspace is not None and (not ticket or not ticket.published or ticket.epoch.count(":") != 3):
            raise OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
        before = Result("idle")
        if ticket and ticket.epoch.count(":") == 3:
            with _state(owner, ticket) as (db, empty):
                if not empty:
                    before = _status(db, domain, ticket)
                export_present = not empty and db.execute(
                    "SELECT 1 FROM meta WHERE state IN ('exporting','exported') LIMIT 1").fetchone()
            if not empty and not ticket.published:
                _publish(owner, ticket)
                ticket = _Ticket(ticket.epoch, True)
            if export_present:
                _require_reupgrade(owner, ticket)
            if before.state == "exported" and domain.whole_file_after_export:
                # 原代写者尚可沿文件写。先验原名，再非阻塞拿原锁，贯穿快照、提交及复核。
                # 迟到的前台写者在锁内重查路由，已提交则只走新库。
                name = domain.sources[0].pattern
                _legacy_source(root, name)
                if inspect_file_snapshot_beneath(root, tuple(name.split("/")), require_dir_fd=True) is None:
                    return Result("OWNER_STATE_EXPORT_SOURCE_INCOMPLETE", before.rev)
                try:
                    locks.enter_context(json_io.locked_json_path(root / name, blocking=False,
                                                                 birth_commit=_legacy_lock_birth(root, name)))
                except BlockingIOError:
                    return Result("busy")
                _require_reupgrade(owner, ticket)
        try:
            snaps = _snapshots(root, domain)
        except OwnerStateError as exc:
            if exc.code == "OWNER_STATE_SOURCE_CHANGED":
                return Result("busy")
            if exc.code == "OWNER_STATE_SOURCE_INVALID":
                return Result("source_invalid", before.rev, retained=before.retained)
            if exc.code == "OWNER_STATE_SOURCE_UNVERIFIED":
                return Result("source_unverified", before.rev, retained=before.retained)
            raise
        if not snaps and not before.rev and workspace is None:
            return before
        if not ticket or not ticket.published:
            ticket = _admit(owner, create=True)
        with _state(owner, ticket, write=True) as (db, empty):
            if empty:
                _init(db, ticket.epoch)
            else:
                # 只在既有维护事务补结构，不让 K1a 的前台 CAS 等待建表。
                _install_file_row_step(db)
            current = _status(db, domain, ticket)
            if db.execute("SELECT 1 FROM meta WHERE state='exporting' LIMIT 1").fetchone():
                raise OwnerStateError("OWNER_STATE_EXPORT_PENDING")
            if current.rev != before.rev:
                result = current if workspace is None else Result("busy")
            else:
                result = _apply(db, domain, ticket, current, snaps, workspace=workspace)
        _publish(owner, ticket)
        if not result.changed:
            return result
        return _confirm(owner, domain, _Ticket(ticket.epoch, True), result, snaps)


def read_snapshot(root: Path, domain: Domain) -> tuple[int, tuple[Row, ...], str]:
    """同一只读快照返回 CAS 前像；缺见证、待差量、正在回导都不是空数据。"""
    with _owner(root) as owner:
        ticket = _read_ticket(owner) if owner.runtime_id else None
        if not ticket or not ticket.published:
            raise OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
        with readonly_sqlite_connection(owner.path, stable_wal_snapshot=True, require_private_directory=False) as db:
            db.execute("BEGIN")
            if db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone() != (ticket.epoch,):
                raise OwnerStateError(_MISSING)
            current = _status(db, domain, ticket)
            if current.state != "imported" or not current.rev:
                raise OwnerStateError("OWNER_STATE_DELTA_PENDING")
            rows = _read_all(db, domain)
            owner.check()
            owner.state_file(ticket)
            return current.rev, rows, ticket.epoch


def _image_receipt(db, domain, before):
    # 只承接仍绑在同一旧件上的完整前像。没有连续凭据时，正常写行也不能替退源补签。
    receipt = db.execute("""SELECT r.source_sha,r.merged_digest FROM unversioned_receipts r
        JOIN domain_sources s ON s.domain=r.domain AND s.sha256=r.source_sha
        WHERE s.domain=? AND s.source=? AND s.phase IN ('retained','retiring')""",
        (domain.name, domain.sources[0].pattern)).fetchone()
    if receipt and _read_all(db, domain) == before and canonical_digest(before)[1] == receipt[1]:
        return receipt
    return None


def write_rows(root: Path, domain: Domain, rows: Iterable[Row], *, expected_rev: int, ready: bool = False,
               removed: Iterable[str] = (), expected_epoch: str | None = None,
               images: tuple[tuple[Row, ...], tuple[Row, ...]] | None = None) -> int:
    """已确认域的短事务 CAS，不创建文件、不碰旧源。"""
    if ready is not True:
        raise OwnerStateError("OWNER_STATE_FENCED")
    if domain.name == LOCAL_STORE_SHORT_BODY.name:
        raise OwnerStateError("LOCAL_STORE_ACTIVATION_REQUIRED")
    batch = _checked_rows(rows)
    deletes = tuple(islice(removed, _OWNER_STATE_MAX_ROWS + 1))
    if deletes and (domain.unversioned_delta is None or len(deletes) > _OWNER_STATE_MAX_ROWS):
        raise OwnerStateError("OWNER_STATE_INVALID_PATCH")
    with _owner(root) as owner:
        ticket = _admit(owner)
        if not ticket or not ticket.published:
            raise OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
        if expected_epoch is not None and expected_epoch != ticket.epoch:
            raise OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
        # 只有已被读路由确认的热域才需要续暖。直接写冷域不能替代下一次精确读或遮蔽忙态。
        hint = _MOVED.get(_observe_moved(owner.path.parent)) if os.name == "posix" else None
        warm = hint and hint[0] == ticket.epoch and (domain.name, domain.layout_version) in hint[1]
        with _state(owner, ticket, write=True) as (db, _):
            current = _status(db, domain, ticket)
            if not current.rev or type(expected_rev) is not int or current.rev != expected_rev:
                raise OwnerStateError("OWNER_STATE_REV_CONFLICT")
            if current.state != "imported":
                raise OwnerStateError("OWNER_STATE_DELTA_PENDING")
            receipt = None
            if (current.retained and domain.unversioned_delta is not None and expected_epoch is not None
                    and images is not None and (batch or deletes)):
                receipt = _image_receipt(db, domain, images[0])
            changed = (_patch(db, domain, batch, deletes) if domain.unversioned_delta is not None
                       else _merge(db, domain, batch, delta=False))
            if not changed:
                return current.rev
            if receipt:
                # 仅在短暂的导入至退源窗口内核对整幅业务后像，与补丁及域修订同事务提交。
                if _read_all(db, domain) != images[1]:
                    raise OwnerStateError("OWNER_STATE_ROW_MISMATCH")
                if db.execute("""UPDATE unversioned_receipts SET merged_digest=?
                        WHERE domain=? AND source_sha=? AND merged_digest=?""",
                        (canonical_digest(images[1])[1], domain.name, *receipt)).rowcount != 1:
                    raise OwnerStateError("OWNER_STATE_REV_CONFLICT")
            _bump(db, domain, current.rev, current.state)
        # 返回写租约后，末连接的检查点可能已改变 ctime。提示只能由新一轮精确读重建。
        if warm:
            _refresh_committed_hint(owner, ticket, domain)
        return current.rev + 1


@dataclass(frozen=True)
class Cursor:
    main_checked: bool = False
    after: tuple[str, str, str] | None = None
    done: bool = False


def advance_slice(owners_dir: Path, domain: Domain | None, *, cursor: Cursor, limit: int, ready: bool = False,
                  discover_page: Callable | None = None, visit: Callable | None = None):
    """复用维护发现页；由维护方保存游标，完成后只由新的脏事件发起下一轮。"""
    if type(limit) is not int or not 1 <= limit <= _OWNER_STATE_MAX_ENTRIES:
        raise ValueError("OWNER_STATE_INVALID_SLICE")
    if cursor.done or ready is not True:
        return cursor, ()
    roots = []
    if not cursor.main_checked:
        main = owners_dir / "local" / "main"
        if os.path.lexists(main):
            roots.append(main)
    following = Cursor(main_checked=True)
    if len(roots) < limit:
        # 发现层加载策展、续扫等消费者；普通域读写不应反向装入这些业务。
        if discover_page is None:
            from ..owner_wake_discovery import discover_owner_home_page

            discover_page = discover_owner_home_page
        page = discover_page(owners_dir, after_cursor=cursor.after, limit=limit - len(roots))
        if page.incomplete:
            raise OwnerStateError("OWNER_STATE_DISCOVERY_INCOMPLETE")
        roots.extend(target.home_dir for target in page.targets)
        following = Cursor(True, page.next_cursor, page.next_cursor is None)
    results = []
    for root in roots:
        with sqlite_owner_lane(root):
            if visit is not None:
                results.append(visit(root, ready=ready))
            elif domain is not None:
                results.append(activate(root, domain, ready=ready))
            else:
                raise ValueError("OWNER_STATE_ENTRY_REQUIRED")
    return following, tuple(results)


def _moved_key(root, directory, runtime, main):
    return (os.getpid(), root, _identity(directory), _identity(runtime), _identity(main), main.st_ctime_ns)


def _observe_moved(root, *, include_missing=False):
    # 这里只提供读路由提示，不授权写入。身份不明时原精确路径决定具体拒绝原因。
    try:
        main = _regular_file_stat(root / _FILE, require_owner=True)
        if main is None:
            if not include_missing:
                return None
        elif not main.st_size or stat.S_IMODE(main.st_mode) != 0o600:
            return None
        directory = root.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o022
                or directory.st_uid != os.geteuid()):
            return None
        runtime = _regular_file_stat(runtime_db_path(root), require_owner=True)
        if runtime and runtime.st_size and not runtime.st_mode & 0o022:
            if main is None:
                # 缺库和无权查看不能共用 None。仅给一步内的读路由，绝不作为已迁移提示。
                return os.getpid(), root, _identity(directory), _identity(runtime), None, None
            return _moved_key(root, directory, runtime, main)
    except (OSError, ValueError):
        return None
    return None


def _remember_moved(key, epoch, item):
    # 并发更新至多丢一个热项；不可变值不在读者手里变化，也不拼接不同 epoch。
    old = _MOVED.get(key)
    domains = old[1] if old and old[0] == epoch else frozenset()
    if len(_MOVED) >= _MOVED_CACHE_MAX_ENTRIES:
        _MOVED.clear()
    _MOVED[key] = epoch, domains | {item}
    if len(_MOVED) > _MOVED_CACHE_MAX_ENTRIES:
        _MOVED.clear()


def _refresh_committed_hint(owner, ticket, domain):
    """只为刚提交的域重建正提示，不能沿旧键平移，也不能让提示失败触发重复提交。"""
    if os.name != "posix":
        return
    root = owner.path.parent
    item = domain.name, domain.layout_version
    try:
        owner.check()
        info = owner.state_file(ticket)
        key = _observe_moved(root)
        if not key or key[2:5] != (_identity(os.fstat(owner.parent_fd)), owner.runtime_id, _identity(info)):
            raise _ReadBusy()
        hit = _MOVED.get(key)
        if hit and hit[0] == ticket.epoch and item in hit[1]:
            return
        if _moved_epoch(root, domain) != ticket.epoch or _observe_moved(root) != key:
            raise _ReadBusy()
        _remember_moved(key, ticket.epoch, item)
    except Exception as exc:
        # 数据已提交。保留故障类别，后续读照常从见证开始，绝不回落到旧件。
        _LOG.warning("OWNER_STATE_HINT_DEFERRED domain=%s reason=%s", domain.name, type(exc).__name__)


def invalidate_routes(root: Path) -> None:
    _ROUTE_SLOTS.pop(root, None)
    step_looks.forget_records((_route, root))


def domain_moved(owner_root: Path, domain: Domain) -> bool | Refusal:
    """仅一步内共用读见证，跨步只保留已迁正提示。写者取得原旁锁后必须用 domain_moved_exact。"""
    try:
        return _route(owner_root, domain)
    except (AccessDenied, PermissionError, ProjectionReadUnavailableError) as exc:
        return Refusal(_denial(exc))


def _route(owner_root, domain):
    root = owner_root if isinstance(owner_root, Path) else Path(owner_root)
    share = step_looks.in_step()
    key = (_observe_moved(root, include_missing=share)
           if os.name == "posix" and root.is_absolute() and ".." not in root.parts else None)
    item = domain.name, domain.layout_version
    hit = _MOVED.get(key)
    if hit and item in hit[1]:
        return True
    if share and key is not None:
        witness = step_looks.known_record((_route, root), key)
        if witness is not None:
            ticket, rows = witness
            row = rows.get(domain.name)
            # 已导回还要核对令牌是否消费，始终走完整现读。
            if row is None or row[2] != "exported":
                # 共用的是迁移元数据，日志旁件的权限仍按本次读口检查。
                _runtime_info(root)
                _verify_sidefiles(root / _FILE)
                moved = _movement(ticket, domain, row)
                if not moved and domain.unversioned_delta is not None:
                    _legacy_source(root, domain.sources[0].pattern)
                return moved
        epoch = _moved_epoch(root, domain, step_key=key)
    else:
        epoch = _moved_epoch(root, domain)
    if epoch is None and domain.unversioned_delta is not None:
        _legacy_source(root, domain.sources[0].pattern)
    # 必须等两个读租约都正常返回，再核对同一文件、同户身份及检查点版本。
    if epoch and key is not None and key == _observe_moved(root):
        _remember_moved(key, epoch, item)
    return epoch is not None


def domain_moved_exact(owner_root: Path, domain: Domain) -> bool:
    """写者持既有旁锁重读，既不使用也不填充读路由缓存。"""
    return _moved_epoch(owner_root, domain) is not None


def _movement(ticket, domain, row):
    if row is None:
        return False
    if (row[:2] != (domain.layout_version, ticket.epoch) or row[3] < 1
            or row[2] not in ("imported", "delta_pending", "exported")):
        raise OwnerStateError("OWNER_STATE_LAYOUT_OR_EPOCH_MISMATCH")
    return row[2] != "exported"


def _movement_rows(owner, domain, share):
    if not owner.runtime_id:
        if owner.state_file() is not None:
            raise OwnerStateError("OWNER_STATE_WITNESS_DB_MISSING")
        return None, {}, True
    ticket = _read_ticket(owner)
    if ticket is None:
        return None, {}, True
    if not ticket.published:
        raise OwnerStateError("OWNER_STATE_NOT_CONFIRMED")
    with readonly_sqlite_connection(owner.path, stable_wal_snapshot=True, require_private_directory=False) as db:
        # 每域只有一行元数据，沿用清点上限。遇到超额库只问当前主键，不把截断的集合当成完整依据。
        sql = "SELECT h.epoch,m.domain,m.layout_version,m.epoch,m.state,m.rev FROM owner_header h LEFT JOIN meta m ON "
        rows = db.execute(sql + "1 WHERE h.id=1 LIMIT ?", (_OWNER_STATE_MAX_ENTRIES + 1,)).fetchall() if share else ()
        whole = share and len(rows) <= _OWNER_STATE_MAX_ENTRIES
        if not whole:
            rows = db.execute(sql + "m.domain=? WHERE h.id=1", (domain.name,)).fetchall()
        owner.check()
        owner.state_file(ticket)
        if not rows or rows[0][0] != ticket.epoch:
            raise OwnerStateError(_MISSING)
        return ticket, {row[1]: row[2:] for row in rows}, whole


def _moved_epoch(owner_root, domain, *, step_key=None):
    with _owner(owner_root) as owner:
        ticket, rows, whole = _movement_rows(owner, domain, step_key is not None)
        row = rows.get(domain.name)
        moved = _movement(ticket, domain, row)
        if step_key is not None and whole:
            # 只挂在读取前的身份上。期间换库或新建状态库，下一问的键必不同。
            step_looks.remember_record((_route, owner.path.parent), step_key, (ticket, rows))
        if moved or row is None:
            return ticket.epoch if moved else None
        # exported 早于换库和全户复核。令牌未消费时绝不把它读成旧件写许可。
        repo = RuntimeRepository(runtime_db_path(owner_root), read_only=True, existing_only=True)
        with repo._runtime_connection() as db:
            owner.check()
            # 还原旧代和消费令牌是同一事务。再次升代后，整文件仍是唯一事实，
            # 直到该域在原写锁内提交 imported；其他域仍要求已降代。
            if (_ticket(db, owner) != ticket
                    or db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()
                    or (storage_headers(db)[1] and not domain.whole_file_after_export)):
                raise OwnerStateError("OWNER_STATE_EXPORT_PENDING")
            owner.check()
        return None


@dataclass(frozen=True)
class RetireProof:
    """由已封口的域给出，不从目录自动生成。重入沿用原意图，新版只证明原名再次发布。

    仅用于独占的平台状态；所有写者、已开句柄和清理者都须服从同一旁锁。
    parents 为从户根到源父目录的物理身份链；stamp 为最后一次合法发布的完整凭据。
    """
    root: Path
    domain: str
    layout_version: int
    epoch: str
    source: str
    parents: tuple[tuple[int, int], ...]
    stamp: tuple[int, int, int, int, str]
    sidecar: tuple[int, int, int, int]
    # 仅供尚未提交意图的新票收窄授权。原源绑定与崩溃恢复格式不变。
    image_rev: int | None = None

    def binding(self):
        return json.dumps([str(self.root), self.domain, self.layout_version, self.epoch,
                           self.source, self.parents, self.stamp, self.sidecar], separators=(",", ":"))


@dataclass(frozen=True)
class RetireResult:
    state: str
    removed: int = 0


def _private_leaf(fd, leaf):
    try:
        info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or info.st_mode & 0o022):
        raise OwnerStateError("RETIRE_UNSAFE_LEAF")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _rename_aside(fd, source, aside):
    # 普通 rename 会覆盖同名文件；没有原子排他改名的平台只保留，不降级。
    import ctypes
    import sys

    api, flag = {"darwin": ("renameatx_np", 4), "linux": ("renameat2", 1)}.get(sys.platform, ("", 0))
    rename = getattr(ctypes.CDLL(None, use_errno=True), api, None) if api else None
    if rename is None:
        raise OwnerStateError("RETIRE_EXCLUSIVE_RENAME_UNAVAILABLE")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(fd, os.fsencode(source), fd, os.fsencode(aside), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    os.fsync(fd)


class _AsideMismatch(OwnerStateError):
    def __init__(self, physical):
        super().__init__("RETIRE_ASIDE_UNVERIFIED")
        self.physical = physical


def _held_aside(fd, aside, domain, proof, observed):
    # 只对复核一致的差异分型；相同 inode 不能证明改写者，也不授予解析或清理权。
    if _private_leaf(fd, aside) != observed:
        return RetireResult("RETIRE_ASIDE_UNVERIFIED")
    if observed[:2] != proof.stamp[:2]:
        return RetireResult("RETIRE_ASIDE_FOREIGN")
    if domain.unversioned_delta is not None:
        return RetireResult("RETIRE_ASIDE_UNVERSIONED")
    # 固定 JSON 源不可能为空；非空不能凭长度判断格式。
    if observed[2] == 0:
        return RetireResult("RETIRE_ASIDE_INVALID")
    return RetireResult("RETIRE_ASIDE_UNVERIFIED")


def _retire_snapshot(proof, leaf, *, staged=False):
    parts = (*proof.source.split("/")[:-1], leaf)
    snap = read_bytes_snapshot_beneath(proof.root, parts, require_dir_fd=True, max_bytes=_OWNER_STATE_MAX_BYTES)
    if snap is None:
        raise OwnerStateError("RETIRE_SOURCE_MISSING")
    if snap.parents != proof.parents:
        raise OwnerStateError("RETIRE_PARENT_CHANGED")
    stamp = _stamp(snap.stat, snap.content)
    if stamp != proof.stamp:
        if staged:
            raise _AsideMismatch(stamp[:4])
        return None
    return snap.content


def _retire_record(db, domain, ticket, proof, *, resume=False):
    status = _status(db, domain, ticket)
    if status.state != "imported" or status.rev < 1:
        raise OwnerStateError("RETIRE_NOT_IMPORTED")
    record = db.execute("""SELECT dev,ino,size,mtime_ns,sha256,row_count,digest,phase FROM domain_sources
        WHERE domain=? AND source=?""", (domain.name, proof.source)).fetchone()
    if not record or record[-1] not in ("retained", "retiring", "verified", "retired"):
        raise OwnerStateError("RETIRE_MANIFEST_MISSING")
    # 同名的归属不随阶段消失；inode 却能在退源后立即复用。先判同名，再核所有同号候选。
    matches = db.execute("""SELECT source=? COLLATE NOCASE AS same_name,source,dev,ino
        FROM domain_sources WHERE domain<>? AND (source=? COLLATE NOCASE OR
            (phase<>'retired' AND ((dev=? AND ino=?) OR (dev=? AND ino=?))))
        ORDER BY same_name DESC""", (proof.source, domain.name, proof.source, *proof.stamp[:2], *record[:2]))
    for same_name, source, dev, ino in matches:
        if same_name:
            raise OwnerStateError("RETIRE_SHARED_SOURCE")
        if not isinstance(source, str) or "\\" in source or "\x00" in source:
            raise OwnerStateError("OWNER_STATE_SOURCE_UNVERIFIED")
        parts = tuple(source.split("/"))
        if any(part in ("", ".", "..") for part in parts):
            raise OwnerStateError("OWNER_STATE_SOURCE_UNVERIFIED")
        # 只有已核父目录下本次查的名字确实缺失才可忽略。重开已见目录失败不能当成缺失。
        parents = [proof.parents[0]]
        for depth, part in enumerate(parts):
            fd = open_directory_beneath(proof.root, parts[:depth], require_dir_fd=True,
                                        expected_identities=tuple(parents))
            try:
                _legacy_mode(os.fstat(fd))
                try:
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError as exc:
                    if exc.errno != errno.ENOENT or exc.filename != part:
                        raise
                    break
            finally:
                os.close(fd)
            if depth + 1 < len(parts):
                if not stat.S_ISDIR(info.st_mode):
                    raise OwnerStateError("OWNER_STATE_SOURCE_UNVERIFIED")
                parents.append(_identity(info))
            elif _identity(info) == (dev, ino):
                raise OwnerStateError("RETIRE_SHARED_SOURCE")
            else:
                _private_source(info)
        _legacy_source(proof.root, "/".join(parts[:len(parents)]), parents=tuple(parents), parents_only=True)
    if record[-1] != "retained":
        binding = db.execute("SELECT proof FROM retire_intents WHERE domain=? AND source=?",
                             (domain.name, proof.source)).fetchone()
        # 仅在恢复入口还原原授权，必须与已提交的完整绑定逐字相同。写事务仍只收原授权。
        if resume and record[:5] != proof.stamp:
            proof = replace(proof, stamp=record[:5])
        if record[:5] != proof.stamp or binding != (proof.binding(),):
            raise OwnerStateError("RETIRE_PROOF_CHANGED")
    return status, record, proof


def _prepare_retire(owner, domain, ticket, proof, data):
    # 在旧名仍可用时做完整校验和冲突处理。若写者在导入后正常交付了新版本，
    # 先持久化该版差量和退源意图；绝不让冲突导致原件被挪走。
    rows = _checked_rows(domain.importer(proof.source, data))
    count, digest = canonical_digest(rows)
    if domain.verifier(proof.source, data) != (count, digest):
        raise OwnerStateError("OWNER_STATE_DIGEST_MISMATCH")
    with _state(owner, ticket, write=True) as (db, _):
        status, record, _ = _retire_record(db, domain, ticket, proof)
        if record[-1] not in ("retained", "retiring"):
            raise OwnerStateError("RETIRE_PHASE_CONFLICT")
        if record[:5] != proof.stamp:
            _verify_and_merge(db, domain, _Snapshot(proof.stamp, rows, digest))
            _bump(db, domain, status.rev, "imported")
        elif record[5:7] != (count, digest):
            raise OwnerStateError("OWNER_STATE_DIGEST_MISMATCH")
        if domain.unversioned_delta is not None:
            receipt = db.execute("SELECT source_sha,merged_digest FROM unversioned_receipts WHERE domain=?",
                                 (domain.name,)).fetchone()
            if receipt != (proof.stamp[-1], canonical_digest(_read_all(db, domain))[1]):
                raise OwnerStateError("RETIRE_MERGED_IMAGE_UNVERIFIED")
            if proof.image_rev is not None and status.rev != proof.image_rev:
                raise OwnerStateError("RETIRE_MERGED_IMAGE_CHANGED")
        else:
            for row in rows:
                actual = db.execute(f"SELECT revision,value FROM {domain.name}_rows WHERE key=?", (row.key,)).fetchone()
                if not actual or actual[0] < row.revision or (actual[0] == row.revision and actual[1] != row.value):
                    raise OwnerStateError("OWNER_STATE_ROW_MISMATCH")
        if record[-1] == "retained":
            db.execute("""CREATE TABLE IF NOT EXISTS retire_intents(
                domain TEXT,source TEXT,proof TEXT NOT NULL,PRIMARY KEY(domain,source),
                FOREIGN KEY(domain,source) REFERENCES domain_sources(domain,source)) WITHOUT ROWID""")
            db.execute("""INSERT INTO retire_intents VALUES (?,?,?)
                ON CONFLICT(domain,source) DO UPDATE SET proof=excluded.proof""",
                       (domain.name, proof.source, proof.binding()))
            db.execute("""UPDATE domain_sources SET dev=?,ino=?,size=?,mtime_ns=?,sha256=?,
                row_count=?,digest=?,phase='retiring' WHERE domain=? AND source=?""",
                       (*proof.stamp, count, digest, domain.name, proof.source))


def _retire_step(owner, domain, ticket, proof, previous, phase):
    with _state(owner, ticket, write=True) as (db, _):
        _, record, _ = _retire_record(db, domain, ticket, proof)
        if record[-1] == phase:
            return
        if record[-1] != previous:
            raise OwnerStateError("RETIRE_PHASE_CONFLICT")
        if phase == "retained":
            db.execute("DELETE FROM retire_intents WHERE domain=? AND source=?", (domain.name, proof.source))
        db.execute("UPDATE domain_sources SET phase=? WHERE domain=? AND source=?",
                   (phase, domain.name, proof.source))


@contextmanager
def _existing_sidecar(path, fd, proof, deadline):
    descriptor = None
    lock_path = path.with_name(path.name + ".lock")

    def open_existing(_create):
        # json_io 仍负责两层锁的获取、重试和关闭。退源只能借原件，不能创建或收紧。
        nonlocal descriptor
        if _private_leaf(fd, lock_path.name) != proof.sidecar:
            raise OwnerStateError("RETIRE_SIDECAR_CHANGED")
        descriptor = os.open(lock_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        return descriptor

    def verify():
        if (not json_io._descriptor_matches_lock_path(descriptor, lock_path, directory_fd=fd)
                or _private_leaf(fd, lock_path.name) != proof.sidecar):
            raise OwnerStateError("RETIRE_SIDECAR_CHANGED")

    with json_io.locked_json_path(path, birth_commit=open_existing, blocking=False, deadline_s=deadline):
        verify()
        yield verify


def _unlink_aside(fd, leaf, aside, proof):
    # 重新发布的私有原名及其旁锁归下一轮；只允许清理本意图中已入库且再验相等的暂名。
    original = _private_leaf(fd, leaf)
    _retire_snapshot(proof, aside, staged=True)
    if (original and original[:2] == proof.stamp[:2]) or _private_leaf(fd, aside) != proof.stamp[:4]:
        raise OwnerStateError("RETIRE_NAME_CONFLICT")
    os.unlink(aside, dir_fd=fd)


def _retire_one(owner, domain, ticket, requested, deadline):
    path = requested.root / requested.source
    leaf, lock = path.name, path.name + ".lock"
    aside = f"{leaf}.retiring-{ticket.epoch}"
    with _projection_directory(path, read_only=True, require_private_directory=False) as (fd, verify):
        def check():
            owner.check()
            owner.state_file(ticket)
            verify()
            _legacy_source(requested.root, requested.source, parents=requested.parents)
            if _identity(os.fstat(fd)) != requested.parents[-1]:
                raise OwnerStateError("RETIRE_PARENT_CHANGED")

        check()
        with _state(owner, ticket) as (db, _):
            _, record, proof = _retire_record(db, domain, ticket, requested, resume=True)
            phase = record[-1]
        original, staged = _private_leaf(fd, leaf), _private_leaf(fd, aside)
        missing = original is None and staged is None
        if original is None and proof != requested:
            raise OwnerStateError("RETIRE_PROOF_CHANGED")
        if phase == "retired":
            if staged is not None:
                raise OwnerStateError("RETIRE_ASIDE_UNVERIFIED")
            if proof != requested and _retire_snapshot(requested, leaf) is None:
                raise OwnerStateError("RETIRE_PROOF_CHANGED")
            return RetireResult("retired" if missing else "RETIRE_SOURCE_REAPPEARED")
        if missing and phase == "verified" and _private_leaf(fd, lock) is None:
            os.fsync(fd)
            check()
            _retire_step(owner, domain, ticket, proof, "verified", "retired")
            return RetireResult("retired")
        if missing and phase != "verified":
            raise OwnerStateError("RETIRE_SOURCE_MISSING")
        # 仅剩旁锁时只允许非阻塞获取；有正文时沿用本片绝对截止点。
        with _existing_sidecar(path, fd, proof, None if missing else deadline) as verify_lock:
            check()
            json_io.check_io_deadline(deadline)
            with _state(owner, ticket) as (db, _):
                _, record, proof = _retire_record(db, domain, ticket, requested, resume=True)
                phase = record[-1]
            original, staged = _private_leaf(fd, leaf), _private_leaf(fd, aside)
            if proof != requested and (original is None or _retire_snapshot(requested, leaf) is None):
                raise OwnerStateError("RETIRE_PROOF_CHANGED")

            def changed():
                if phase == "retiring":
                    check()
                    verify_lock()
                    if _private_leaf(fd, aside) is not None or _private_leaf(fd, leaf) is None:
                        raise OwnerStateError("RETIRE_NAME_CONFLICT")
                    _retire_step(owner, domain, ticket, proof, "retiring", "retained")
                return RetireResult("RETIRE_SOURCE_CHANGED")

            has_aside = staged is not None
            if original is not None and not has_aside and phase in ("retained", "retiring"):
                data = _retire_snapshot(proof, leaf)
                if data is None:
                    return changed()
                _prepare_retire(owner, domain, ticket, proof, data)
                phase = "retiring"
                check()
                verify_lock()
                json_io.check_io_deadline(deadline)
                if _private_leaf(fd, leaf) != proof.stamp[:4]:
                    return changed()
                _rename_aside(fd, leaf, aside)
                has_aside = True
            elif not has_aside and phase != "verified":
                raise OwnerStateError("RETIRE_SOURCE_MISSING")
            elif phase not in ("retiring", "verified"):
                raise OwnerStateError("RETIRE_NAME_CONFLICT")
            removed = 0
            if has_aside:
                try:
                    # 复用持锁后已经取得的暂名元数据；明确不符时不再打开正文。
                    if staged is not None and staged != proof.stamp[:4]:
                        raise _AsideMismatch(staged)
                    _retire_snapshot(proof, aside, staged=True)
                    _retire_step(owner, domain, ticket, proof, "retiring", "verified")
                    check()
                    verify_lock()
                    _unlink_aside(fd, leaf, aside, proof)
                except _AsideMismatch as exc:
                    check()
                    verify_lock()
                    return _held_aside(fd, aside, domain, proof, exc.physical)
                removed = 1
            os.fsync(fd)
            check()
            verify_lock()
            if _private_leaf(fd, aside):
                raise OwnerStateError("RETIRE_NAME_CONFLICT")
            if _private_leaf(fd, leaf):
                _retire_step(owner, domain, ticket, proof, "verified", "retired")
                return RetireResult("RETIRE_SOURCE_REAPPEARED", removed)
            os.unlink(lock, dir_fd=fd)
            os.fsync(fd)
            _retire_step(owner, domain, ticket, proof, "verified", "retired")
            return RetireResult("retired", removed + 1)


def retire_source(root: Path, domain: Domain, *, proof: RetireProof | None = None,
                  ready: bool = False, deadline_s: float) -> RetireResult:
    """仅处理一个显式批准的私有叶；没有准入或身份凭据时不推断所有权。

    原名再现或变更后先 activate，再由域按正常发布重给凭据。中断重入首选原授权；
    同一归属链上的新凭据仅可见证原名新版本，不覆盖旧意图。暂名未核实时保留并交域核对。
    """
    if ready is not True:
        return RetireResult("fenced")
    if any(s.writer_lock == "none" for s in domain.sources):
        return RetireResult("RETIRE_LOCKLESS_WRITER")
    if any(s.writer_lock != "json_io" for s in domain.sources):
        return RetireResult("RETIRE_WRITER_UNPROVEN")
    if json_io.fcntl is None or not _fixed_json_sources(domain):
        return RetireResult("RETIRE_UNSUPPORTED_SOURCE")
    if (not proof or proof.root != root or proof.domain != domain.name or proof.layout_version != domain.layout_version
            or not proof.parents or len(proof.parents) != len(proof.source.split("/"))
            or len(proof.sidecar) != 4 or proof.sidecar[2] != 0 or len(proof.stamp) != 5
            or sum(s.pattern == proof.source for s in domain.sources) != 1):
        return RetireResult("RETIRE_PROOF_MISSING")
    if not math.isfinite(deadline_s) or time.monotonic() >= deadline_s:
        return RetireResult("RETIRE_BUDGET_EXHAUSTED")
    try:
        with _owner(root) as owner:
            ticket = _admit(owner)
            if not ticket or not ticket.published:
                return RetireResult("RETIRE_NOT_CONFIRMED")
            if ticket.epoch != proof.epoch or _identity(os.fstat(owner.parent_fd)) != proof.parents[0]:
                return RetireResult("RETIRE_PROOF_CHANGED")
            return _retire_one(owner, domain, ticket, proof, deadline_s)
    except BlockingIOError:
        return RetireResult("RETIRE_LOCK_BUSY")
    except PermissionError:
        return RetireResult("OWNER_STATE_PERMISSION_DENIED")
    except OwnerStateError as exc:
        return RetireResult(exc.code)
    except (OSError, ValueError, sqlite3.Error) as exc:
        code = "RETIRE_RECHECK_REQUIRED" if _activation_interrupted(exc) else "RETIRE_CHECK_UNVERIFIED"
        _LOG.warning("%s domain=%s error=%s", code, domain.name, type(exc).__name__)
        return RetireResult(code)


def retire_slice(domain: Domain, proofs: Iterable[RetireProof], *, limit: int, deadline_s: float,
                 ready: bool = False) -> tuple[RetireResult, ...]:
    """只消费显式待办；调用方按返回数推进游标，忙项单独重排。"""
    if type(limit) is not int or not 1 <= limit <= _OWNER_STATE_MAX_ENTRIES:
        raise ValueError("OWNER_STATE_INVALID_SLICE")
    results = []
    work = iter(proofs)
    while ready is True and len(results) < limit and time.monotonic() < deadline_s:
        proof = next(work, None)
        if proof is None:
            break
        with sqlite_owner_lane(proof.root):
            results.append(retire_source(proof.root, domain, proof=proof, ready=ready, deadline_s=deadline_s))
    return tuple(results)
