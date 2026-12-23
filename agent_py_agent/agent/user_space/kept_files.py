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
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
from ..runtime_db.recovery_guard import sqlite_attempt_busy_timeout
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
    from ..runtime_db.repository import RuntimeRepository

_LOGGER = logging.getLogger(__name__)

# measured: 2026-12-23 3.0s busy timeout absorbs local gateway WAL contention without stalling lanes
_GATEWAY_SQLITE_TIMEOUT_SECONDS = 3.0
# measured: 2026-12-23 2 idle pooled connections per gateway DB avoids handle growth across 45+ threads
_GATEWAY_IDLE_POOL_MAX_COUNT = 2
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

_PENDING_INDEX_SQL = (
    """CREATE INDEX IF NOT EXISTS idx_kept_files_pending
        ON kept_files(family, key) WHERE pending = 1""",
    """CREATE INDEX IF NOT EXISTS idx_kept_files_quarantined
        ON kept_files(family, key) WHERE pending = 2""",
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
    st_dev: int = -3

    @property
    def st_ino(self) -> int:
        return self.revision

    @property
    def st_ctime_ns(self) -> int:
        return self.st_mtime_ns


class _ThreadTxnState(threading.local):
    def __init__(self) -> None:
        self.conns: dict[str, sqlite3.Connection] = {}
        self.txn_depth: dict[str, int] = {}
        self.txn_durable: dict[str, bool] = {}
        self.txn_stacks: dict[str, ExitStack] = {}
        self.after_commits: dict[str, list[Callable[[], None]]] = {}
        self.lock_scopes: dict[str, int] = {}
        self.observed_revisions: dict[str, int] = {}


_LOCAL = _ThreadTxnState()
_IDLE_POOLS: dict[str, collections.deque[sqlite3.Connection]] = {}
_POOL_LOCK = threading.Lock()
_GATEWAY_DB_IDENTITIES: dict[str, tuple[int, int]] = {}
_GATEWAY_LAST_WAKEUP: dict[str, object] = {}
_USER_REPOS: dict[str, RuntimeRepository] = {}
_ENABLED_ROOTS: dict[str, str] = {}
_ENABLED_FAMILIES: set[str] = set()
_GATEWAY_SCHEMA_READY: set[str] = set()  # 本进程已经建好表的网关库；关掉或换了库时去掉
_CHECKED_LEGACY_FAMILIES: set[str] = set()
_NO_LEGACY_ARCHIVE_ROOTS: set[str] = set()
_CLOSE_HOOKS: list[Callable[[Path | None], None]] = []
_WRITABLE_PROCESS = False


def declare_writable_process() -> None:
    """由网关启动或本机直接运行主入口声明本进程允许首次触碰时切换未标记类。"""
    global _WRITABLE_PROCESS
    _WRITABLE_PROCESS = True


def is_writable_process() -> bool:
    return _WRITABLE_PROCESS


@contextmanager
def writable_process_scope(enabled: bool = True) -> Iterator[None]:
    global _WRITABLE_PROCESS
    previous = _WRITABLE_PROCESS
    _WRITABLE_PROCESS = bool(enabled)
    try:
        yield
    finally:
        _WRITABLE_PROCESS = previous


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
        conn.execute("PRAGMA page_size=1024")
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


def _current_wakeup_token() -> object | None:
    from ..runtime_db import recovery_guard

    return recovery_guard.current_sqlite_wakeup()


def _stat_db_identity(db_path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(db_path)
    except OSError:  # absent: gateway database file not yet created or unlinked
        return None
    return int(info.st_dev), int(info.st_ino)


def _verify_gateway_db_identity(root: Path, *, force: bool = False) -> None:
    """每次外部唤醒核对一次网关库 (dev, ino)；被换库/回退替换时关旧连接并清启用缓存。"""
    db_path = db_path_for_root(root, "gateway")
    db_key = str(db_path)
    if db_key in _LOCAL.conns:
        return
    recorded = _GATEWAY_DB_IDENTITIES.get(db_key)
    if recorded is None:
        return
    wakeup = _current_wakeup_token()
    if not force and wakeup is not None and _GATEWAY_LAST_WAKEUP.get(db_key) is wakeup:
        return
    if wakeup is not None:
        _GATEWAY_LAST_WAKEUP[db_key] = wakeup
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
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(kept_files)").fetchall()}
        if "pending" not in cols:
            conn.execute("ALTER TABLE kept_files ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
        fam_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(kept_families)").fetchall()}
        if "switched_ns" not in fam_cols:
            conn.execute("ALTER TABLE kept_families ADD COLUMN switched_ns INTEGER NOT NULL DEFAULT 0")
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


def _pool_for(db_key: str) -> collections.deque[sqlite3.Connection]:
    with _POOL_LOCK:
        pool = _IDLE_POOLS.get(db_key)
        if pool is None:
            pool = collections.deque()
            _IDLE_POOLS[db_key] = pool
        return pool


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
            _GATEWAY_LAST_WAKEUP[db_key] = wakeup
        else:
            _GATEWAY_LAST_WAKEUP.pop(db_key, None)
    return conn


def _checkout_gateway_connection(db_path: Path, *, initialize: bool) -> tuple[sqlite3.Connection, bool]:
    key = str(db_path)
    active = _LOCAL.conns.get(key)
    if active is not None:
        return active, False
    _verify_gateway_db_identity(db_path.parent)
    pool = _pool_for(key)
    conn: sqlite3.Connection | None = None
    with _POOL_LOCK:
        if pool:
            conn = pool.pop()
    if conn is None:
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
    pool = _pool_for(db_key)
    close_it = False
    with _POOL_LOCK:
        if len(pool) < _GATEWAY_IDLE_POOL_MAX_COUNT:
            pool.append(conn)
        else:
            close_it = True
    if close_it:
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
        return RuntimeRepository(db_path, read_only=True)
    key = str(db_path)
    repo = _USER_REPOS.get(key)
    if repo is None:
        repo = RuntimeRepository(db_path)
        _USER_REPOS[key] = repo
    return repo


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
    if scope == "gateway":
        with _borrow_gateway_connection(db_path, initialize=False) as conn:
            yield conn
        return
    writable = _WRITABLE_PROCESS if writable_hint is None else writable_hint
    if not writable and db_key not in _USER_REPOS:
        repo = _user_repo(root, writable=False)
        with repo._runtime_connection() as conn:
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


def _drain_pool(pool: collections.deque[sqlite3.Connection]) -> None:
    while True:
        with _POOL_LOCK:
            if not pool:
                return
            conn = pool.pop()
        conn.close()


def close_connections(root: Path | None = None, *, scope: KeptScope | None = None) -> None:
    """关闭空闲池与当前线程持有的数据库连接；指定 root 时同时清理该根的内存启用缓存。"""
    if root is None:
        for stack in list(_LOCAL.txn_stacks.values()):
            stack.close()
        _LOCAL.txn_stacks.clear()
        for conn in list(_LOCAL.conns.values()):
            if conn not in _LOCAL.txn_stacks:
                conn.close()
        _LOCAL.conns.clear()
        _LOCAL.txn_depth.clear()
        _LOCAL.txn_durable.clear()
        with _POOL_LOCK:
            pools = list(_IDLE_POOLS.values())
            _IDLE_POOLS.clear()
        for pool in pools:
            _drain_pool(pool)
        _GATEWAY_DB_IDENTITIES.clear()
        _GATEWAY_LAST_WAKEUP.clear()
        _USER_REPOS.clear()
        _ENABLED_ROOTS.clear()
        _ENABLED_FAMILIES.clear()
        _GATEWAY_SCHEMA_READY.clear()
        _CHECKED_LEGACY_FAMILIES.clear()
        _NO_LEGACY_ARCHIVE_ROOTS.clear()
        for hook in tuple(_CLOSE_HOOKS):
            hook(None)
        return
    scopes: tuple[KeptScope, ...] = (scope,) if scope is not None else ("gateway", "user")
    for item_scope in scopes:
        db_key = str(db_path_for_root(root, item_scope))
        stack = _LOCAL.txn_stacks.pop(db_key, None)
        conn = _LOCAL.conns.pop(db_key, None)
        _LOCAL.txn_depth.pop(db_key, None)
        _LOCAL.txn_durable.pop(db_key, None)
        if stack is not None:
            stack.close()
        elif conn is not None:
            conn.close()
        with _POOL_LOCK:
            pool = _IDLE_POOLS.pop(db_key, None)
        _GATEWAY_SCHEMA_READY.discard(db_key)
        if pool is not None:
            _drain_pool(pool)
        _GATEWAY_DB_IDENTITIES.pop(db_key, None)
        _GATEWAY_LAST_WAKEUP.pop(db_key, None)
        _USER_REPOS.pop(db_key, None)
        cache_key = _root_cache_key(root, item_scope)
        _ENABLED_ROOTS.pop(cache_key, None)
        _NO_LEGACY_ARCHIVE_ROOTS.discard(cache_key)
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


def is_family_marked(root: Path, family: KeptFileFamily) -> bool:
    """只读判断某类是否已在数据库打标启用，绝不触发切换；同唤醒内命中缓存时 0 次系统调用。"""
    if family.scope == "gateway":
        _verify_gateway_db_identity(root)
    fam_key = _family_cache_key(root, family)
    if fam_key in _ENABLED_FAMILIES:
        return True
    db_path = db_path_for_root(root, family.scope)
    if not os.path.exists(db_path):
        return False
    with _borrow_read_connection(root, family.scope, writable_hint=False) as conn:
        marked = _query_family_enabled_in_db(conn, family.name, family.scope)
        if marked:
            _note_marked_families(conn, root, family.scope)
    if marked:
        _ENABLED_FAMILIES.add(fam_key)
        _ENABLED_ROOTS[_root_cache_key(root, family.scope)] = str(db_path)
        if family.scope == "gateway" and not os.path.exists(Path(root) / "archive"):
            _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, "gateway"))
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
    with _borrow_read_connection(root, scope, writable_hint=False) as conn:
        enabled = False
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone()
        if has_table is not None:
            row = conn.execute(
                "SELECT 1 FROM kept_families WHERE enabled=1 LIMIT 1"
            ).fetchone()
            enabled = row is not None
        if not enabled and scope == "gateway":
            enabled = _query_family_enabled_in_db(conn, "", "gateway")
    if enabled:
        _ENABLED_ROOTS[cache_key] = str(db_path)
        if scope == "gateway" and not os.path.exists(Path(root) / "archive"):
            _NO_LEGACY_ARCHIVE_ROOTS.add(cache_key)
        return True
    return False


def has_legacy_archive(root: Path) -> bool:
    """判断已启用 kept_files 的网关根是否存在旧版 archive 冷段目录（无旧档时 0 次系统调用）。"""
    cache_key = _root_cache_key(root, "gateway")
    if cache_key in _NO_LEGACY_ARCHIVE_ROOTS:
        return False
    exists_now = os.path.exists(Path(root) / "archive")
    if not exists_now and cache_key in _ENABLED_ROOTS:
        _NO_LEGACY_ARCHIVE_ROOTS.add(cache_key)
    return exists_now


def _ensure_family_active(root: Path, family: KeptFileFamily) -> bool:
    """确保指定类可用：已打标则每进程至多巡检一次回退遗留旧文件；未打标仅在会写的进程中当场切换。"""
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

    repo = _user_repo(root, writable=True)
    stack = ExitStack()
    try:
        stack.enter_context(sqlite_commit_durability(durability))
        conn = stack.enter_context(repo.transaction())
        _begin_write(conn, db_path, wait_ms)
    except BaseException:
        stack.close()
        raise
    _LOCAL.conns[db_key] = conn
    _LOCAL.txn_stacks[db_key] = stack
    _LOCAL.txn_depth[db_key] = 1
    _LOCAL.after_commits[db_key] = []
    try:
        yield conn
    except BaseException as exc:
        _LOCAL.txn_depth.pop(db_key, None)
        _LOCAL.conns.pop(db_key, None)
        _LOCAL.txn_stacks.pop(db_key, None)
        _LOCAL.after_commits.pop(db_key, None)
        stack.__exit__(type(exc), exc, exc.__traceback__)
        raise
    else:
        _LOCAL.txn_depth.pop(db_key, None)
        _LOCAL.conns.pop(db_key, None)
        _LOCAL.txn_stacks.pop(db_key, None)
        callbacks = _LOCAL.after_commits.pop(db_key, [])
        stack.__exit__(None, None, None)
        for callback in callbacks:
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
    if not family.terminal_marker_settles_canonical:
        return
    try:
        marker = json.loads(payload)
    except (ValueError, TypeError, UnicodeDecodeError):  # keep: malformed marker leaves canonical pending
        return
    if isinstance(marker, dict) and not marker.get("settlement_pending"):
        conn.execute(
            "UPDATE kept_files SET pending = 0 WHERE family = ? AND key = ? AND pending != 0",
            ("gateway_request_terminal", key),
        )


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
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[bytes, KeptStat] | None:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    with _borrow_read_connection(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT body, mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        return None
    body = bytes(row[0])
    rev = int(row[2])
    _note_observed_revision(path, rev)
    return body, KeptStat(st_size=len(body), st_mtime_ns=int(row[1]), revision=rev)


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
    if not _ensure_family_active(resolved.root, resolved.family):
        return None
    with _borrow_read_connection(resolved.root, resolved.family.scope) as conn:
        row = conn.execute(
            "SELECT changes FROM kept_families WHERE family=?",
            (resolved.family.name,),
        ).fetchone()
    return int(row[0]) if row is not None else 0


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
    if _WRITABLE_PROCESS:
        for item in selected:
            _ensure_family_active(item.root, item.family)
    root = selected[0].root
    scope = selected[0].family.scope
    matched: list[str] = []
    with _borrow_read_connection(root, scope) as conn:
        for item in selected:
            prefix = item.key_prefix
            upper = (prefix[:-1] + chr(ord(prefix[-1]) + 1)) if prefix else None
            after_key = ""
            while True:
                batch_limit = page_size if limit is None else min(page_size, max(1, limit - len(matched)))
                if upper is not None:
                    rows = conn.execute(
                        "SELECT key FROM kept_files WHERE family=? AND key >= ? AND key < ? AND key > ? "
                        "ORDER BY key LIMIT ?",
                        (item.family.name, prefix, upper, after_key, batch_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT key FROM kept_files WHERE family=? AND key > ? ORDER BY key LIMIT ?",
                        (item.family.name, after_key, batch_limit),
                    ).fetchall()
                if not rows:
                    break
                for row in rows:
                    raw_key = str(row[0])
                    leaf = raw_key[len(prefix):]
                    if "/" in leaf:
                        continue
                    if pattern == "*" or fnmatchcase(leaf, pattern):
                        matched.append(leaf)
                        if limit is not None and len(matched) >= limit:
                            return tuple(matched)
                if len(rows) < batch_limit:
                    break
                after_key = str(rows[-1][0])
    if len(selected) > 1:
        matched.sort()
    return tuple(matched)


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
    all_refs = resolve_kept_dirs(directory, families=families)
    if all_refs is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    selected = _select_dir_refs(all_refs, pattern)
    if _WRITABLE_PROCESS:
        for item in selected:
            _ensure_family_active(item.root, item.family)
    root = selected[0].root
    scope = selected[0].family.scope
    body_expr = "body" if include_body else "X''"
    collected: list[tuple[str, int, int, bytes]] = []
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
            sql = f"SELECT key, mtime_ns, revision, {body_expr} FROM kept_files WHERE {' AND '.join(where)} ORDER BY key"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            for raw_key, mtime_ns, rev, body in conn.execute(sql, params).fetchall():
                leaf = str(raw_key)[len(prefix):]
                if "/" in leaf:
                    continue
                if pattern == "*" or fnmatchcase(leaf, pattern):
                    collected.append((leaf, int(mtime_ns), int(rev), bytes(body) if include_body else b""))
    if len(selected) > 1:
        collected.sort(key=lambda item: item[0])
    if limit is not None and len(collected) > limit:
        return tuple(collected[:limit])
    return tuple(collected)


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
    """按 key 翻页扫描一片受管行，删除 mtime_ns < cutoff_ns 且 pending == 0 的行，返回 (删数, next_after, 是否到达末尾)。"""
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
    reached_end = True
    with transaction(item.root, scope=item.family.scope, durable=durable) as conn:
        if after:
            rows = conn.execute(
                "SELECT key, mtime_ns, pending FROM kept_files WHERE family=? AND key > ? ORDER BY key LIMIT ?",
                (item.family.name, after, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT key, mtime_ns, pending FROM kept_files WHERE family=? ORDER BY key LIMIT ?",
                (item.family.name, int(limit)),
            ).fetchall()
        reached_end = len(rows) < int(limit)
        to_delete: list[str] = []
        for raw_key, mtime_ns, pend in rows:
            last_key = str(raw_key)
            if int(pend) == 0 and int(mtime_ns) < int(cutoff_ns):
                to_delete.append(last_key)
        if to_delete:
            placeholders = ",".join("?" for _ in to_delete)
            cursor = conn.execute(
                f"DELETE FROM kept_files WHERE family=? AND key IN ({placeholders}) AND pending=0",
                (item.family.name, *to_delete),
            )
            deleted = int(cursor.rowcount or 0)
            if deleted:
                _bump_family_changes_in_tx(conn, item.family.name)
    return deleted, ("" if reached_end else last_key), reached_end


def stat_is_regular(info: os.stat_result) -> bool:
    return _stat_mod.S_ISREG(info.st_mode)


def _iter_family_legacy_dirs(root: Path, relative_dir: tuple[str, ...]) -> list[tuple[tuple[str, ...], Path]]:
    candidates: list[tuple[tuple[str, ...], Path]] = [((), Path(root))]
    for segment in relative_dir:
        next_candidates: list[tuple[tuple[str, ...], Path]] = []
        if segment == "*":
            for wilds, cur_dir in candidates:
                if not cur_dir.is_dir():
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
                    next_candidates.append(((*wilds, seg_name), seg_path))
        else:
            for wilds, cur_dir in candidates:
                sub = cur_dir / segment
                if sub.is_dir():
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
        for name in names:
            key = "/".join((*wilds, name)) if wilds else name
            found.append((key, directory / name))
    return found


def _read_legacy_records(items: list[tuple[str, Path]]) -> list[tuple[str, Path, bytes, int]]:
    records: list[tuple[str, Path, bytes, int]] = []
    for key, file_path in items:
        try:
            info = file_path.lstat()
            if not stat_is_regular(info):
                continue
            body = file_path.read_bytes()
        except FileNotFoundError:  # absent: legacy file removed concurrently before switch read
            continue
        records.append((key, file_path, body, int(info.st_mtime_ns)))
    return records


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
    records: list[tuple[str, Path, bytes, int]],
) -> int:
    if not records:
        return 0
    imported = 0
    for key, _file_path, body, mtime_ns in records:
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
                    if family.scope == "gateway" and not os.path.exists(root / "archive"):
                        _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, "gateway"))
                after_commit(root, _mark_already_committed, scope=family.scope)
            else:
                scanned = _scan_family_legacy_files(root, family)
                records = _read_legacy_records(scanned)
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
                def _finish_switch(recs: list[tuple[str, Path, bytes, int]] = records) -> None:
                    _mark_family_cached(root, family)
                    if family.scope == "gateway" and not os.path.exists(root / "archive"):
                        _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, "gateway"))
                    if _crash_hook is not None:
                        _crash_hook("after_marker")
                    if _crash_hook is not None:
                        _crash_hook("before_unlink")
                    removed = 0
                    for _key, file_path, _body, _mtime_ns in recs:
                        if _unlink_legacy_file_and_lock(file_path):
                            removed += 1
                    removed_box[0] = removed
                    _CHECKED_LEGACY_FAMILIES.add(fam_key)
                after_commit(root, _finish_switch, scope=family.scope)
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_switch_error(family, exc)

    if already_marked:
        if fam_key not in _CHECKED_LEGACY_FAMILIES:
            _reconcile_reappeared_legacy_files(root, family)
        return {"imported": 0, "removed": 0}

    return {"imported": imported, "removed": removed_box[0]}


def _reconcile_reappeared_legacy_files(root: Path, family: KeptFileFamily) -> int:
    """标记已存在时每进程每类检查一次旧目录：早于切换时刻的残文件只删不导入，晚于切换时刻且比行新则覆盖导入。"""
    fam_key = _family_cache_key(root, family)
    if not _scan_family_legacy_files(root, family):
        after_commit(root, lambda: _CHECKED_LEGACY_FAMILIES.add(fam_key), scope=family.scope)
        return 0
    updated = 0
    with transaction(root, scope=family.scope, durable=True) as conn:
        # 在写事务里重新列、重新读：另一个线程刚切换完并删掉的记录，不会被先前读到的旧文件带回来。
        records = _read_legacy_records(_scan_family_legacy_files(root, family))
        fam_row = conn.execute(
            "SELECT switched_ns FROM kept_families WHERE family=?",
            (family.name,),
        ).fetchone()
        switched_ns = int(fam_row[0]) if fam_row is not None and fam_row[0] is not None else 0
        for key, _file_path, body, file_mtime_ns in records:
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
        def _unlink_and_mark(recs: list[tuple[str, Path, bytes, int]] = records) -> None:
            for _key, file_path, _body, _mtime_ns in recs:
                _unlink_legacy_file_and_lock(file_path)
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
    if scope == "gateway" and not os.path.exists(root / "archive"):
        _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, scope))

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
