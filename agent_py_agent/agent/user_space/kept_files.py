"""由数据库保管的登记小文件通用层。

个人（scope="user"）行存入本人 <P>/runtime.db，连接一律经 RuntimeRepository；
网关（scope="gateway"）行存入 <GW>/gateway_state.sqlite3。
普通表（带 rowid，支持按 rowid 逐页抢救）：
    kept_files(family TEXT, key TEXT, body BLOB, mtime_ns INTEGER, revision INTEGER,
               PRIMARY KEY(family, key))
    kept_families(family TEXT PRIMARY KEY, enabled INTEGER, changes INTEGER)
按类记录启用标记，会写的进程首次碰到未标记类时在单个写事务内完成导入与打标；
只读命令不切换未标记类。跨进程并发读改写通过 revision 乐观比对抛 BlockingIOError。
"""
from __future__ import annotations

import collections
import errno
import json
import logging
import os
import sqlite3
import stat as _stat_mod
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from ..common.nofollow_fs import NoFollowPathError, ensure_private_dir
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, sqlite_error_details
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
from ..runtime_db.recovery_guard import (
    classify_sqlite_operational_error,
    sqlite_attempt_busy_timeout,
)
from ..runtime_errors import DataCorruptionError
from .kept_file_families import (
    FAMILIES,
    KeptDirRef,
    KeptFileFamily,
    KeptFileRef,
    KeptScope,
    db_filename_for_scope,
    families_for_scope,
    resolve_kept_dir_ref,
    resolve_kept_dirs,
    resolve_kept_path,
)

if TYPE_CHECKING:
    from ..runtime_db.recovery_guard import SqliteWakeup
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import RuntimeWriteFence

_LOGGER = logging.getLogger(__name__)
_Answer = TypeVar("_Answer")

# measured: 2026-12-23 3.0s busy timeout absorbs local gateway WAL contention without stalling lanes
_GATEWAY_SQLITE_TIMEOUT_SECONDS = 3.0
# measured: 2026-12-23 2 idle pooled connections per gateway DB avoids handle growth across 45+ threads
_GATEWAY_IDLE_POOL_MAX_COUNT = 2
# measured: 2026-12-23 16 gateway DBs * 2 idle connections <= 32 stays well below 128 per-process sqlite cap
_GATEWAY_IDLE_POOL_MAX_DBS = 16
# measured: 2026-12-23 512 keys per range-scan page stays under 32 KiB per fetch without full-table reads
_LISTING_DEFAULT_PAGE_ROWS = 512

_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS kept_files (
        family TEXT NOT NULL,
        key TEXT NOT NULL,
        body BLOB NOT NULL,
        mtime_ns INTEGER NOT NULL,
        revision INTEGER NOT NULL CHECK(revision > 0),
        pending INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(family, key)
    )""",
    """CREATE TABLE IF NOT EXISTS kept_families (
        family TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL,
        changes INTEGER NOT NULL,
        switched_ns INTEGER NOT NULL DEFAULT 0
    )""",
)

_MTIME_INDEXED_FAMILIES = frozenset(("gateway_request_terminal", "gateway_input_receipt"))
_MTIME_INDEX_WHERE = "family IN ('gateway_request_terminal', 'gateway_input_receipt')"

_PENDING_INDEX_SQL = (
    """CREATE INDEX IF NOT EXISTS idx_kept_files_pending
        ON kept_files(family, key) WHERE pending = 1""",
    """CREATE INDEX IF NOT EXISTS idx_kept_files_quarantined
        ON kept_files(family, key) WHERE pending = 2""",
    f"""CREATE INDEX IF NOT EXISTS idx_kept_files_family_mtime
        ON kept_files(family, mtime_ns, key) WHERE {_MTIME_INDEX_WHERE}""",
)

_GATEWAY_AUX_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS gateway_closeout_intents (
        request_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        body BLOB NOT NULL,
        mtime_ns INTEGER NOT NULL,
        PRIMARY KEY(request_id, attempt_id)
    )""",
    """CREATE TABLE IF NOT EXISTS gateway_inbox_reservations (
        request_id TEXT PRIMARY KEY,
        owner_key TEXT NOT NULL,
        source TEXT NOT NULL,
        created_at REAL NOT NULL,
        bytes INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE INDEX IF NOT EXISTS idx_gateway_inbox_owner
        ON gateway_inbox_reservations(owner_key)""",
    """CREATE TABLE IF NOT EXISTS gateway_inbox_usage (
        owner_key TEXT PRIMARY KEY,
        active_count INTEGER NOT NULL,
        active_bytes INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TRIGGER IF NOT EXISTS trg_gateway_inbox_insert
    AFTER INSERT ON gateway_inbox_reservations
    BEGIN
        INSERT INTO gateway_inbox_usage(owner_key, active_count, active_bytes)
        VALUES (NEW.owner_key, 1, NEW.bytes)
        ON CONFLICT(owner_key) DO UPDATE SET
            active_count = active_count + 1,
            active_bytes = active_bytes + NEW.bytes;
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_gateway_inbox_delete
    AFTER DELETE ON gateway_inbox_reservations
    BEGIN
        UPDATE gateway_inbox_usage
        SET active_count = active_count - 1,
            active_bytes = active_bytes - OLD.bytes
        WHERE owner_key = OLD.owner_key;
        DELETE FROM gateway_inbox_usage
        WHERE owner_key = OLD.owner_key AND active_count <= 0;
    END""",
)


@dataclass(frozen=True, slots=True)
class KeptStat:
    st_size: int
    st_mtime_ns: int
    revision: int
    st_mode: int = 0o100600
    st_dev: int = -3

    @property
    def st_ino(self) -> int:
        return self.revision

    @property
    def st_ctime_ns(self) -> int:
        return self.st_mtime_ns

    @property
    def st_mtime(self) -> float:
        return self.st_mtime_ns / 1_000_000_000

    @property
    def st_ctime(self) -> float:
        return self.st_mtime_ns / 1_000_000_000


@dataclass
class _ReadonlyProbeState:
    root: Path
    scope: KeptScope
    db_path: Path
    deadline: float | None
    stack: ExitStack
    attempted: bool = False
    conn: sqlite3.Connection | None = None
    error: BaseException | None = None
    family_changes: dict[str, int] | None = None
    db_identity: tuple[int, int] = (0, 0)


class _ThreadTxnState(threading.local):
    def __init__(self) -> None:
        self.conns: dict[str, sqlite3.Connection] = {}
        self.txn_depth: dict[str, int] = {}
        self.after_commits: dict[str, list[Callable[[], None]]] = {}
        self.lock_scopes: dict[str, int] = {}
        self.observed_revisions: dict[str, int] = {}
        self.readonly_probes: dict[str, _ReadonlyProbeState] = {}


_LOCAL = _ThreadTxnState()
_IDLE_POOLS: collections.OrderedDict[str, collections.deque[sqlite3.Connection]] = collections.OrderedDict()
_GATEWAY_DB_IDENTITIES: dict[str, tuple[int, int]] = {}
_USER_REPOS: dict[str, RuntimeRepository] = {}
_ENABLED_ROOTS: dict[str, str] = {}
_ENABLED_FAMILIES: set[str] = set()
_GATEWAY_SCHEMA_READY: set[str] = set()  # 本进程已经建好表的网关库；关掉或换了库时去掉
_CHECKED_LEGACY_FAMILIES: set[str] = set()
_CLOSE_HOOKS: list[Callable[[Path | None], None]] = []
_WRITABLE_PROCESS = False
_WRITABLE_SCOPE_OVERRIDE: bool | None = None


def declare_writable_process() -> None:
    """由网关启动或本机直接运行主入口声明本进程允许首次触碰时切换未标记类。"""
    global _WRITABLE_PROCESS
    if _WRITABLE_SCOPE_OVERRIDE is False:
        return
    _WRITABLE_PROCESS = True


def is_writable_process() -> bool:
    return _WRITABLE_PROCESS


@contextmanager
def writable_process_scope(enabled: bool = True) -> Iterator[None]:
    global _WRITABLE_PROCESS, _WRITABLE_SCOPE_OVERRIDE
    previous = _WRITABLE_PROCESS
    prev_override = _WRITABLE_SCOPE_OVERRIDE
    flag = bool(enabled)
    _WRITABLE_PROCESS = flag
    _WRITABLE_SCOPE_OVERRIDE = flag
    try:
        yield
    finally:
        _WRITABLE_PROCESS = previous
        _WRITABLE_SCOPE_OVERRIDE = prev_override


@contextmanager
def locked_path_scope(path: Path) -> Iterator[None]:
    """记录 _locked_json_path 临界区内首次观测到的 revision，退出时清除。不持有数据库事务。"""
    path_key = os.path.abspath(os.fspath(path))
    depth = _LOCAL.lock_scopes.get(path_key, 0)
    _LOCAL.lock_scopes[path_key] = depth + 1
    try:
        yield
    finally:
        if depth <= 0:
            _LOCAL.lock_scopes.pop(path_key, None)
            _LOCAL.observed_revisions.pop(path_key, None)
        else:
            _LOCAL.lock_scopes[path_key] = depth


def _note_observed_revision(path: Path, revision: int) -> None:
    path_key = os.path.abspath(os.fspath(path))
    if path_key in _LOCAL.lock_scopes and path_key not in _LOCAL.observed_revisions:
        _LOCAL.observed_revisions[path_key] = int(revision)


def _advance_observed_revision(path: Path, revision: int) -> None:
    path_key = os.path.abspath(os.fspath(path))
    if path_key in _LOCAL.lock_scopes:
        _LOCAL.observed_revisions[path_key] = int(revision)


def register_close_hook(hook: Callable[[Path | None], None]) -> None:
    if hook not in _CLOSE_HOOKS:
        _CLOSE_HOOKS.append(hook)


def db_path_for_root(root: Path, scope: KeptScope = "gateway") -> Path:
    return Path(root) / db_filename_for_scope(scope)


def _root_cache_key(root: Path, scope: KeptScope) -> str:
    return f"{scope}:{root}"


def _family_cache_key(root: Path, family: KeptFileFamily) -> str:
    return f"{family.scope}:{root}:{family.name}"


def _configure_gateway_connection(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout=3000")
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    if page_count == 0:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    conn.execute("PRAGMA wal_autocheckpoint=1000")


def _adopt_legacy_gateway_meta_in_tx(conn: sqlite3.Connection) -> None:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files_meta' LIMIT 1"
    ).fetchone()
    if has_meta is None:
        return
    row = conn.execute("SELECT value FROM kept_files_meta WHERE key='enabled'").fetchone()
    if row is not None and str(row[0]) == "1":
        for family in families_for_scope("gateway"):
            conn.execute(
                "INSERT OR IGNORE INTO kept_families(family, enabled, changes) VALUES (?, 1, 0)",
                (family.name,),
            )


def _current_wakeup_token() -> SqliteWakeup | None:
    from ..runtime_db import recovery_guard

    return recovery_guard.current_sqlite_wakeup()


def _stat_db_identity(db_path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(db_path)
    except OSError:  # absent: gateway database file not yet created or unlinked
        return None
    return int(info.st_dev), int(info.st_ino)


def _verify_gateway_db_identity(root: Path) -> None:
    """每次外部唤醒核对一次网关库 (dev, ino)；被换库/回退替换时关旧连接并清启用缓存。"""
    db_path = db_path_for_root(root, "gateway")
    db_key = str(db_path)
    if db_key in _LOCAL.conns:
        return
    recorded = _GATEWAY_DB_IDENTITIES.get(db_key)
    if recorded is None:
        return
    wakeup = _current_wakeup_token()
    if wakeup is not None:
        if db_key in wakeup.checked:
            return
        wakeup.checked.add(db_key)
    current = _stat_db_identity(db_path)
    if current != recorded:
        close_connections(root, scope="gateway")


def _ensure_gateway_schema(conn: sqlite3.Connection, db_key: str) -> None:
    if db_key in _GATEWAY_SCHEMA_READY:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _SCHEMA_SQL:
            conn.execute(stmt)
        for stmt in _PENDING_INDEX_SQL:
            conn.execute(stmt)
        for stmt in _GATEWAY_AUX_SCHEMA_SQL:
            conn.execute(stmt)
        _adopt_legacy_gateway_meta_in_tx(conn)
        conn.execute("COMMIT")
        _GATEWAY_SCHEMA_READY.add(db_key)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _create_gateway_connection(db_path: Path, *, initialize: bool) -> sqlite3.Connection:
    if initialize:
        ensure_private_dir(db_path.parent)
    created = initialize and not os.path.lexists(db_path)
    if created:
        _GATEWAY_SCHEMA_READY.discard(str(db_path))
    conn = open_budgeted_sqlite(
        db_path,
        str(db_path),
        timeout=_GATEWAY_SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
        check_same_thread=False,
    )
    try:
        if created and os.name == "posix":
            os.chmod(db_path, 0o600)
        _configure_gateway_connection(conn)
        if initialize:
            _ensure_gateway_schema(conn, str(db_path))
    except BaseException:
        conn.close()
        raise
    ident = _stat_db_identity(db_path)
    if ident is not None:
        db_key = str(db_path)
        _GATEWAY_DB_IDENTITIES[db_key] = ident
        wakeup = _current_wakeup_token()
        if wakeup is not None:
            wakeup.checked.add(db_key)
    return conn


def _checkout_gateway_connection(db_path: Path, *, initialize: bool) -> tuple[sqlite3.Connection, bool]:
    key = str(db_path)
    active = _LOCAL.conns.get(key)
    if active is not None:
        return active, False
    _verify_gateway_db_identity(db_path.parent)
    pool = _IDLE_POOLS.get(key)
    if pool is None:
        return _create_gateway_connection(db_path, initialize=initialize), True
    try:
        conn = pool.pop()
    except IndexError:  # absent: no idle gateway connection currently in pool
        return _create_gateway_connection(db_path, initialize=initialize), True
    if initialize:
        try:
            _ensure_gateway_schema(conn, key)
        except BaseException:
            conn.close()
            raise
    return conn, True


def _release_gateway_connection(db_key: str, conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.close()
        return
    pool = _IDLE_POOLS.get(db_key)
    if pool is None:
        while len(_IDLE_POOLS) >= _GATEWAY_IDLE_POOL_MAX_DBS:
            try:
                _, evicted_pool = _IDLE_POOLS.popitem(last=False)
            except KeyError:  # absent: another thread drained the idle pool concurrently
                break
            _drain_pool(evicted_pool)
        pool = _IDLE_POOLS.setdefault(db_key, collections.deque())
    if len(pool) < _GATEWAY_IDLE_POOL_MAX_COUNT:
        pool.append(conn)
    else:
        conn.close()


@contextmanager
def _borrow_gateway_connection(db_path: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    conn, owned = _checkout_gateway_connection(db_path, initialize=initialize)
    try:
        yield conn
    finally:
        if owned:
            _release_gateway_connection(str(db_path), conn)


def _user_repo(root: Path, *, writable: bool) -> RuntimeRepository:
    from ..runtime_db.repository import RuntimeRepository

    db_path = db_path_for_root(root, "user")
    if not writable:
        return RuntimeRepository(db_path, read_only=True, existing_only=True)
    key = str(db_path)
    repo = _USER_REPOS.get(key)
    if repo is None:
        repo = RuntimeRepository(db_path)
        _USER_REPOS[key] = repo
    return repo


def _open_readonly_probe_conn(probe: _ReadonlyProbeState) -> sqlite3.Connection | None:
    if probe.attempted:
        if probe.error is not None:
            raise probe.error
        return probe.conn
    probe.attempted = True
    try:
        info = os.lstat(probe.db_path)
    except FileNotFoundError:  # absent: cold owner has no runtime.db on disk yet
        return None
    except OSError as exc:
        probe.error = exc
        raise
    if not stat_is_regular(info) or info.st_nlink != 1:
        err = ValueError(f"non-regular sqlite database file: {probe.db_path}")
        probe.error = err
        raise err
    probe.db_identity = (int(info.st_dev), int(info.st_ino))
    try:
        if probe.scope == "gateway":
            probe.conn = probe.stack.enter_context(_borrow_gateway_connection(probe.db_path, initialize=False))
        else:
            repo = _user_repo(probe.root, writable=False)
            probe.conn = probe.stack.enter_context(repo._runtime_connection(deadline=probe.deadline))
    except BaseException as exc:
        probe.error = exc
        raise
    return probe.conn


def _probe_family_changes_map(probe: _ReadonlyProbeState) -> dict[str, int]:
    if probe.family_changes is not None:
        return probe.family_changes
    conn = _open_readonly_probe_conn(probe)
    if conn is None:
        probe.family_changes = {}
        return probe.family_changes
    changes: dict[str, int] = {}
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
    ).fetchone()
    if has_table is not None:
        for name, cnt in conn.execute("SELECT family, changes FROM kept_families WHERE enabled=1").fetchall():
            changes[str(name)] = int(cnt)
    probe.family_changes = changes
    return changes


@contextmanager
def readonly_probe_scope(
    root: Path,
    *,
    scope: KeptScope = "user",
    deadline: float | None = None,
) -> Iterator[Callable[[], sqlite3.Connection | None]]:
    """冷用户/只读探针作用域：不切换未标记类、不常驻句柄，同一作用域至多只读打开库一次、退出即关。"""
    resolved_root = Path(root)
    db_path = db_path_for_root(resolved_root, scope)
    db_key = str(db_path)
    existing_probe = _LOCAL.readonly_probes.get(db_key)
    if existing_probe is not None:
        yield lambda: _open_readonly_probe_conn(existing_probe)
        return
    if db_key in _LOCAL.conns:
        yield lambda: _LOCAL.conns.get(db_key)
        return
    stack = ExitStack()
    probe = _ReadonlyProbeState(
        root=resolved_root,
        scope=scope,
        db_path=db_path,
        deadline=deadline,
        stack=stack,
    )
    _LOCAL.readonly_probes[db_key] = probe
    try:
        yield lambda: _open_readonly_probe_conn(probe)
    finally:
        _LOCAL.readonly_probes.pop(db_key, None)
        stack.close()


def current_readonly_probe_connection(
    root: Path,
    *,
    scope: KeptScope = "user",
) -> tuple[bool, sqlite3.Connection | None]:
    """若当前线程正处于该根的 readonly_probe_scope 中，返回 (True, 共享只读连接或None)。"""
    db_key = str(db_path_for_root(Path(root), scope))
    probe = _LOCAL.readonly_probes.get(db_key)
    if probe is None:
        return False, None
    return True, _open_readonly_probe_conn(probe)


def release_readonly_probe(
    root: Path,
    *,
    scope: KeptScope = "user",
) -> None:
    """在同线程即将升级打开可写 RuntimeRepository 前，提前关闭并复位当前只读探针连接。"""
    db_key = str(db_path_for_root(Path(root), scope))
    probe = _LOCAL.readonly_probes.get(db_key)
    if probe is None or not probe.attempted:
        return
    try:
        probe.stack.close()
    finally:
        probe.stack = ExitStack()
        probe.attempted = False
        probe.conn = None
        probe.error = None
        probe.family_changes = None
        probe.db_identity = (0, 0)


@contextmanager
def _borrow_read_connection(
    root: Path,
    scope: KeptScope,
    *,
    writable_hint: bool | None = None,
) -> Iterator[sqlite3.Connection]:
    db_path = db_path_for_root(root, scope)
    db_key = str(db_path)
    active = _LOCAL.conns.get(db_key)
    if active is not None:
        yield active
        return
    probe = _LOCAL.readonly_probes.get(db_key)
    if probe is not None:
        conn = _open_readonly_probe_conn(probe)
        if conn is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(db_path))
        yield conn
        return
    if scope == "gateway":
        with _borrow_gateway_connection(db_path, initialize=False) as conn:
            yield conn
        return
    writable = _WRITABLE_PROCESS if writable_hint is None else writable_hint
    if not writable and db_key not in _USER_REPOS:
        with _user_repo(root, writable=False)._runtime_connection() as conn:
            yield conn
        return
    repo = _user_repo(root, writable=True)
    with repo._kept_read_connection() as conn:
        yield conn


@contextmanager
def read_connection(
    root: Path,
    *,
    scope: KeptScope = "gateway",
) -> Iterator[sqlite3.Connection]:
    with _borrow_read_connection(root, scope) as conn:
        yield conn


def peek(root: Path, question: Callable[[sqlite3.Connection], _Answer], *, scope: KeptScope = "user") -> _Answer:
    """只看一眼就走：能只读打开就只读，不给冷用户留连接和日志文件。"""
    try:
        with _borrow_read_connection(root, scope, writable_hint=False) as conn:
            return question(conn)
    except (ProjectionReadUnavailableError, sqlite3.OperationalError) as exc:
        # keep: 别的进程正在开或关这个库，独占约 2 毫秒，不等人的只读看不成；会写的进程走平常的连接再问一次
        busy = isinstance(exc, ProjectionReadUnavailableError) or classify_sqlite_operational_error(exc) == "bounded_backoff"
        if not (busy and _WRITABLE_PROCESS):
            raise
    with _borrow_read_connection(root, scope, writable_hint=True) as conn:
        return question(conn)


def _drain_pool(pool: collections.deque[sqlite3.Connection]) -> None:
    while pool:
        try:
            conn = pool.pop()
        except IndexError:  # absent: the last idle connection was borrowed at the same moment
            return
        conn.close()


def close_connections(root: Path | None = None, *, scope: KeptScope | None = None) -> None:
    """关闭空闲池与当前线程持有的数据库连接；指定 root 时同时清理该根的内存启用缓存。"""
    if root is None:
        for db_key in [key for key in _LOCAL.conns if key.endswith(db_filename_for_scope("gateway"))]:
            _LOCAL.conns.pop(db_key).close()
            _LOCAL.txn_depth.pop(db_key, None)
        for db_key in list(_IDLE_POOLS):
            _drain_pool(_IDLE_POOLS.pop(db_key, collections.deque()))
        _GATEWAY_DB_IDENTITIES.clear()
        _USER_REPOS.clear()
        _ENABLED_ROOTS.clear()
        _ENABLED_FAMILIES.clear()
        _GATEWAY_SCHEMA_READY.clear()
        _CHECKED_LEGACY_FAMILIES.clear()
        for hook in tuple(_CLOSE_HOOKS):
            hook(None)
        return
    scopes: tuple[KeptScope, ...] = (scope,) if scope is not None else ("gateway", "user")
    for item_scope in scopes:
        db_key = str(db_path_for_root(root, item_scope))
        if item_scope == "gateway" and db_key in _LOCAL.conns:
            _LOCAL.conns.pop(db_key).close()
            _LOCAL.txn_depth.pop(db_key, None)
        pool = _IDLE_POOLS.pop(db_key, None)
        _GATEWAY_SCHEMA_READY.discard(db_key)
        if pool is not None:
            _drain_pool(pool)
        _GATEWAY_DB_IDENTITIES.pop(db_key, None)
        _USER_REPOS.pop(db_key, None)
        cache_key = _root_cache_key(root, item_scope)
        _ENABLED_ROOTS.pop(cache_key, None)
        prefix = f"{item_scope}:{root}:"
        for fkey in [k for k in _ENABLED_FAMILIES if k.startswith(prefix)]:
            _ENABLED_FAMILIES.discard(fkey)
        for fkey in [k for k in _CHECKED_LEGACY_FAMILIES if k.startswith(prefix)]:
            _CHECKED_LEGACY_FAMILIES.discard(fkey)
        if item_scope == "gateway":
            for hook in tuple(_CLOSE_HOOKS):
                hook(root)


def _query_family_enabled_in_db(conn: sqlite3.Connection, family_name: str, scope: KeptScope) -> bool:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
    ).fetchone()
    if has_table is not None:
        row = conn.execute(
            "SELECT enabled FROM kept_families WHERE family=?",
            (family_name,),
        ).fetchone()
        if row is not None and int(row[0]) == 1:
            return True
    if scope == "gateway":
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files_meta' LIMIT 1"
        ).fetchone()
        if has_meta is not None:
            meta_row = conn.execute(
                "SELECT value FROM kept_files_meta WHERE key='enabled'"
            ).fetchone()
            if meta_row is not None and str(meta_row[0]) == "1":
                return True
    return False


def _note_marked_families(conn: sqlite3.Connection, root: Path, scope: KeptScope) -> None:
    """标记只增不减：一次读出这个根已启用的全部类，别的类首次用到时不再各开一次库。"""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1").fetchone() is None:
        return
    for (name,) in conn.execute("SELECT family FROM kept_families WHERE enabled=1").fetchall():
        _ENABLED_FAMILIES.add(f"{scope}:{root}:{name}")


def is_name_marked(root: Path, name: str, *, scope: KeptScope = "user") -> bool:
    """某个类名是否已打标；缓存里没有时一次读出这个根全部已启用的类。"""
    key = f"{scope}:{root}:{name}"
    if key in _ENABLED_FAMILIES:
        return True
    db_path = db_path_for_root(root, scope)
    opened = open_transaction(db_path)
    if opened is not None:
        # 本线程正开着写事务：看到的标记可能还没提交，回滚就不算数，不记进缓存。
        return _query_family_enabled_in_db(opened, name, scope)
    if not os.path.exists(db_path):
        return False
    peek(root, lambda conn: _note_marked_families(conn, root, scope), scope=scope)
    return key in _ENABLED_FAMILIES


def _in_readonly_probe(root: Path, scope: KeptScope) -> _ReadonlyProbeState | None:
    return _LOCAL.readonly_probes.get(str(db_path_for_root(root, scope)))


def is_family_marked(root: Path, family: KeptFileFamily) -> bool:
    """只读判断某类是否已在数据库打标启用，绝不触发切换；同唤醒内命中缓存时 0 次系统调用。"""
    probe = _in_readonly_probe(root, family.scope)
    if probe is not None:
        return family.name in _probe_family_changes_map(probe)
    if family.scope == "gateway":
        _verify_gateway_db_identity(root)
    fam_key = _family_cache_key(root, family)
    if fam_key in _ENABLED_FAMILIES:
        return True
    db_path = db_path_for_root(root, family.scope)
    if not os.path.exists(db_path):
        return False

    def ask(conn: sqlite3.Connection) -> bool:
        found = _query_family_enabled_in_db(conn, family.name, family.scope)
        if found:
            _note_marked_families(conn, root, family.scope)
        return found

    marked = peek(root, ask, scope=family.scope)
    if marked:
        _ENABLED_FAMILIES.add(fam_key)
        _ENABLED_ROOTS[_root_cache_key(root, family.scope)] = str(db_path)
    return marked


def will_use_kept(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    """供 _path_lock_key 在取线程锁前无副作用判定该路径是否走数据库保管（不触发搬迁）。"""
    ref = resolve_kept_path(path, families=families)
    if ref is None:
        return False
    if _WRITABLE_PROCESS:
        return True
    return is_family_marked(ref.root, ref.family)


def is_enabled(root: Path, *, scope: KeptScope = "gateway") -> bool:
    """判断该根是否已有启用标记的类（兼容网关级开关判断）。同唤醒内命中缓存时 0 次系统调用。"""
    if scope == "gateway":
        _verify_gateway_db_identity(root)
    cache_key = _root_cache_key(root, scope)
    if cache_key in _ENABLED_ROOTS:
        return True
    db_path = db_path_for_root(root, scope)
    if not os.path.exists(db_path):
        return False

    def ask(conn: sqlite3.Connection) -> bool:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone()
        if has_table is not None and conn.execute(
            "SELECT 1 FROM kept_families WHERE enabled=1 LIMIT 1"
        ).fetchone() is not None:
            return True
        return scope == "gateway" and _query_family_enabled_in_db(conn, "", "gateway")

    if peek(root, ask, scope=scope):
        _ENABLED_ROOTS[cache_key] = str(db_path)
        return True
    return False


def has_archive(root: Path) -> bool:
    """判断网关根是否存在 archive 归档目录（不做负缓存，避免维护新建 archive 后读路径误判 404）。"""
    return os.path.exists(Path(root) / "archive")


def _ensure_family_active(root: Path, family: KeptFileFamily) -> bool:
    """确保指定类可用：已打标则每进程至多巡检一次回退遗留旧文件；未打标仅在会写的进程中当场切换。"""
    probe = _in_readonly_probe(root, family.scope)
    if probe is not None:
        return family.name in _probe_family_changes_map(probe)
    if family.scope == "gateway":
        _verify_gateway_db_identity(root)
    fam_key = _family_cache_key(root, family)
    if fam_key in _ENABLED_FAMILIES:
        if _WRITABLE_PROCESS and fam_key not in _CHECKED_LEGACY_FAMILIES:
            _reconcile_reappeared_legacy_files(root, family)
        return True
    if is_family_marked(root, family):
        if _WRITABLE_PROCESS and fam_key not in _CHECKED_LEGACY_FAMILIES:
            _reconcile_reappeared_legacy_files(root, family)
        return True
    if not _WRITABLE_PROCESS:
        return False
    switch_family(root, family)
    return True


def active_ref(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptFileRef | None:
    """若 path 属于已启用（或本可写进程当场切换完成）的登记类，返回 KeptFileRef，否则返回 None。"""
    ref = resolve_kept_path(path, families=families)
    if ref is None:
        return None
    if not _ensure_family_active(ref.root, ref.family):
        return None
    return ref


def active_dir(
    directory: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[Path, KeptFileFamily] | None:
    """若 directory 属于已启用（或本可写进程当场切换完成）的登记类目录，返回 (root, family)。"""
    resolved = resolve_kept_dir_ref(directory, families=families)
    if resolved is None:
        return None
    if not _ensure_family_active(resolved.root, resolved.family):
        return None
    return resolved.root, resolved.family


def _require_ref(
    path: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptFileRef:
    ref = resolve_kept_path(path, families=families)
    if ref is None:
        raise ValueError(f"path is not a registered kept file: {path}")
    return ref


# 函数用途: 拿到写权再开始；给了 wait_ms 就最多等这么久，等不到报 BlockingIOError，由调用方留到下一次。
def _begin_write(conn: sqlite3.Connection, db_path: Path, wait_ms: int | None) -> None:
    if wait_ms is None:
        conn.execute("BEGIN IMMEDIATE")
        return
    with sqlite_attempt_busy_timeout(conn, wait_ms):
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
                raise
            raise BlockingIOError(errno.EAGAIN, "another writer holds the database", str(db_path)) from exc


@contextmanager
def transaction(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    durable: bool = True,
    wait_ms: int | None = None,
) -> Iterator[sqlite3.Connection]:
    """合并同一线程内的多次读写为一个事务，嵌套时并入外层；每次写使用 BEGIN IMMEDIATE。

    不能等的调用方传 wait_ms（0 为不等）：别人正在写时报 BlockingIOError；不传就按库的统一设置等。
    """
    db_path = db_path_for_root(root, scope)
    db_key = str(db_path)
    depth = _LOCAL.txn_depth.get(db_key, 0)
    if depth > 0:
        conn = _LOCAL.conns[db_key]
        if not conn.in_transaction:
            _begin_write(conn, db_path, wait_ms)
        _LOCAL.txn_depth[db_key] = depth + 1
        try:
            yield conn
        finally:
            _LOCAL.txn_depth[db_key] = depth
        return

    durability = SQLiteCommitDurability.PRE_EFFECT if durable else SQLiteCommitDurability.POST_EFFECT
    if scope == "gateway":
        conn, _ = _checkout_gateway_connection(db_path, initialize=True)
        try:
            conn.execute(f"PRAGMA synchronous={durability.value}")
            _begin_write(conn, db_path, wait_ms)
        except BaseException:
            _release_gateway_connection(db_key, conn)
            raise
        _LOCAL.conns[db_key] = conn
        _LOCAL.txn_depth[db_key] = 1
        _LOCAL.after_commits[db_key] = []
        try:
            yield conn
        except BaseException:
            _LOCAL.txn_depth.pop(db_key, None)
            _LOCAL.conns.pop(db_key, None)
            _LOCAL.after_commits.pop(db_key, None)
            broken = False
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:  # keep: rollback failure retires broken connection without masking original error
                broken = True
            finally:
                if broken or conn.in_transaction:
                    conn.close()
                else:
                    _release_gateway_connection(db_key, conn)
            raise
        else:
            _LOCAL.txn_depth.pop(db_key, None)
            _LOCAL.conns.pop(db_key, None)
            callbacks = _LOCAL.after_commits.pop(db_key, [])
            broken = False
            try:
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                broken = True
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:  # keep: rollback failure retires broken connection without masking commit error
                    broken = True
                raise
            finally:
                if broken or conn.in_transaction:
                    conn.close()
                else:
                    _release_gateway_connection(db_key, conn)
            for callback in callbacks:
                callback()
        return

    with sqlite_commit_durability(durability), _user_repo(root, writable=True).transaction() as conn:
        _begin_write(conn, db_path, wait_ms)
        yield conn


@contextmanager
def one_commit(root: Path, *, scope: KeptScope = "gateway", durable: bool = True) -> Iterator[None]:
    """同一步里的多次写合成一笔提交，要么都在，要么都不在；这个根还是旧文件布局时逐件写。"""
    if not is_enabled(root, scope=scope):
        yield
        return
    with transaction(root, scope=scope, durable=durable):
        yield


# 函数用途: 返回本线程正在这个库上开着的写事务连接；没有则返回 None。
def open_transaction(db_path: Path) -> sqlite3.Connection | None:
    return _LOCAL.conns.get(os.path.abspath(db_path))


# LLM: 网关库的写事务开着时，别的写者（别的线程、别的进程）都进不来，这条记录已经归本线程独占。
#   这时再等它的线程锁，会和“先拿锁、再等写库”的写者互等；先拿了锁的那位随后写入时版本已变，收到 BlockingIOError，按锁忙处理。
# 函数用途: 判断本线程是否正开着这条网关记录所在库的写事务，是就不必再取这条记录的锁。
def owns_gateway_write(path: Path) -> bool:
    if not _LOCAL.conns:
        return False
    ref = resolve_kept_path(path)
    return (ref is not None and ref.family.scope == "gateway"
            and str(db_path_for_root(ref.root, "gateway")) in _LOCAL.conns)


# LLM: 个人库的写事务不论从账目入口还是小文件入口开，都登记在这里：同一线程里再读写这个库就并进来，不另开连接自己等自己。
#   登记在连接归还之后才摘掉，提交成功才执行 after_commit 排下的事。
# 函数用途: 登记本线程在一个库上新开的写事务，调用方拿到连接后用返回的函数填上。
@contextmanager
def registered_transaction(db_path: Path) -> Iterator[Callable[[RuntimeWriteFence], None]]:
    db_key = os.path.abspath(db_path)
    # 摘登记认当初登记的那个线程，在别的线程收尾也摘得掉。
    conns, depths, after_commits = _LOCAL.conns, _LOCAL.txn_depth, _LOCAL.after_commits

    def register(conn: RuntimeWriteFence) -> None:
        conns[db_key], depths[db_key], after_commits[db_key] = conn, 1, conn.after_commits

    try:
        yield register
    except BaseException:
        after_commits.pop(db_key, None)
        raise
    finally:
        conns.pop(db_key, None)
        depths.pop(db_key, None)
    for callback in after_commits.pop(db_key, ()):
        callback()


def after_commit(
    root: Path,
    callback: Callable[[], None],
    *,
    scope: KeptScope = "gateway",
) -> None:
    """在当前外层事务提交后执行 callback；若不在事务中则立即执行。"""
    db_key = str(db_path_for_root(root, scope))
    pending = _LOCAL.after_commits.get(db_key)
    if pending is not None:
        pending.append(callback)
    else:
        callback()


def _bump_family_changes_in_tx(conn: sqlite3.Connection, family_name: str, delta: int = 1) -> int:
    row = conn.execute(
        """INSERT INTO kept_families(family, enabled, changes)
           VALUES (?, 1, ?)
           ON CONFLICT(family) DO UPDATE SET
               enabled = 1,
               changes = kept_families.changes + excluded.changes
           RETURNING changes""",
        (family_name, int(delta)),
    ).fetchone()
    return int(row[0])


def _after_gateway_upsert_in_tx(
    conn: sqlite3.Connection,
    family: KeptFileFamily,
    key: str,
    payload: bytes,
) -> None:
    if family.name in ("gateway_request_pending", "gateway_request_processing"):
        from ..gateway_parts.request_ready_index import publish_kept_request_index

        publish_kept_request_index(conn, family.name, key, payload)
    if not family.terminal_marker_settles_canonical:
        return
    from .kept_file_families import _is_terminal_request_pending

    try:
        marker = json.loads(payload)
    except (ValueError, UnicodeDecodeError):  # keep: unreadable proof cannot settle a canonical record
        pending = _is_terminal_request_pending(payload, conn, key)
    else:
        pending = _is_terminal_request_pending(payload, conn, key, published_marker=marker)
    conn.execute("""UPDATE kept_files SET pending=? WHERE family='gateway_request_terminal'
                    AND key=? AND pending!=? AND (pending!=2 OR ?=0)""",
                 (pending, key, pending, pending))


def _mark_family_cached(root: Path, family: KeptFileFamily) -> None:
    _ENABLED_FAMILIES.add(_family_cache_key(root, family))
    _ENABLED_ROOTS[_root_cache_key(root, family.scope)] = str(db_path_for_root(root, family.scope))


def read(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bytes:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT body, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    _note_observed_revision(path, int(row[1]))
    return bytes(row[0])


def read_with_stat(
    path: Path,
    *,
    tail_bytes: int | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[bytes, KeptStat] | None:
    """在同一行快照读取正文（或指定字节数的末段）以及整条记录的大小、时间和版本。"""
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    if tail_bytes is None:
        columns, params = "body, mtime_ns, revision", ()
    else:
        columns, params = "substr(body, -?, ?), mtime_ns, revision, length(body)", (tail_bytes, tail_bytes)
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            f"SELECT {columns} FROM kept_files WHERE family=? AND key=?",
            (*params, ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        return None
    body = bytes(row[0])
    rev = int(row[2])
    _note_observed_revision(path, rev)
    size = len(body) if tail_bytes is None else int(row[3])
    return body, KeptStat(st_size=size, st_mtime_ns=int(row[1]), revision=rev)


def read_slice(
    path: Path,
    offset: int,
    max_bytes: int,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[bytes, int]:
    """按字节偏移和长度上限读取大正文切片（如已收口的 .chunks.jsonl），避免整段大 BLOB 进内存。"""
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    start = max(0, int(offset))
    limit = max(1, int(max_bytes))
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        size_row = conn.execute(
            "SELECT length(body) FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
        if size_row is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        total_size = int(size_row[0])
        if start > total_size:
            start = 0
        if start == total_size:
            return b"", start
        chunk_row = conn.execute(
            "SELECT substr(body, ?, ?) FROM kept_files WHERE family=? AND key=?",
            (start + 1, limit, ref.family.name, ref.key),
        ).fetchone()
    if chunk_row is None or chunk_row[0] is None:
        return b"", start
    return bytes(chunk_row[0]), start


def write(
    path: Path,
    data: bytes,
    *,
    mtime_ns: int | None = None,
    durable: bool = True,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("kept_files.write requires bytes")
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS and _family_cache_key(ref.root, ref.family) not in _ENABLED_FAMILIES:
        _ensure_family_active(ref.root, ref.family)
    payload = bytes(data)
    stamp = time.time_ns() if mtime_ns is None else int(mtime_ns)
    path_key = os.path.abspath(os.fspath(path))
    expected_rev = _LOCAL.observed_revisions.get(path_key)
    is_gw = ref.family.scope == "gateway"
    with transaction(ref.root, scope=ref.family.scope, durable=durable) as conn:
        pending_val = int(ref.family.is_pending(payload, conn, ref.key)) if is_gw else 0
        next_rev = _bump_family_changes_in_tx(conn, ref.family.name)
        if expected_rev is None:
            if is_gw:
                row = conn.execute(
                    """INSERT INTO kept_files(family, key, body, mtime_ns, revision, pending)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(family, key) DO UPDATE SET
                           body = excluded.body,
                           mtime_ns = excluded.mtime_ns,
                           revision = MAX(kept_files.revision + 1, excluded.revision),
                           pending = excluded.pending
                       RETURNING revision""",
                    (ref.family.name, ref.key, payload, stamp, next_rev, pending_val),
                ).fetchone()
            else:
                row = conn.execute(
                    """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(family, key) DO UPDATE SET
                           body = excluded.body,
                           mtime_ns = excluded.mtime_ns,
                           revision = MAX(kept_files.revision + 1, excluded.revision)
                       RETURNING revision""",
                    (ref.family.name, ref.key, payload, stamp, next_rev),
                ).fetchone()
            new_rev = int(row[0])
        elif expected_rev == 0:
            if is_gw:
                row = conn.execute(
                    """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision, pending)
                       VALUES (?, ?, ?, ?, ?, ?)
                       RETURNING revision""",
                    (ref.family.name, ref.key, payload, stamp, next_rev, pending_val),
                ).fetchone()
            else:
                row = conn.execute(
                    """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision)
                       VALUES (?, ?, ?, ?, ?)
                       RETURNING revision""",
                    (ref.family.name, ref.key, payload, stamp, next_rev),
                ).fetchone()
            if row is None:
                raise BlockingIOError(errno.EAGAIN, "kept_files concurrent creation conflict", str(path))
            new_rev = int(row[0])
        else:
            if is_gw:
                row = conn.execute(
                    """UPDATE kept_files
                          SET body = ?, mtime_ns = ?, revision = MAX(revision + 1, ?), pending = ?
                        WHERE family = ? AND key = ? AND revision = ?
                    RETURNING revision""",
                    (payload, stamp, next_rev, pending_val, ref.family.name, ref.key, expected_rev),
                ).fetchone()
            else:
                row = conn.execute(
                    """UPDATE kept_files
                          SET body = ?, mtime_ns = ?, revision = MAX(revision + 1, ?)
                        WHERE family = ? AND key = ? AND revision = ?
                    RETURNING revision""",
                    (payload, stamp, next_rev, ref.family.name, ref.key, expected_rev),
                ).fetchone()
            if row is None:
                raise BlockingIOError(errno.EAGAIN, "kept_files concurrent revision conflict", str(path))
            new_rev = int(row[0])
        if is_gw:
            _after_gateway_upsert_in_tx(conn, ref.family, ref.key, payload)
        after_commit(ref.root, lambda _r=ref.root, _f=ref.family: _mark_family_cached(_r, _f), scope=ref.family.scope)
    _advance_observed_revision(path, new_rev)
    return new_rev


def update(
    path: Path,
    fn: Callable[[bytes | None], bytes],
    *,
    mtime_ns: int | None = None,
    durable: bool = True,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bytes:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS and _family_cache_key(ref.root, ref.family) not in _ENABLED_FAMILIES:
        _ensure_family_active(ref.root, ref.family)
    is_gw = ref.family.scope == "gateway"
    with transaction(ref.root, scope=ref.family.scope, durable=durable) as conn:
        row = conn.execute(
            "SELECT body FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
        current = bytes(row[0]) if row is not None else None
        updated = fn(current)
        if not isinstance(updated, (bytes, bytearray)):
            raise TypeError("kept_files.update callback must return bytes")
        payload = bytes(updated)
        stamp = time.time_ns() if mtime_ns is None else int(mtime_ns)
        next_rev = _bump_family_changes_in_tx(conn, ref.family.name)
        if is_gw:
            pending_val = int(ref.family.is_pending(payload, conn, ref.key))
            saved = conn.execute(
                """INSERT INTO kept_files(family, key, body, mtime_ns, revision, pending)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(family, key) DO UPDATE SET
                       body = excluded.body,
                       mtime_ns = excluded.mtime_ns,
                       revision = MAX(kept_files.revision + 1, excluded.revision),
                       pending = excluded.pending
                   RETURNING revision""",
                (ref.family.name, ref.key, payload, stamp, next_rev, pending_val),
            ).fetchone()
            _after_gateway_upsert_in_tx(conn, ref.family, ref.key, payload)
        else:
            saved = conn.execute(
                """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(family, key) DO UPDATE SET
                       body = excluded.body,
                       mtime_ns = excluded.mtime_ns,
                       revision = MAX(kept_files.revision + 1, excluded.revision)
                   RETURNING revision""",
                (ref.family.name, ref.key, payload, stamp, next_rev),
            ).fetchone()
        after_commit(ref.root, lambda _r=ref.root, _f=ref.family: _mark_family_cached(_r, _f), scope=ref.family.scope)
    _advance_observed_revision(path, int(saved[0]))
    return payload


def remove(
    path: Path,
    *,
    missing_ok: bool = False,
    durable: bool = True,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS and _family_cache_key(ref.root, ref.family) not in _ENABLED_FAMILIES:
        _ensure_family_active(ref.root, ref.family)
    path_key = os.path.abspath(os.fspath(path))
    expected_rev = _LOCAL.observed_revisions.get(path_key)
    with transaction(ref.root, scope=ref.family.scope, durable=durable) as conn:
        if expected_rev is None:
            cursor = conn.execute(
                "DELETE FROM kept_files WHERE family=? AND key=?",
                (ref.family.name, ref.key),
            )
            if cursor.rowcount == 0:
                if missing_ok:
                    return False
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        elif expected_rev == 0:
            present = conn.execute(
                "SELECT 1 FROM kept_files WHERE family=? AND key=?",
                (ref.family.name, ref.key),
            ).fetchone()
            if present is not None:
                raise BlockingIOError(errno.EAGAIN, "kept_files concurrent creation conflict", str(path))
            if missing_ok:
                return False
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        else:
            cursor = conn.execute(
                "DELETE FROM kept_files WHERE family=? AND key=? AND revision=?",
                (ref.family.name, ref.key, expected_rev),
            )
            if cursor.rowcount == 0:
                raise BlockingIOError(errno.EAGAIN, "kept_files concurrent revision conflict", str(path))
        _bump_family_changes_in_tx(conn, ref.family.name)
        after_commit(ref.root, lambda _r=ref.root, _f=ref.family: _mark_family_cached(_r, _f), scope=ref.family.scope)
    _advance_observed_revision(path, 0)
    return True


def move(
    src: Path,
    dst: Path,
    *,
    data: bytes | None = None,
    mtime_ns: int | None = None,
    durable: bool = True,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int:
    src_ref = _require_ref(src, families=families)
    dst_ref = _require_ref(dst, families=families)
    if src_ref.root != dst_ref.root or src_ref.family.scope != dst_ref.family.scope:
        raise ValueError("KEPT_FILES_MOVE_CROSS_ROOT")
    if (
        src_ref.family.move_group is None
        or src_ref.family.move_group != dst_ref.family.move_group
    ):
        raise ValueError("KEPT_FILES_MOVE_GROUP_MISMATCH")
    if _WRITABLE_PROCESS:
        if _family_cache_key(src_ref.root, src_ref.family) not in _ENABLED_FAMILIES:
            _ensure_family_active(src_ref.root, src_ref.family)
        if _family_cache_key(dst_ref.root, dst_ref.family) not in _ENABLED_FAMILIES:
            _ensure_family_active(dst_ref.root, dst_ref.family)
    is_gw = src_ref.family.scope == "gateway"
    with transaction(src_ref.root, scope=src_ref.family.scope, durable=durable) as conn:
        row = conn.execute(
            "SELECT body, mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (src_ref.family.name, src_ref.key),
        ).fetchone()
        if row is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(src))
        payload = bytes(row[0]) if data is None else bytes(data)
        stamp = (int(row[1]) if data is None else time.time_ns()) if mtime_ns is None else int(mtime_ns)
        pending_val = int(dst_ref.family.is_pending(payload, conn, dst_ref.key)) if is_gw else 0
        if src_ref == dst_ref:
            if data is None and mtime_ns is None:
                return int(row[2])
            next_rev = _bump_family_changes_in_tx(conn, dst_ref.family.name)
            if is_gw:
                updated = conn.execute(
                    """UPDATE kept_files
                          SET body = ?, mtime_ns = ?, revision = MAX(revision + 1, ?), pending = ?
                        WHERE family = ? AND key = ?
                    RETURNING revision""",
                    (payload, stamp, next_rev, pending_val, dst_ref.family.name, dst_ref.key),
                ).fetchone()
                _after_gateway_upsert_in_tx(conn, dst_ref.family, dst_ref.key, payload)
            else:
                updated = conn.execute(
                    """UPDATE kept_files
                          SET body = ?, mtime_ns = ?, revision = MAX(revision + 1, ?)
                        WHERE family = ? AND key = ?
                    RETURNING revision""",
                    (payload, stamp, next_rev, dst_ref.family.name, dst_ref.key),
                ).fetchone()
            new_rev = int(updated[0])
            after_commit(dst_ref.root, lambda _r=dst_ref.root, _f=dst_ref.family: _mark_family_cached(_r, _f), scope=dst_ref.family.scope)
            _advance_observed_revision(dst, new_rev)
            return new_rev
        next_rev = _bump_family_changes_in_tx(conn, dst_ref.family.name)
        if is_gw:
            inserted = conn.execute(
                """INSERT INTO kept_files(family, key, body, mtime_ns, revision, pending)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(family, key) DO UPDATE SET
                       body = excluded.body,
                       mtime_ns = excluded.mtime_ns,
                       revision = MAX(kept_files.revision + 1, excluded.revision),
                       pending = excluded.pending
                   RETURNING revision""",
                (dst_ref.family.name, dst_ref.key, payload, stamp, next_rev, pending_val),
            ).fetchone()
        else:
            inserted = conn.execute(
                """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(family, key) DO UPDATE SET
                       body = excluded.body,
                       mtime_ns = excluded.mtime_ns,
                       revision = MAX(kept_files.revision + 1, excluded.revision)
                   RETURNING revision""",
                (dst_ref.family.name, dst_ref.key, payload, stamp, next_rev),
            ).fetchone()
        conn.execute(
            "DELETE FROM kept_files WHERE family=? AND key=?",
            (src_ref.family.name, src_ref.key),
        )
        _bump_family_changes_in_tx(conn, src_ref.family.name)
        if is_gw:
            _after_gateway_upsert_in_tx(conn, dst_ref.family, dst_ref.key, payload)
        new_rev = int(inserted[0])
        after_commit(
            src_ref.root,
            lambda _r=src_ref.root, _sf=src_ref.family, _df=dst_ref.family: (
                _mark_family_cached(_r, _sf),
                _mark_family_cached(_r, _df),
            ),
            scope=src_ref.family.scope,
        )
    _advance_observed_revision(src, 0)
    _advance_observed_revision(dst, new_rev)
    return new_rev


def exists(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        return False
    _note_observed_revision(path, int(row[0]))
    return True


def stat_file(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptStat:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT length(body), mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    rev = int(row[2])
    _note_observed_revision(path, rev)
    return KeptStat(st_size=int(row[0]), st_mtime_ns=int(row[1]), revision=rev)


stat = stat_file


def change_token(
    directory: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int | None:
    """返回该类当前的变更代数 kept_families.changes；未启用或非登记目录返回 None。"""
    resolved = resolve_kept_dir_ref(directory, families=families)
    if resolved is None:
        return None
    probe = _in_readonly_probe(resolved.root, resolved.family.scope)
    if probe is not None:
        changes_map = _probe_family_changes_map(probe)
        if resolved.family.name not in changes_map:
            return None
        return changes_map[resolved.family.name]
    if not _ensure_family_active(resolved.root, resolved.family):
        return None
    with _borrow_read_connection(resolved.root, resolved.family.scope) as conn:
        row = conn.execute(
            "SELECT changes FROM kept_families WHERE family=?",
            (resolved.family.name,),
        ).fetchone()
    return int(row[0]) if row is not None else 0


def _page_of_ref(
    conn: sqlite3.Connection,
    ref: KeptDirRef,
    pattern: str,
    after: str,
    limit: int,
) -> tuple[list[str], str, bool]:
    """一个目录的一类记录按 key 取一页：(文件名, 续点叶名, 是否到末尾)。"""
    prefix = ref.key_prefix
    upper = (prefix[:-1] + chr(ord(prefix[-1]) + 1)) if prefix else None
    cursor_key = (prefix + after) if after else ""
    matched: list[str] = []
    eof = False
    while not eof and len(matched) < limit:
        fetch_count = (limit - len(matched)) + 1
        if upper is not None:
            rows = conn.execute(
                "SELECT key FROM kept_files WHERE family=? AND key >= ? AND key < ? AND key > ? "
                "ORDER BY key LIMIT ?",
                (ref.family.name, prefix, upper, cursor_key, fetch_count),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT key FROM kept_files WHERE family=? AND key > ? ORDER BY key LIMIT ?",
                (ref.family.name, cursor_key, fetch_count),
            ).fetchall()
        eof = len(rows) < fetch_count
        for row in rows if eof else rows[:-1]:
            cursor_key = str(row[0])
            leaf = cursor_key[len(prefix):]
            if "/" not in leaf and (pattern == "*" or fnmatchcase(leaf, pattern)):
                matched.append(leaf)
    return matched, cursor_key[len(prefix):] if cursor_key and not eof else "", eof


def listing_page(
    directory: Path,
    pattern: str = "*",
    *,
    after: str = "",
    limit: int = _LISTING_DEFAULT_PAGE_ROWS,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[tuple[str, ...], str, bool]:
    """按 key 前缀做单页有界范围查询，返回 (本页文件名元组, 下一页续点叶名, 是否已到末尾)。"""
    if limit <= 0:
        raise ValueError("limit must be positive")
    resolved: KeptDirRef | None = resolve_kept_dir_ref(directory, families=families)
    if resolved is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    if _WRITABLE_PROCESS and _in_readonly_probe(resolved.root, resolved.family.scope) is None:
        _ensure_family_active(resolved.root, resolved.family)
    with _borrow_read_connection(resolved.root, resolved.family.scope) as conn:
        matched, next_after, eof = _page_of_ref(conn, resolved, pattern, after, limit)
    return tuple(matched), next_after, eof


def _select_dir_refs(
    refs: tuple[KeptDirRef, ...],
    pattern: str,
) -> tuple[KeptDirRef, ...]:
    if pattern == "*" or len(refs) == 1:
        return refs
    if pattern.startswith("*") and "*" not in pattern[1:] and "?" not in pattern and "[" not in pattern:
        suffix = pattern[1:]
        filtered = tuple(
            ref for ref in refs
            if ref.family.filename_suffix.endswith(suffix) or suffix.endswith(ref.family.filename_suffix)
        )
        if filtered:
            return filtered
    return refs


def listing(
    directory: Path,
    pattern: str = "*",
    *,
    page_size: int = _LISTING_DEFAULT_PAGE_ROWS,
    limit: int | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[str, ...]:
    """按 key 前缀做分页范围查询，不整表读取，不做文件系统系统调用。"""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    all_refs = resolve_kept_dirs(directory, families=families)
    if all_refs is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    selected = _select_dir_refs(all_refs, pattern)
    root, scope = selected[0].root, selected[0].family.scope
    if _WRITABLE_PROCESS and _in_readonly_probe(root, scope) is None:
        for item in selected:
            _ensure_family_active(item.root, item.family)
    matched: list[str] = []
    with _borrow_read_connection(root, scope) as conn:
        for item in selected:
            after, eof = "", False
            while not eof and (limit is None or len(matched) < limit):
                want = page_size if limit is None else min(page_size, limit - len(matched))
                batch, after, eof = _page_of_ref(conn, item, pattern, after, want)
                matched.extend(batch)
    if len(selected) > 1:
        matched.sort()
    return tuple(matched)


def _verified_legacy_directory_stat(root: Path, directory: Path) -> os.stat_result | None:
    from ..common.nofollow_fs import NoFollowPathError

    rel_parts = directory.relative_to(root).parts
    if ".." in rel_parts:
        raise ValueError("directory escapes owner root")
    reparse_flag = _stat_mod.FILE_ATTRIBUTE_REPARSE_POINT
    current = root
    try:
        root_info = current.lstat()
    except FileNotFoundError:  # absent: owner root itself is absent on disk
        return None
    # absent: POSIX stat_result does not define Windows st_file_attributes
    if not _stat_mod.S_ISDIR(root_info.st_mode) or getattr(root_info, "st_file_attributes", 0) & reparse_flag:
        raise NoFollowPathError(f"unverified owner root directory: {current}")
    info = root_info
    for part in rel_parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:  # absent: legacy wake directory segment was never created on disk
            return None
        # absent: POSIX stat_result does not define Windows st_file_attributes
        if not _stat_mod.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_flag:
            raise NoFollowPathError(f"unverified schedule directory: {current}")
    return info


def verify_directory_path(root: Path, directory: Path) -> None:
    """核对 root 下的目标目录祖先链不含符号链接或非目录；若叶目录在磁盘上存在则校验其可打开性。"""
    info = _verified_legacy_directory_stat(root, directory)
    if info is None or os.name == "nt":
        return
    if info.st_uid == os.geteuid() and (info.st_mode & 0o400) == 0:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(directory))
    flags = os.O_RDONLY | int(os.__dict__.get("O_NOFOLLOW", 0)) | int(os.__dict__.get("O_CLOEXEC", 0))
    fd = os.open(directory, flags)
    os.close(fd)


def legacy_dir_stat_signature(directory: Path, pattern: str = "*.json") -> tuple[Any, ...]:
    """仅看磁盘旧目录元数据签名（不打开数据库）；目录不存在时一次 lstat 返回空元组。"""
    try:
        dir_info = directory.lstat()
    except FileNotFoundError:  # absent: migrated family directory does not exist on disk
        return ()
    except OSError:
        return (("scan_error",),)
    if not _stat_mod.S_ISDIR(dir_info.st_mode):
        return (("not_dir",),)
    items: list[Any] = [
        (dir_info.st_dev, dir_info.st_ino, dir_info.st_mtime_ns, dir_info.st_ctime_ns, dir_info.st_size, dir_info.st_nlink)
    ]
    try:
        with os.scandir(directory) as entries:
            names = sorted(entry.name for entry in entries if pattern == "*" or fnmatchcase(entry.name, pattern))
    except FileNotFoundError:  # absent: legacy directory vanished concurrently during signature check
        return ()
    except OSError:
        return (("scan_error",),)
    for name in names:
        target = directory / name
        try:
            st = target.lstat()
        except FileNotFoundError:  # absent: legacy entry removed concurrently during signature scan
            continue
        except OSError:
            return (("scan_error",),)
        items.append((name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(items)


def probe_wildcard_prefixes(
    root: Path,
    family_name: str,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[str, ...]:
    """只读列出通配类（如 user_ws_wake_*）在库中实际存在的首段通配目录名（B-tree 跳读，不扫全表）。"""
    family = families[family_name]
    if family.wildcard_count != 1:
        return ()
    with readonly_probe_scope(root, scope=family.scope) as get_conn:
        if not is_family_marked(root, family):
            return ()
        conn = get_conn()
        if conn is None:
            return ()
        prefixes: list[str] = []
        lower = ""
        done = False
        while not done:
            row = conn.execute(
                "SELECT key FROM kept_files WHERE family=? AND key >= ? ORDER BY key LIMIT 1",
                (family.name, lower),
            ).fetchone()
            if row is None:
                done = True
                continue
            raw_key = str(row[0])
            slash = raw_key.find("/")
            if slash <= 0:
                lower = raw_key + "\x00"
                continue
            seg = raw_key[:slash]
            prefixes.append(seg)
            # ASCII '/' 紧邻的下一个字符是 '0'（47 -> 48），直接跳到下一工作区前缀。
            lower = seg + chr(ord("/") + 1)
        return tuple(prefixes)


def probe_dir_generation(
    directory: Path,
    *,
    on_db_error: Callable[[BaseException], None] | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> list[int] | None:
    """只读合并目录代次（库内 changes + 磁盘旧目录元数据）；两边都不存在时返回 None。"""
    resolved = resolve_kept_dir_ref(directory, families=families)
    if resolved is None:
        return None
    with readonly_probe_scope(resolved.root, scope=resolved.family.scope):
        probe = _in_readonly_probe(resolved.root, resolved.family.scope)
        db_part: tuple[int, int, int, int] | None = None
        try:
            if probe is not None:
                # 只读探针里的启用标记与代次来自同一张图；0 是已启用，None 才表示未启用。
                tok = change_token(directory, families=families)
                marked = tok is not None
            else:
                marked = is_family_marked(resolved.root, resolved.family)
                tok = change_token(directory, families=families) if marked else None
            if marked:
                dev, ino = probe.db_identity if probe is not None else (0, 0)
                if dev == 0 and ino == 0:
                    try:
                        db_st = os.lstat(db_path_for_root(resolved.root, resolved.family.scope))
                        dev, ino = int(db_st.st_dev), int(db_st.st_ino)
                    except FileNotFoundError:  # absent: runtime.db unlinked concurrently
                        dev, ino = 0, 0
                db_part = (1, dev, ino, 0 if tok is None else int(tok))
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
            if on_db_error is None:
                raise
            on_db_error(exc)
        disk_info = _verified_legacy_directory_stat(resolved.root, directory)
        if db_part is None and disk_info is None:
            return None
        disk_part = (
            [
                int(disk_info.st_dev),
                int(disk_info.st_ino),
                int(disk_info.st_mtime_ns),
                int(disk_info.st_ctime_ns),
                int(disk_info.st_size),
                int(disk_info.st_nlink),
            ]
            if disk_info is not None
            else [-1, -1, -1, -1, -1, -1]
        )
        return [*(db_part or (0, 0, 0, -1)), *disk_part]


def probe_dir_page(
    directory: Path,
    cursor: Mapping[str, Any],
    limit: int,
    *,
    pattern: str = "*.json",
    on_db_error: Callable[[BaseException], None] | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[list[str], dict[str, Any], bool]:
    """只读合并翻页：同时枚举库内行与未迁移的磁盘旧文件，不触发切换。"""
    from .directory_paging import directory_page

    if limit <= 0:
        raise ValueError("limit must be positive")
    resolved = resolve_kept_dir_ref(directory, families=families)
    if resolved is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    db_after = str(cursor.get("db_after", "")) if isinstance(cursor, Mapping) and isinstance(cursor.get("db_after"), str) else ""
    db_eof = bool(cursor.get("db_eof", False)) if isinstance(cursor, Mapping) else False
    disk_cur = dict(cursor.get("disk", {})) if isinstance(cursor, Mapping) and isinstance(cursor.get("disk"), Mapping) else {}
    disk_eof = bool(cursor.get("disk_eof", False)) if isinstance(cursor, Mapping) else False

    names: list[str] = []
    scanned = 0
    with readonly_probe_scope(resolved.root, scope=resolved.family.scope):
        if not db_eof:
            try:
                if is_family_marked(resolved.root, resolved.family):
                    db_batch, db_after, db_eof = listing_page(
                        directory, pattern, after=db_after, limit=limit, families=families,
                    )
                    names.extend(db_batch)
                    scanned += len(db_batch)
                else:
                    db_eof = True
            except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
                if on_db_error is None:
                    raise
                on_db_error(exc)
                db_eof = True

        if len(names) < limit and not disk_eof:
            disk_info = _verified_legacy_directory_stat(resolved.root, directory)
            if disk_info is None:
                disk_eof = True
                disk_cur = {}
            else:
                rel_parts = directory.relative_to(resolved.root).parts
                rem = limit - len(names)
                disk_names, next_disk_cur, disk_eof = directory_page(
                    resolved.root, rel_parts, disk_cur, rem, require_dir_fd=False,
                )
                raw_scanned = next_disk_cur.get("last_scanned") if isinstance(next_disk_cur, dict) else None
                scanned += raw_scanned if isinstance(raw_scanned, int) and raw_scanned >= len(disk_names) else len(disk_names)
                disk_cur = dict(next_disk_cur) if not disk_eof else {}
                seen_set = set(names)
                for item in disk_names:
                    if item not in seen_set and (pattern == "*" or fnmatchcase(item, pattern)):
                        names.append(item)
                        seen_set.add(item)

    eof = db_eof and disk_eof
    next_cursor: dict[str, Any] = {"last_scanned": scanned}
    if not eof:
        next_cursor.update(db_after=db_after, db_eof=db_eof, disk=disk_cur, disk_eof=disk_eof)
    return names, next_cursor, eof


def probe_file_stamp(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[int, int, int, int, int, int] | None:
    """只读取单条记录指纹 (dev, ino_or_rev, mtime_ns, ctime_ns, size, nlink)；库与磁盘均无时返回 None。"""
    ref = resolve_kept_path(path, families=families)
    if ref is None:
        return None
    with readonly_probe_scope(ref.root, scope=ref.family.scope):
        kept_st: KeptStat | None = None
        if is_family_marked(ref.root, ref.family):
            try:
                kept_st = stat_file(path, families=families)
            except FileNotFoundError:  # absent: record not in kept_files; may still exist as unmigrated disk file
                kept_st = None
        disk_st: os.stat_result | None = None
        if _verified_legacy_directory_stat(ref.root, path.parent) is not None:
            try:
                cand = path.lstat()
            except FileNotFoundError:  # absent: record not present in legacy disk directory
                cand = None
            if cand is not None:
                if not stat_is_regular(cand) or cand.st_nlink != 1:
                    raise OSError(errno.EINVAL, "legacy wake record is not a single-link regular file", str(path))
                disk_st = cand
        if kept_st is not None and (disk_st is None or kept_st.st_mtime_ns >= int(disk_st.st_mtime_ns)):
            return (0, int(kept_st.revision), int(kept_st.st_mtime_ns), int(kept_st.st_mtime_ns), int(kept_st.st_size), 1)
        if disk_st is not None:
            return (
                int(disk_st.st_dev),
                int(disk_st.st_ino),
                int(disk_st.st_mtime_ns),
                int(disk_st.st_ctime_ns),
                int(disk_st.st_size),
                int(disk_st.st_nlink),
            )
        return None


def probe_read_bytes(
    path: Path,
    *,
    max_bytes: int | None = None,
    on_db_error: Callable[[BaseException], None] | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bytes | None:
    """只读读取单条记录字节（兼容库内行与未迁移磁盘文件，两边都有时取较新者，绝不触发搬迁）。"""
    from ..common.nofollow_fs import read_bytes_beneath

    ref = resolve_kept_path(path, families=families)
    if ref is None:
        return None
    with readonly_probe_scope(ref.root, scope=ref.family.scope):
        kept_found: tuple[bytes, KeptStat] | None = None
        try:
            if is_family_marked(ref.root, ref.family):
                kept_found = read_with_stat(path, families=families)
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
            if on_db_error is None:
                raise
            on_db_error(exc)
        disk_bytes: bytes | None = None
        disk_mtime_ns = -1
        if _verified_legacy_directory_stat(ref.root, path.parent) is not None:
            try:
                cand = path.lstat()
            except FileNotFoundError:  # absent: record is only in kept_files, not on disk
                cand = None
            if cand is not None:
                if not stat_is_regular(cand) or cand.st_nlink != 1:
                    raise OSError(errno.EINVAL, "legacy wake record is not a single-link regular file", str(path))
                disk_mtime_ns = int(cand.st_mtime_ns)
                if kept_found is None or disk_mtime_ns > kept_found[1].st_mtime_ns:
                    rel_parts = path.relative_to(ref.root).parts
                    disk_bytes = read_bytes_beneath(ref.root, rel_parts, max_bytes=max_bytes)
        if disk_bytes is not None:
            return disk_bytes
        if kept_found is not None:
            body = kept_found[0]
            if max_bytes is not None and len(body) > max_bytes:
                raise ValueError(f"kept record exceeds max_bytes ({len(body)} > {max_bytes}): {path}")
            return body
        return None


def list_entries(
    directory: Path,
    pattern: str = "*",
    *,
    after: str = "",
    limit: int | None = None,
    include_body: bool = False,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[tuple[str, int, int, bytes], ...]:
    """按 key 范围分页列出目录下已登记的文件项 (leaf_name, mtime_ns, revision, body)。"""
    return _list_entry_columns(directory, pattern, after, limit, "body" if include_body else "X''", bytes, families)


def list_stats(
    directory: Path, pattern: str = "*", *, families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[tuple[str, int, int, int], ...]:
    """仅返回匹配的 (叶名, mtime_ns, revision, 正文字节数)，不取正文。"""
    return _list_entry_columns(directory, pattern, "", None, "length(body)", int, families)


def _list_entry_columns(
    directory: Path, pattern: str, after: str, limit: int | None, column: Literal["body", "X''", "length(body)"],
    convert: Callable[[Any], _Answer], families: Mapping[str, KeptFileFamily],
) -> tuple[tuple[str, int, int, _Answer], ...]:
    all_refs = resolve_kept_dirs(directory, families=families)
    if all_refs is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    selected = _select_dir_refs(all_refs, pattern)
    if _WRITABLE_PROCESS:
        for item in selected:
            _ensure_family_active(item.root, item.family)
    root = selected[0].root
    scope = selected[0].family.scope
    collected: list[tuple[str, int, int, _Answer]] = []
    with _borrow_read_connection(root, scope) as conn:
        for item in selected:
            prefix = item.key_prefix
            upper = (prefix[:-1] + chr(ord(prefix[-1]) + 1)) if prefix else None
            start_key = (prefix + after) if after else prefix
            params: list[object] = [item.family.name]
            where = ["family = ?"]
            if after:
                where.append("key > ?")
                params.append(start_key)
            elif prefix:
                where.append("key >= ?")
                params.append(prefix)
            if upper is not None:
                where.append("key < ?")
                params.append(upper)
            sql = f"SELECT key, mtime_ns, revision, {column} FROM kept_files WHERE {' AND '.join(where)} ORDER BY key"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            for raw_key, mtime_ns, rev, value in conn.execute(sql, params).fetchall():
                leaf = str(raw_key)[len(prefix):]
                if "/" in leaf:
                    continue
                if pattern == "*" or fnmatchcase(leaf, pattern):
                    collected.append((leaf, int(mtime_ns), int(rev), convert(value)))
    if len(selected) > 1:
        collected.sort(key=lambda item: item[0])
    if limit is not None and len(collected) > limit:
        return tuple(collected[:limit])
    return tuple(collected)


def names_containing(
    directory: Path,
    text: bytes,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[str, ...]:
    """列出目录里正文含有这段字节的记录名；在库里比对，不把正文读出来。"""
    ref = resolve_kept_dir_ref(directory, families=families)
    if ref is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    prefix = ref.key_prefix
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        rows = conn.execute(
            "SELECT key FROM kept_files WHERE family=? AND substr(key, 1, ?)=? AND instr(body, ?) > 0 ORDER BY key",
            (ref.family.name, len(prefix), prefix, text),
        ).fetchall()
    return tuple(name for name in (str(row[0])[len(prefix):] for row in rows) if "/" not in name)


def dir_stats(
    directory: Path,
    pattern: str = "*",
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[int, int | None]:
    """返回目录内受管文件条数与最早 mtime_ns（无记录时为 None）。"""
    all_refs = resolve_kept_dirs(directory, families=families)
    if all_refs is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    selected = _select_dir_refs(all_refs, pattern)
    if _WRITABLE_PROCESS:
        for item in selected:
            _ensure_family_active(item.root, item.family)
    root = selected[0].root
    scope = selected[0].family.scope
    total = 0
    oldest: int | None = None
    with _borrow_read_connection(root, scope) as conn:
        for item in selected:
            prefix = item.key_prefix
            upper = (prefix[:-1] + chr(ord(prefix[-1]) + 1)) if prefix else None
            if upper is not None:
                row = conn.execute(
                    "SELECT COUNT(*), MIN(mtime_ns) FROM kept_files WHERE family=? AND key >= ? AND key < ?",
                    (item.family.name, prefix, upper),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*), MIN(mtime_ns) FROM kept_files WHERE family=?",
                    (item.family.name,),
                ).fetchone()
            if row is not None:
                total += int(row[0] or 0)
                if row[1] is not None:
                    val = int(row[1])
                    oldest = val if oldest is None or val < oldest else oldest
    return total, oldest


def count_dir(
    directory: Path,
    pattern: str = "*",
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int:
    count, _oldest = dir_stats(directory, pattern, families=families)
    return count


def pending_page(
    root: Path,
    family_name: str,
    *,
    after: str = "",
    limit: int = 64,
    pending_state: int = 1,
) -> tuple[tuple[str, int, int, bytes], ...]:
    """利用 idx_kept_files_pending / idx_kept_files_quarantined 部分索引分页读取未办完行。"""
    if pending_state not in (1, 2):
        raise ValueError("pending_state must be 1 (pending) or 2 (quarantined)")
    root = Path(root)
    family = FAMILIES.get(family_name)
    if family is not None and _WRITABLE_PROCESS:
        _ensure_family_active(root, family)
    with _borrow_read_connection(root, "gateway") as conn:
        if after:
            rows = conn.execute(
                "SELECT key, mtime_ns, revision, body FROM kept_files "
                "WHERE family=? AND pending=? AND key > ? ORDER BY key LIMIT ?",
                (family_name, pending_state, after, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT key, mtime_ns, revision, body FROM kept_files "
                "WHERE family=? AND pending=? ORDER BY key LIMIT ?",
                (family_name, pending_state, int(limit)),
            ).fetchall()
    return tuple((str(r[0]), int(r[1]), int(r[2]), bytes(r[3])) for r in rows)


def pending_counts(
    root: Path,
    family_names: Iterable[str] | None = None,
    *,
    pending_state: int = 1,
) -> dict[str, int]:
    root = Path(root)
    names = tuple(family_names) if family_names is not None else (
        "gateway_input_receipt", "gateway_request_pending", "gateway_request_processing", "gateway_request_terminal",
    )
    counts = dict.fromkeys(names, 0)
    with _borrow_read_connection(root, "gateway") as conn:
        for name in names:
            row = conn.execute(
                "SELECT COUNT(*) FROM kept_files WHERE family=? AND pending=?",
                (name, int(pending_state)),
            ).fetchone()
            counts[name] = int(row[0] or 0) if row is not None else 0
    return counts


def set_pending_cas(
    path: Path,
    pending_value: int,
    *,
    expected_revision: int | None = None,
    durable: bool = False,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    ref = _require_ref(path, families=families)
    if ref.family.scope != "gateway":
        raise ValueError("set_pending_cas is only supported for gateway kept_files")
    # 先只读看一眼：这一版已经换掉、或者标记本来就是这个值，就不开写事务。
    with read_connection(ref.root, scope="gateway") as conn:
        row = conn.execute("SELECT revision, pending FROM kept_files WHERE family=? AND key=?",
                           (ref.family.name, ref.key)).fetchone()
    if row is None or expected_revision is not None and row[0] != int(expected_revision):
        return False
    if row[1] == int(pending_value):
        return True
    with transaction(ref.root, scope="gateway", durable=durable) as conn:
        if expected_revision is None:
            cursor = conn.execute(
                "UPDATE kept_files SET pending=? WHERE family=? AND key=?",
                (int(pending_value), ref.family.name, ref.key),
            )
        else:
            cursor = conn.execute(
                "UPDATE kept_files SET pending=? WHERE family=? AND key=? AND revision=?",
                (int(pending_value), ref.family.name, ref.key, int(expected_revision)),
            )
        return cursor.rowcount > 0


def delete_row_cas(
    path: Path,
    *,
    expected_revision: int | None = None,
    durable: bool = False,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    ref = _require_ref(path, families=families)
    with transaction(ref.root, scope=ref.family.scope, durable=durable) as conn:
        if expected_revision is None:
            cursor = conn.execute(
                "DELETE FROM kept_files WHERE family=? AND key=?",
                (ref.family.name, ref.key),
            )
        else:
            cursor = conn.execute(
                "DELETE FROM kept_files WHERE family=? AND key=? AND revision=?",
                (ref.family.name, ref.key, int(expected_revision)),
            )
        if cursor.rowcount > 0:
            _bump_family_changes_in_tx(conn, ref.family.name)
            return True
        return False


def row_versions(
    root: Path,
    family_name: str,
    keys: Iterable[str],
) -> dict[str, tuple[int, int, int]]:
    """批量读取指定 key 的 (mtime_ns, revision, pending)，不回传正文。"""
    key_list = [str(k) for k in keys if k]
    if not key_list:
        return {}
    out: dict[str, tuple[int, int, int]] = {}
    with _borrow_read_connection(Path(root), "gateway") as conn:
        for start in range(0, len(key_list), 200):
            batch = key_list[start:start + 200]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT key, mtime_ns, revision, pending FROM kept_files "
                f"WHERE family=? AND key IN ({placeholders})",
                (family_name, *batch),
            ).fetchall()
            for key, mtime_ns, rev, pend in rows:
                out[str(key)] = (int(mtime_ns), int(rev), int(pend))
    return out


def older_than_page(
    directory: Path,
    cutoff_ns: int,
    *,
    after_mtime_ns: int = -1,
    after_key: str = "",
    limit: int = 64,
    pattern: str = "*",
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[list[tuple[str, int, int]], bool]:
    """走 idx_kept_files_family_mtime(family, mtime_ns, key) 索引分页挑出 mtime_ns < cutoff_ns 的行。"""
    all_refs = resolve_kept_dirs(directory, families=families)
    if all_refs is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    selected = _select_dir_refs(all_refs, pattern)
    if len(selected) != 1:
        raise ValueError("older_than_page requires a pattern matching a single kept family")
    item = selected[0]
    if not is_family_marked(item.root, item.family):
        return [], True
    mtime_filter = f"{_MTIME_INDEX_WHERE} AND " if item.family.name in _MTIME_INDEXED_FAMILIES else ""
    with _borrow_read_connection(item.root, item.family.scope, writable_hint=False) as conn:
        if after_mtime_ns >= 0:
            rows = conn.execute(
                f"SELECT key, mtime_ns, revision FROM kept_files "
                f"WHERE {mtime_filter}family=? AND mtime_ns < ? "
                f"AND (mtime_ns > ? OR (mtime_ns = ? AND key > ?)) "
                f"ORDER BY mtime_ns, key LIMIT ?",
                (item.family.name, int(cutoff_ns), int(after_mtime_ns), int(after_mtime_ns), after_key, int(limit) + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT key, mtime_ns, revision FROM kept_files "
                f"WHERE {mtime_filter}family=? AND mtime_ns < ? "
                f"ORDER BY mtime_ns, key LIMIT ?",
                (item.family.name, int(cutoff_ns), int(limit) + 1),
            ).fetchall()
    reached_end = len(rows) <= int(limit)
    page = [(str(k), int(m), int(r)) for k, m, r in rows[: int(limit)]]
    return page, reached_end


def read_batch(
    root: Path,
    items: Sequence[tuple[str, str]],
    *,
    scope: KeptScope = "gateway",
) -> dict[tuple[str, str], tuple[bytes, int, int]]:
    """在单个只读快照事务里批量取出多组 (family, key) 的 (body, mtime_ns, revision)。"""
    if not items:
        return {}
    by_family: dict[str, list[str]] = {}
    for fam, key in items:
        by_family.setdefault(fam, []).append(key)
    out: dict[tuple[str, str], tuple[bytes, int, int]] = {}
    with _borrow_read_connection(root, scope, writable_hint=False) as conn:
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            for fam, keys in by_family.items():
                unique_keys = list(dict.fromkeys(keys))
                for offset in range(0, len(unique_keys), 256):
                    chunk = unique_keys[offset : offset + 256]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT key, body, mtime_ns, revision FROM kept_files "
                        f"WHERE family=? AND key IN ({placeholders})",
                        (fam, *chunk),
                    ).fetchall()
                    for raw_key, body, mtime_ns, rev in rows:
                        out[(fam, str(raw_key))] = (bytes(body), int(mtime_ns), int(rev))
        finally:
            if started and conn.in_transaction:
                conn.execute("ROLLBACK")
    return out


def delete_batch_cas(
    root: Path,
    items: Sequence[tuple[str, str, int]],
    *,
    scope: KeptScope = "gateway",
    durable: bool = True,
) -> list[tuple[str, str]]:
    """在单个写事务里按 revision CAS 批量删行（版本变了的不删），返回实际删除的 (family, key) 列表。"""
    if not items:
        return []
    deleted: list[tuple[str, str]] = []
    touched_families: set[str] = set()
    with transaction(root, scope=scope, durable=durable) as conn:
        for fam, key, expected_rev in items:
            cursor = conn.execute(
                "DELETE FROM kept_files WHERE family=? AND key=? AND revision=?",
                (fam, key, int(expected_rev)),
            )
            if cursor.rowcount:
                deleted.append((fam, key))
                touched_families.add(fam)
        for fam in touched_families:
            _bump_family_changes_in_tx(conn, fam)
    return deleted


def delete_older_than(
    directory: Path,
    cutoff_ns: int,
    *,
    after: str = "",
    limit: int = 64,
    pattern: str = "*",
    durable: bool = False,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[int, str, bool]:
    """走 idx_kept_files_family_mtime 索引分页删掉 mtime_ns < cutoff_ns 且 pending == 0 的行。"""
    all_refs = resolve_kept_dirs(directory, families=families)
    if all_refs is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    selected = _select_dir_refs(all_refs, pattern)
    if len(selected) != 1:
        raise ValueError("delete_older_than requires a pattern matching a single kept family")
    item = selected[0]
    if _WRITABLE_PROCESS:
        _ensure_family_active(item.root, item.family)
    deleted = 0
    last_key = after
    mtime_filter = f"{_MTIME_INDEX_WHERE} AND " if item.family.name in _MTIME_INDEXED_FAMILIES else ""
    # 先只读看一页：没有到期的行就不开写事务，删除时在同一条语句里再核一次时间和待办。
    with read_connection(item.root, scope=item.family.scope) as conn:
        if after:
            rows = conn.execute(
                f"SELECT key, mtime_ns, pending FROM kept_files "
                f"WHERE {mtime_filter}family=? AND mtime_ns < ? AND key > ? ORDER BY key LIMIT ?",
                (item.family.name, int(cutoff_ns), after, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT key, mtime_ns, pending FROM kept_files "
                f"WHERE {mtime_filter}family=? AND mtime_ns < ? ORDER BY mtime_ns, key LIMIT ?",
                (item.family.name, int(cutoff_ns), int(limit)),
            ).fetchall()
    reached_end = len(rows) < int(limit)
    to_delete: list[str] = []
    for raw_key, _mtime_ns, pend in rows:
        last_key = str(raw_key)
        if int(pend) == 0:
            to_delete.append(last_key)
    if to_delete:
        with transaction(item.root, scope=item.family.scope, durable=durable) as conn:
            placeholders = ",".join("?" for _ in to_delete)
            cursor = conn.execute(
                f"DELETE FROM kept_files WHERE family=? AND key IN ({placeholders}) AND pending=0 AND mtime_ns<?",
                (item.family.name, *to_delete, int(cutoff_ns)),
            )
            deleted = int(cursor.rowcount or 0)
            if deleted:
                _bump_family_changes_in_tx(conn, item.family.name)
    return deleted, ("" if reached_end else last_key), reached_end


def stat_is_regular(info: os.stat_result) -> bool:
    return _stat_mod.S_ISREG(info.st_mode)


def _is_real_dir_nofollow(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:  # absent: missing or inaccessible legacy directory segment is skipped
        return False
    reparse_flag = _stat_mod.FILE_ATTRIBUTE_REPARSE_POINT
    # absent: POSIX stat_result does not define Windows st_file_attributes
    return _stat_mod.S_ISDIR(info.st_mode) and not bool(getattr(info, "st_file_attributes", 0) & reparse_flag)


def _iter_family_legacy_dirs(root: Path, relative_dir: tuple[str, ...]) -> list[tuple[tuple[str, ...], Path]]:
    root_path = Path(root)
    if not _is_real_dir_nofollow(root_path):
        return []
    candidates: list[tuple[tuple[str, ...], Path]] = [((), root_path)]
    for segment in relative_dir:
        next_candidates: list[tuple[tuple[str, ...], Path]] = []
        if segment == "*":
            for wilds, cur_dir in candidates:
                if not _is_real_dir_nofollow(cur_dir):
                    continue
                try:
                    with os.scandir(cur_dir) as entries:
                        subdirs = sorted(
                            (entry.name, cur_dir / entry.name)
                            for entry in entries
                            if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)
                        )
                except FileNotFoundError:  # absent: legacy wildcard parent directory removed concurrently
                    continue
                for seg_name, seg_path in subdirs:
                    if _is_real_dir_nofollow(seg_path):
                        next_candidates.append(((*wilds, seg_name), seg_path))
        else:
            for wilds, cur_dir in candidates:
                sub = cur_dir / segment
                if _is_real_dir_nofollow(sub):
                    next_candidates.append((wilds, sub))
        candidates = next_candidates
        if not candidates:
            break
    return candidates


def _scan_family_legacy_files(root: Path, family: KeptFileFamily) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for wilds, directory in _iter_family_legacy_dirs(root, family.relative_dir):
        try:
            with os.scandir(directory) as entries:
                names = sorted(
                    entry.name
                    for entry in entries
                    if family.matches_name(entry.name) and entry.is_file(follow_symlinks=False)
                )
        except FileNotFoundError:  # absent: legacy family directory removed concurrently
            continue
        except (PermissionError, NotADirectoryError) as exc:  # keep: 读不了的旧目录只影响它自己，别的照常接
            hold_older(directory, exc)
            continue
        for name in names:
            key = "/".join((*wilds, name)) if wilds else name
            found.append((key, directory / name))
    return found


def _read_legacy_records(items: list[tuple[str, Path]], older: OlderFiles) -> list[tuple[str, bytes, int]]:
    records: list[tuple[str, bytes, int]] = []
    for key, file_path in items:
        with older.one_source(file_path):
            body = older.read(file_path)
            if body is not None:
                records.append((key, body, older.mtime_ns(file_path)))
    return records


#: 旧内容读不懂、前后对不上、没有权限读时会抛的错。读盘出错、空间不足不在内，那些过会儿再接就好。
OLDER_CONTENT_ERRORS = (
    ValueError, KeyError, TypeError, DataCorruptionError, sqlite3.DatabaseError,
    PermissionError, NotADirectoryError, IsADirectoryError, FileExistsError, NoFollowPathError,
)
#: SQLite 的这几种主码说的是库本身：表结构对不上、内容损坏、违反约束、类型不符、不是数据库。忙、满、读盘出错不在内。
_OLDER_DATABASE_FAULTS = frozenset((
    sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_CONSTRAINT, sqlite3.SQLITE_MISMATCH, sqlite3.SQLITE_NOTADB,
))


# LLM: 一份旧东西坏了，不能让这个人（更不能让整个网关）停下来：原件留在原处，记一条日志，别的照常接。日志只带来源和原因。
# 函数用途: 记下一份没接成的旧来源；数据库忙这类过会儿就好的错原样抛出。
def hold_older(what: object, reason: Exception) -> None:
    if isinstance(reason, sqlite3.Error) and (
            sqlite_error_details(reason).get("sqlite_primary_code") not in _OLDER_DATABASE_FAULTS):
        raise reason
    _LOGGER.error("OLDER_SOURCE_HELD source=%s reason=%s: %.300s", what, type(reason).__name__, reason)


@contextmanager
def _held_when_bad(what: object) -> Iterator[None]:
    try:
        yield
    except OLDER_CONTENT_ERRORS as exc:
        hold_older(what, exc)


_FileStamp = tuple[int, int, int, int]


def _file_stamp(path: Path) -> _FileStamp | None:
    """旧文件此刻的身份：设备、inode、大小、改动时间；不在了是 None。"""
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 没有这个旧文件，就没有要收走的东西
        return None
    return int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns)


def _database_stamp(path: Path) -> tuple[_FileStamp | None, ...]:
    """旧小库此刻的内容身份：主文件，加上不空的 -wal 和 -journal；只读打开会留下空的 -wal 和 -shm，不算变过。"""
    extras = (_file_stamp(Path(f"{path}{suffix}")) for suffix in ("-wal", "-journal"))
    return _file_stamp(path), *(extra if extra is not None and extra[2] else None for extra in extras)


class OlderFiles:
    """搬一份旧存储时读过哪些旧文件、读的时候什么样。提交以后 retire 只收走没再变过的，变过的留到下次再接。"""

    def __init__(self) -> None:
        self._files: dict[Path, _FileStamp] = {}
        self._databases: dict[Path, tuple[_FileStamp | None, ...]] = {}
        self._afterwards: list[Callable[[], None]] = []
        self._sources: list[OlderFiles] = []

    @contextmanager
    def one_source(self, what: object, conn: sqlite3.Connection | None = None) -> Iterator[None]:
        """单独接一份旧来源。它的内容坏了只影响它自己：撤掉它刚写进库的行，原件不动，记一条日志，然后接着往下走。"""
        before = dict(self._files), dict(self._databases), list(self._afterwards), list(self._sources)
        if conn is not None:
            conn.execute("SAVEPOINT older_source")
        try:
            yield
        except OLDER_CONTENT_ERRORS as exc:
            hold_older(what, exc)
            if conn is not None:
                conn.execute("ROLLBACK TO older_source")
            self._files, self._databases, self._afterwards, self._sources = before
        if conn is not None:
            conn.execute("RELEASE older_source")

    def also(self, source: OlderFiles) -> None:
        """另一份单独读过的旧来源接成了，提交以后和这一份一起收走。"""
        self._sources.append(source)

    def settle(self, source: OlderFiles, what: object, conflicts: int) -> None:
        """一份旧来源搬完了：全对得上就和这一份一起收走；有行和库里不一样的，以库里的为准，原件留着备查。"""
        if conflicts:
            _LOGGER.error("OLDER_SOURCE_DIFFERS source=%s rows=%d; database rows stay, the older file is kept", what, conflicts)
        else:
            self.also(source)

    def read(self, path: Path) -> bytes | None:
        """读一份旧文件；没有，或者不是普通文件，返回 None。"""
        try:
            info = path.lstat()
            if not stat_is_regular(info):
                return None
            stamp = _file_stamp(path)
            body = path.read_bytes()
        except FileNotFoundError:  # absent: 旧文件在读之前已经被别处删掉，没有内容可接
            return None
        if stamp is None:
            return None
        self._files[path] = stamp
        return body

    def note(self, path: Path) -> None:
        """登记一份由调用方自己读的旧文件，要在读之前登记。"""
        stamp = _file_stamp(path)
        if stamp is not None:
            self._files[path] = stamp

    def mtime_ns(self, path: Path) -> int:
        return self._files[path][3]

    @contextmanager
    def database(self, path: Path, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection | None]:
        """只读打开一份旧小库，里面的查询看到的是同一个时刻；没有这个库时给 None。"""
        stamp = _database_stamp(path)
        if stamp[0] is None:
            yield None
            return
        self._databases[path] = stamp
        conn = sqlite3.connect(f"{Path(os.path.abspath(path)).as_uri()}?mode=ro", uri=True, timeout=timeout)
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    def drop_database(self, path: Path) -> None:
        """登记一份不用读的旧小库（能从别处重建出来的索引），提交以后连同旁边的文件一起收走。"""
        self._databases[path] = _database_stamp(path)

    def afterwards(self, action: Callable[[], None]) -> None:
        self._afterwards.append(action)

    def retire(self) -> bool:
        settled = all([source.retire() for source in self._sources])
        for path, stamp in self._files.items():
            current = _file_stamp(path)
            if current is not None and current != stamp:
                settled = False
                continue
            with _held_when_bad(path):
                _unlink_legacy_file_and_lock(path)
        for path, stamps in self._databases.items():
            if stamps[0] is not None and _database_stamp(path) not in (stamps, (None, None, None)):
                settled = False
                continue
            with _held_when_bad(path):
                for suffix in ("", "-wal", "-shm", "-journal", ".lock", ".generation.lock", ".recovery-intent.json"):
                    Path(f"{path}{suffix}").unlink(missing_ok=True)
        for action in self._afterwards:
            with _held_when_bad("afterwards"):
                action()
        return settled


class _Adoption:
    """一份旧存储搬完以后的收尾。排在最外层提交之后，事务回滚就不发生，旧文件还在。"""

    __slots__ = ("key", "older")

    def __init__(self, key: str, older: OlderFiles) -> None:
        self.key, self.older = key, older

    def __call__(self) -> None:
        _ENABLED_FAMILIES.add(self.key)
        if self.older.retire():
            _CHECKED_LEGACY_FAMILIES.add(self.key)


# LLM: 不是“一个文件一行”、而是自己建表的存储，接手旧小库和旧文件都走这里；标记和小文件的类同在 kept_families，缓存也是同一份。
#   install 在写事务里把旧东西读进自己的表，要能重复执行（first 为假时是旧文件又冒出来了，已有的行不动）；读过的旧文件记进 older。
#   旧东西坏了也照样启用：没接成的原件留在原处，这个进程不再反复去接，下次启动再看一次。有好几份来源的，install 里用
#   older.one_source 一份一份接，坏一份不连累别的。
#   标记生效、收走旧文件都等最外层提交。只读的进程和只读探针不接手。没有旧东西、又只是来读的，不为它写标记。
# 函数用途: 确认一份自己建表的存储在这个人的库里可用；还没接手过旧存储就当场接手。返回 False 表示仍要按旧文件读。
def adopt_tables(
    root: Path,
    name: str,
    *,
    found: Callable[[], bool],
    install: Callable[[sqlite3.Connection, bool, OlderFiles], None],
    scope: KeptScope = "user",
    for_write: bool = True,
    wait_ms: int | None = None,
) -> bool:
    key = f"{scope}:{root}:{name}"
    probe = _in_readonly_probe(root, scope)
    if probe is not None:
        return name in _probe_family_changes_map(probe)
    if scope == "gateway":
        _verify_gateway_db_identity(root)
    if key in _CHECKED_LEGACY_FAMILIES:
        return True
    marked = is_name_marked(root, name, scope=scope)
    if not _WRITABLE_PROCESS:
        return marked
    pending = _LOCAL.after_commits.get(str(db_path_for_root(root, scope)), ())
    if any(isinstance(item, _Adoption) and item.key == key for item in pending):
        return True  # 本线程这个事务里刚接手过，等它提交
    older, has_older, readable = OlderFiles(), True, False
    with older.one_source(name):
        has_older = found()
        readable = True
    if not has_older and (marked or not for_write):
        if marked:
            after_commit(root, lambda: _CHECKED_LEGACY_FAMILIES.add(key), scope=scope)
        return True
    with transaction(root, scope=scope, durable=has_older, wait_ms=wait_ms) as conn:
        first = not _query_family_enabled_in_db(conn, name, scope)
        if readable:
            with older.one_source(name, conn):
                install(conn, first, older)
        conn.execute(
            """INSERT INTO kept_families(family, enabled, changes, switched_ns)
               VALUES (?, 1, 1, ?)
               ON CONFLICT(family) DO UPDATE SET enabled = 1, changes = kept_families.changes + 1""",
            (name, time.time_ns()),
        )
        after_commit(root, _Adoption(key, older), scope=scope)
    return True


def look_again(root: Path, name: str, *, scope: KeptScope = "user") -> None:
    """旧文件又出现在原处了：忘掉本进程"已经看过"的结论，下一次 adopt_tables 重新接。"""
    _CHECKED_LEGACY_FAMILIES.discard(f"{scope}:{root}:{name}")


def _unlink_legacy_file_and_lock(file_path: Path) -> bool:
    removed = False
    try:
        file_path.unlink()
        removed = True
    except FileNotFoundError:  # absent: legacy file already unlinked
        pass
    lock_path = file_path.with_name(file_path.name + ".lock")
    try:
        lock_path.unlink()
    except FileNotFoundError:  # absent: companion lock sidecar does not exist
        pass
    return removed


def _insert_switched_family_rows(
    conn: sqlite3.Connection,
    family: KeptFileFamily,
    records: list[tuple[str, bytes, int]],
) -> int:
    if not records:
        return 0
    imported = 0
    for key, body, mtime_ns in records:
        next_rev = _bump_family_changes_in_tx(conn, family.name)
        if family.scope == "gateway":
            pending_val = int(family.is_pending(body, conn, key))
            cursor = conn.execute(
                """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision, pending)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (family.name, key, body, mtime_ns, next_rev, pending_val),
            )
            if cursor.rowcount:
                _after_gateway_upsert_in_tx(conn, family, key, body)
        else:
            cursor = conn.execute(
                """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision)
                   VALUES (?, ?, ?, ?, ?)""",
                (family.name, key, body, mtime_ns, next_rev),
            )
        imported += cursor.rowcount
    return imported


def _raise_clear_switch_error(family: KeptFileFamily, exc: BaseException) -> None:
    if isinstance(exc, sqlite3.OperationalError):
        code = exc.sqlite_errorcode if "sqlite_errorcode" in exc.__dict__ else 0
        low = str(exc).lower()
        if code == sqlite3.SQLITE_FULL or "full" in low:
            detail = f"kept_files 切换类 {family.name} 失败（磁盘空间不足 / database or disk is full）: {exc}"
        elif code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or "busy" in low or "locked" in low:
            detail = f"kept_files 切换类 {family.name} 失败（数据库正忙 / database is busy）: {exc}"
        else:
            detail = f"kept_files 切换类 {family.name} 失败: {exc}"
        wrapped = sqlite3.OperationalError(detail)
        if "sqlite_errorcode" in exc.__dict__:
            wrapped.sqlite_errorcode = exc.sqlite_errorcode
        if "sqlite_errorname" in exc.__dict__:
            wrapped.sqlite_errorname = exc.sqlite_errorname
        raise wrapped from exc
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        raise OSError(errno.ENOSPC, f"kept_files 切换类 {family.name} 失败（磁盘空间不足）: {exc}") from exc
    raise exc


def switch_family(
    root: Path,
    family: KeptFileFamily,
    *,
    _crash_hook: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """在单个写事务内完成单类首次切换：查标记 -> 读入全部旧文件 -> 写标记 -> 提交 -> 删旧文件与 .lock。"""
    root = Path(root)
    fam_key = _family_cache_key(root, family)
    imported = 0
    removed_box = [0]
    already_marked = False
    try:
        with transaction(root, scope=family.scope, durable=True) as conn:
            if _query_family_enabled_in_db(conn, family.name, family.scope):
                already_marked = True
                _note_marked_families(conn, root, family.scope)
                def _mark_already_committed() -> None:
                    _mark_family_cached(root, family)
                after_commit(root, _mark_already_committed, scope=family.scope)
            else:
                older = OlderFiles()
                records = _read_legacy_records(_scan_family_legacy_files(root, family), older)
                imported = _insert_switched_family_rows(conn, family, records)
                if _crash_hook is not None:
                    _crash_hook("after_import")
                switched_ns = time.time_ns()
                conn.execute(
                    """INSERT INTO kept_families(family, enabled, changes, switched_ns)
                       VALUES (?, 1, 0, ?)
                       ON CONFLICT(family) DO UPDATE SET
                           enabled = 1,
                           switched_ns = CASE
                               WHEN kept_families.switched_ns > 0 THEN kept_families.switched_ns
                               ELSE excluded.switched_ns
                           END""",
                    (family.name, switched_ns),
                )
                def _finish_switch() -> None:
                    _mark_family_cached(root, family)
                    if _crash_hook is not None:
                        _crash_hook("after_marker")
                    if _crash_hook is not None:
                        _crash_hook("before_unlink")
                    removed_box[0] = len(records)
                    if older.retire():
                        _CHECKED_LEGACY_FAMILIES.add(fam_key)
                after_commit(root, _finish_switch, scope=family.scope)
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_switch_error(family, exc)

    if already_marked:
        if fam_key not in _CHECKED_LEGACY_FAMILIES:
            _reconcile_reappeared_legacy_files(root, family)
        return {"imported": 0, "removed": 0}

    return {"imported": imported, "removed": removed_box[0]}


def _merge_reappeared_rows_in_tx(
    conn: sqlite3.Connection, family: KeptFileFamily, records: list[tuple[str, bytes, int]],
) -> int:
    """又冒出来的旧文件只有一条规则：早于切换时刻的是没删干净的残件，不要；比库里那行新的覆盖它；其余以库为准。"""
    updated = 0
    fam_row = conn.execute(
        "SELECT switched_ns FROM kept_families WHERE family=?",
        (family.name,),
    ).fetchone()
    switched_ns = int(fam_row[0]) if fam_row is not None and fam_row[0] is not None else 0
    for key, body, file_mtime_ns in records:
        if switched_ns > 0 and file_mtime_ns < switched_ns:
            continue
        row = conn.execute(
            "SELECT mtime_ns FROM kept_files WHERE family=? AND key=?",
            (family.name, key),
        ).fetchone()
        if row is None or file_mtime_ns > int(row[0]):
            next_rev = _bump_family_changes_in_tx(conn, family.name)
            if family.scope == "gateway":
                pending_val = int(family.is_pending(body, conn, key))
                conn.execute(
                    """INSERT INTO kept_files(family, key, body, mtime_ns, revision, pending)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(family, key) DO UPDATE SET
                           body = excluded.body,
                           mtime_ns = excluded.mtime_ns,
                           revision = MAX(kept_files.revision + 1, excluded.revision),
                           pending = excluded.pending""",
                    (family.name, key, body, file_mtime_ns, next_rev, pending_val),
                )
                _after_gateway_upsert_in_tx(conn, family, key, body)
            else:
                conn.execute(
                    """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(family, key) DO UPDATE SET
                           body = excluded.body,
                           mtime_ns = excluded.mtime_ns,
                           revision = MAX(kept_files.revision + 1, excluded.revision)""",
                    (family.name, key, body, file_mtime_ns, next_rev),
                )
            updated += 1
    return updated


def _reconcile_reappeared_legacy_files(root: Path, family: KeptFileFamily) -> int:
    """标记已存在时每进程每类检查一次旧目录：早于切换时刻的残文件只删不导入，晚于切换时刻且比行新则覆盖导入。"""
    fam_key = _family_cache_key(root, family)
    if not _scan_family_legacy_files(root, family):
        after_commit(root, lambda: _CHECKED_LEGACY_FAMILIES.add(fam_key), scope=family.scope)
        return 0
    updated = 0
    with transaction(root, scope=family.scope, durable=True) as conn:
        # 在写事务里重新列、重新读：另一个线程刚切换完并删掉的记录，不会被先前读到的旧文件带回来。
        older = OlderFiles()
        records = _read_legacy_records(_scan_family_legacy_files(root, family), older)
        updated = _merge_reappeared_rows_in_tx(conn, family, records)
        def _unlink_and_mark() -> None:
            if older.retire():
                _CHECKED_LEGACY_FAMILIES.add(fam_key)
        after_commit(root, _unlink_and_mark, scope=family.scope)
    return updated


def has_legacy_files(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    for family in families_for_scope(scope, families):
        if _scan_family_legacy_files(root, family):
            return True
    return False


def enable_root(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    batch_size: int = 128,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
    after_import: Callable[[], None] | None = None,
    after_marker: Callable[[], None] | None = None,
) -> dict[str, int]:
    """为指定根启用全部登记类：导入原文件 -> 写每类启用标记 -> 清理原文件。"""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    root = Path(root)
    scope_families = families_for_scope(scope, families)
    db_path = db_path_for_root(root, scope)
    if scope == "gateway":
        with _borrow_gateway_connection(db_path, initialize=True) as conn:
            all_marked = bool(scope_families) and all(
                _query_family_enabled_in_db(conn, fam.name, scope) for fam in scope_families
            )
    else:
        _user_repo(root, writable=True)
        with _borrow_read_connection(root, scope, writable_hint=True) as conn:
            all_marked = bool(scope_families) and all(
                _query_family_enabled_in_db(conn, fam.name, scope) for fam in scope_families
            )

    legacy: list[tuple[KeptFileFamily, str, Path]] = []
    for family in scope_families:
        for key, file_path in _scan_family_legacy_files(root, family):
            legacy.append((family, key, file_path))
    imported = 0

    if not all_marked:
        for start in range(0, len(legacy), batch_size):
            batch = legacy[start:start + batch_size]
            records: list[tuple[str, str, bytes, int]] = []
            for family, key, file_path in batch:
                try:
                    info = file_path.lstat()
                    if not stat_is_regular(info):
                        continue
                    body = file_path.read_bytes()
                except FileNotFoundError:  # absent: legacy file removed concurrently before import
                    continue
                records.append((family.name, key, body, int(info.st_mtime_ns)))
            if not records:
                continue
            with transaction(root, scope=scope) as tx:
                for family_name, key, body, mtime_ns in records:
                    fam_obj = families[family_name]
                    next_rev = _bump_family_changes_in_tx(tx, family_name)
                    if scope == "gateway":
                        pending_val = int(fam_obj.is_pending(body, tx, key))
                        cursor = tx.execute(
                            """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision, pending)
                               VALUES (?, ?, ?, ?, ?, ?)""",
                            (family_name, key, body, mtime_ns, next_rev, pending_val),
                        )
                        if cursor.rowcount:
                            _after_gateway_upsert_in_tx(tx, fam_obj, key, body)
                    else:
                        cursor = tx.execute(
                            """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision)
                               VALUES (?, ?, ?, ?, ?)""",
                            (family_name, key, body, mtime_ns, next_rev),
                        )
                    imported += cursor.rowcount
        if after_import is not None:
            after_import()
        switched_ns = time.time_ns()
        with transaction(root, scope=scope) as tx:
            for family in scope_families:
                tx.execute(
                    """INSERT INTO kept_families(family, enabled, changes, switched_ns)
                       VALUES (?, 1, 0, ?)
                       ON CONFLICT(family) DO UPDATE SET
                           enabled = 1,
                           switched_ns = CASE
                               WHEN kept_families.switched_ns > 0 THEN kept_families.switched_ns
                               ELSE excluded.switched_ns
                           END""",
                    (family.name, switched_ns),
                )
        if after_marker is not None:
            after_marker()

    for family in scope_families:
        _mark_family_cached(root, family)
        _CHECKED_LEGACY_FAMILIES.add(_family_cache_key(root, family))
    _ENABLED_ROOTS[_root_cache_key(root, scope)] = str(db_path)

    removed = 0
    for family, key, file_path in legacy:
        with _borrow_read_connection(root, scope, writable_hint=True) as check_conn:
            present = check_conn.execute(
                "SELECT 1 FROM kept_files WHERE family=? AND key=?",
                (family.name, key),
            ).fetchone()
        if present is None:
            continue
        if _unlink_legacy_file_and_lock(file_path):
            removed += 1

    return {"imported": imported, "removed": removed}


def enable_gateway_on_startup(
    root: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> None:
    """网关启动入口：声明可写进程并同步按类单事务完成网关登记类启用（无后台搬迁线程）。"""
    declare_writable_process()
    root = Path(root)
    for family in families_for_scope("gateway", families):
        switch_family(root, family)


def _sync_parent_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    dir_flags = os.O_RDONLY | (os.__dict__.get("O_DIRECTORY", 0))
    fd = os.open(directory, dir_flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def export_all(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    target_root: Path | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> list[Path]:
    """退回 1208 通用导回：原路径、原字节、原 mtime_ns 写回落盘；原位导出时同一步删掉行和启用标记。"""
    root = Path(root)
    dest_root = root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == root.resolve(strict=False)
    db_path = db_path_for_root(root, scope)
    if not os.path.exists(db_path):
        return []
    with _borrow_read_connection(root, scope, writable_hint=False) as conn:
        has_rows = has_kept_rows(conn)
        has_state = has_kept_state(conn)
        if not has_rows and not (in_place and has_state):
            return []
        rows = (
            conn.execute("SELECT family, key, body, mtime_ns FROM kept_files ORDER BY family, key").fetchall()
            if has_rows
            else []
        )

    written: list[Path] = []
    synced_dirs: set[Path] = set()
    for family_name, key, body, mtime_ns in rows:
        family = families[str(family_name)]
        rel_parts = family.materialize_relative_path(str(key))
        dest = dest_root.joinpath(*rel_parts)
        ensure_private_dir(dest.parent)
        tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
        replaced = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(bytes(body))
                handle.flush()
                os.fsync(handle.fileno())
            os.utime(tmp, ns=(int(mtime_ns), int(mtime_ns)))
            tmp.replace(dest)
            replaced = True
            synced_dirs.add(dest.parent)
            written.append(dest)
        finally:
            if not replaced:
                try:
                    tmp.unlink()
                except FileNotFoundError:  # absent: temp file not created or already removed
                    pass

    for directory in synced_dirs:
        _sync_parent_dir(directory)

    if in_place and has_state:
        with transaction(root, scope=scope, durable=True) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
            ).fetchone() is not None:
                conn.execute("DELETE FROM kept_files")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
            ).fetchone() is not None:
                conn.execute("DELETE FROM kept_families")
            if scope == "gateway":
                for aux_table in (
                    "kept_files_meta",
                    "gateway_closeout_intents",
                    "gateway_inbox_reservations",
                    "gateway_inbox_usage",
                ):
                    if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                        (aux_table,),
                    ).fetchone() is not None:
                        conn.execute(f"DELETE FROM {aux_table}")
        close_connections(root, scope=scope)

    return written


def has_kept_rows(conn: sqlite3.Connection) -> bool:
    """检查库里是否存在待导回的 kept_files 行。"""
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
    ).fetchone()
    if table is None:
        return False
    return conn.execute("SELECT 1 FROM kept_files LIMIT 1").fetchone() is not None


def has_kept_state(conn: sqlite3.Connection) -> bool:
    """检查库里是否存在 kept_files 行或已启用的 kept_families / kept_files_meta 标记。"""
    if has_kept_rows(conn):
        return True
    fam_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
    ).fetchone()
    if fam_table is not None and conn.execute(
        "SELECT 1 FROM kept_families WHERE enabled=1 LIMIT 1"
    ).fetchone() is not None:
        return True
    meta_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files_meta' LIMIT 1"
    ).fetchone()
    if meta_table is not None and conn.execute(
        "SELECT 1 FROM kept_files_meta WHERE key='enabled' AND value='1' LIMIT 1"
    ).fetchone() is not None:
        return True
    return False


def count_kept_state(root: Path, *, scope: KeptScope = "gateway") -> tuple[int, int]:
    """只读统计 (kept_files 行数, 已启用 kept_families 类数)，库不存在时返回 (0, 0)。"""
    db_path = db_path_for_root(root, scope)
    if not os.path.exists(db_path):
        return 0, 0
    with _borrow_read_connection(Path(root), scope, writable_hint=False) as conn:
        rows = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
        ).fetchone() is not None:
            rows = int(conn.execute("SELECT COUNT(*) FROM kept_files").fetchone()[0])
        fams = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone() is not None:
            fams = int(conn.execute("SELECT COUNT(*) FROM kept_families WHERE enabled=1").fetchone()[0])
        elif scope == "gateway" and _query_family_enabled_in_db(conn, "", "gateway"):
            fams = 1
    return rows, fams
