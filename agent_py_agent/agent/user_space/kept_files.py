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

import errno
import logging
import os
import queue
import sqlite3
import stat as _stat_mod
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability
from ..runtime_db.recovery_guard import sqlite_attempt_busy_timeout
from ..runtime_db.repository import RuntimeRepository
from .kept_file_families import (
    FAMILIES,
    KeptDirRef,
    KeptFileFamily,
    KeptFileRef,
    KeptScope,
    db_filename_for_scope,
    families_for_scope,
    resolve_kept_dir,
    resolve_kept_dir_ref,
    resolve_kept_path,
)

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
        PRIMARY KEY(family, key)
    )""",
    """CREATE TABLE IF NOT EXISTS kept_families (
        family TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL,
        changes INTEGER NOT NULL
    )""",
)


@dataclass(frozen=True, slots=True)
class KeptStat:
    st_size: int
    st_mtime_ns: int
    revision: int
    st_mode: int = 0o100600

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
        self.txn_stacks: dict[str, ExitStack] = {}
        self.lock_scopes: dict[str, int] = {}
        self.observed_revisions: dict[str, int] = {}
        self.readonly_probes: dict[str, _ReadonlyProbeState] = {}


_LOCAL = _ThreadTxnState()
_IDLE_POOLS: dict[str, queue.SimpleQueue[sqlite3.Connection]] = {}
_USER_REPOS: dict[str, RuntimeRepository] = {}
_ENABLED_ROOTS: dict[str, str] = {}
_ENABLED_FAMILIES: set[str] = set()
_GATEWAY_SCHEMA_READY: set[str] = set()  # 本进程已经建好表的网关库；关掉或换了库时去掉
_CHECKED_LEGACY_FAMILIES: set[str] = set()
_NO_LEGACY_ARCHIVE_ROOTS: set[str] = set()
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


def _ensure_gateway_schema(conn: sqlite3.Connection, db_key: str) -> None:
    if db_key in _GATEWAY_SCHEMA_READY:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _SCHEMA_SQL:
            conn.execute(stmt)
        _adopt_legacy_gateway_meta_in_tx(conn)
        conn.execute("COMMIT")
        _GATEWAY_SCHEMA_READY.add(db_key)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _pool_for(db_key: str) -> queue.SimpleQueue[sqlite3.Connection]:
    pool = _IDLE_POOLS.get(db_key)
    if pool is None:
        pool = _IDLE_POOLS.setdefault(db_key, queue.SimpleQueue())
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
    return conn


def _checkout_gateway_connection(db_path: Path, *, initialize: bool) -> tuple[sqlite3.Connection, bool]:
    key = str(db_path)
    active = _LOCAL.conns.get(key)
    if active is not None:
        return active, False
    pool = _pool_for(key)
    try:
        conn = pool.get_nowait()
    except queue.Empty:  # absent: no idle gateway connection currently in pool
        return _create_gateway_connection(db_path, initialize=initialize), True
    if initialize:
        _ensure_gateway_schema(conn, key)
    return conn, True


def _release_gateway_connection(db_key: str, conn: sqlite3.Connection) -> None:
    pool = _pool_for(db_key)
    if pool.qsize() < _GATEWAY_IDLE_POOL_MAX_COUNT:
        pool.put(conn)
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
            repo = RuntimeRepository(probe.db_path, read_only=True, existing_only=True)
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
        repo = _user_repo(root, writable=False)
        with repo._runtime_connection() as conn:
            yield conn
        return
    repo = _user_repo(root, writable=True)
    with repo._kept_read_connection() as conn:
        yield conn


def _drain_pool(pool: queue.SimpleQueue[sqlite3.Connection]) -> None:
    while not pool.empty():
        try:
            pool.get_nowait().close()
        except queue.Empty:  # absent: pool drained concurrently
            return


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
        for pool in list(_IDLE_POOLS.values()):
            _drain_pool(pool)
        _IDLE_POOLS.clear()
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
        if stack is not None:
            stack.close()
        elif conn is not None:
            conn.close()
        pool = _IDLE_POOLS.pop(db_key, None)
        _GATEWAY_SCHEMA_READY.discard(db_key)
        if pool is not None:
            _drain_pool(pool)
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


def _in_readonly_probe(root: Path, scope: KeptScope) -> _ReadonlyProbeState | None:
    return _LOCAL.readonly_probes.get(str(db_path_for_root(root, scope)))


def is_family_marked(root: Path, family: KeptFileFamily) -> bool:
    """只读判断某类是否已在数据库打标启用，绝不触发切换；命中缓存时 0 次系统调用。"""
    probe = _in_readonly_probe(root, family.scope)
    if probe is not None:
        return family.name in _probe_family_changes_map(probe)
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
    """判断该根是否已有启用标记的类（兼容网关级开关判断）。已命中缓存时 0 次系统调用。"""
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
    probe = _in_readonly_probe(root, family.scope)
    if probe is not None:
        return family.name in _probe_family_changes_map(probe)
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
        try:
            yield conn
        except BaseException:
            _LOCAL.txn_depth.pop(db_key, None)
            _LOCAL.conns.pop(db_key, None)
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            finally:
                _release_gateway_connection(db_key, conn)
            raise
        else:
            _LOCAL.txn_depth.pop(db_key, None)
            _LOCAL.conns.pop(db_key, None)
            try:
                if conn.in_transaction:
                    conn.execute("COMMIT")
            finally:
                _release_gateway_connection(db_key, conn)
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
    try:
        yield conn
    except BaseException as exc:
        _LOCAL.txn_depth.pop(db_key, None)
        _LOCAL.conns.pop(db_key, None)
        _LOCAL.txn_stacks.pop(db_key, None)
        stack.__exit__(type(exc), exc, exc.__traceback__)
        raise
    else:
        _LOCAL.txn_depth.pop(db_key, None)
        _LOCAL.conns.pop(db_key, None)
        _LOCAL.txn_stacks.pop(db_key, None)
        stack.__exit__(None, None, None)


def _bump_family_changes_in_tx(conn: sqlite3.Connection, family_name: str) -> None:
    conn.execute(
        """INSERT INTO kept_families(family, enabled, changes)
           VALUES (?, 1, 1)
           ON CONFLICT(family) DO UPDATE SET
               enabled = 1,
               changes = kept_families.changes + 1""",
        (family_name,),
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
    with transaction(ref.root, scope=ref.family.scope, durable=durable) as conn:
        if expected_rev is None:
            row = conn.execute(
                """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
                   VALUES (?, ?, ?, ?, 1)
                   ON CONFLICT(family, key) DO UPDATE SET
                       body = excluded.body,
                       mtime_ns = excluded.mtime_ns,
                       revision = kept_files.revision + 1
                   RETURNING revision""",
                (ref.family.name, ref.key, payload, stamp),
            ).fetchone()
            new_rev = int(row[0])
        elif expected_rev == 0:
            row = conn.execute(
                """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision)
                   VALUES (?, ?, ?, ?, 1)
                   RETURNING revision""",
                (ref.family.name, ref.key, payload, stamp),
            ).fetchone()
            if row is None:
                raise BlockingIOError(errno.EAGAIN, "kept_files concurrent creation conflict", str(path))
            new_rev = int(row[0])
        else:
            row = conn.execute(
                """UPDATE kept_files
                      SET body = ?, mtime_ns = ?, revision = revision + 1
                    WHERE family = ? AND key = ? AND revision = ?
                RETURNING revision""",
                (payload, stamp, ref.family.name, ref.key, expected_rev),
            ).fetchone()
            if row is None:
                raise BlockingIOError(errno.EAGAIN, "kept_files concurrent revision conflict", str(path))
            new_rev = int(row[0])
        _bump_family_changes_in_tx(conn, ref.family.name)
    _mark_family_cached(ref.root, ref.family)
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
        saved = conn.execute(
            """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
               VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(family, key) DO UPDATE SET
                   body = excluded.body,
                   mtime_ns = excluded.mtime_ns,
                   revision = kept_files.revision + 1
               RETURNING revision""",
            (ref.family.name, ref.key, payload, stamp),
        ).fetchone()
        _bump_family_changes_in_tx(conn, ref.family.name)
    _mark_family_cached(ref.root, ref.family)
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
    _mark_family_cached(ref.root, ref.family)
    _advance_observed_revision(path, 0)
    return True


def move(
    src: Path,
    dst: Path,
    *,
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
    with transaction(src_ref.root, scope=src_ref.family.scope) as conn:
        row = conn.execute(
            "SELECT body, mtime_ns FROM kept_files WHERE family=? AND key=?",
            (src_ref.family.name, src_ref.key),
        ).fetchone()
        if row is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(src))
        if src_ref == dst_ref:
            rev = conn.execute(
                "SELECT revision FROM kept_files WHERE family=? AND key=?",
                (src_ref.family.name, src_ref.key),
            ).fetchone()
            return int(rev[0])
        inserted = conn.execute(
            """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
               VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(family, key) DO UPDATE SET
                   body = excluded.body,
                   mtime_ns = excluded.mtime_ns,
                   revision = kept_files.revision + 1
               RETURNING revision""",
            (dst_ref.family.name, dst_ref.key, row[0], row[1]),
        ).fetchone()
        conn.execute(
            "DELETE FROM kept_files WHERE family=? AND key=?",
            (src_ref.family.name, src_ref.key),
        )
        return int(inserted[0])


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
    prefix = resolved.key_prefix
    upper = (prefix[:-1] + chr(ord(prefix[-1]) + 1)) if prefix else None
    cursor_key = (prefix + after) if after else ""
    matched: list[str] = []
    eof = False
    with _borrow_read_connection(resolved.root, resolved.family.scope) as conn:
        while not eof and len(matched) < limit:
            fetch_count = (limit - len(matched)) + 1
            if upper is not None:
                rows = conn.execute(
                    "SELECT key FROM kept_files WHERE family=? AND key >= ? AND key < ? AND key > ? "
                    "ORDER BY key LIMIT ?",
                    (resolved.family.name, prefix, upper, cursor_key, fetch_count),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT key FROM kept_files WHERE family=? AND key > ? ORDER BY key LIMIT ?",
                    (resolved.family.name, cursor_key, fetch_count),
                ).fetchall()
            if not rows:
                eof = True
                break
            has_more = len(rows) == fetch_count
            batch = rows[:-1] if has_more else rows
            for row in batch:
                raw_key = str(row[0])
                cursor_key = raw_key
                leaf = raw_key[len(prefix):]
                if "/" in leaf:
                    continue
                if pattern == "*" or fnmatchcase(leaf, pattern):
                    matched.append(leaf)
            if not has_more:
                eof = True
    next_after = cursor_key[len(prefix):] if cursor_key and not eof else ""
    return tuple(matched), next_after, eof


def listing(
    directory: Path,
    pattern: str = "*",
    *,
    page_size: int = _LISTING_DEFAULT_PAGE_ROWS,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[str, ...]:
    """按 key 前缀做分页范围查询，不整表读取，不做文件系统系统调用。"""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    matched: list[str] = []
    after = ""
    eof = False
    while not eof:
        batch, after, eof = listing_page(
            directory, pattern, after=after, limit=page_size, families=families,
        )
        matched.extend(batch)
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
            marked = is_family_marked(resolved.root, resolved.family)
            if marked:
                tok = change_token(directory, families=families)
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
    before = conn.total_changes
    conn.executemany(
        """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision)
           VALUES (?, ?, ?, ?, 1)""",
        [(family.name, key, body, mtime_ns) for key, _file_path, body, mtime_ns in records],
    )
    return int(conn.total_changes - before)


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
    records_to_unlink: list[tuple[str, Path, bytes, int]] = []
    already_marked = False
    try:
        with transaction(root, scope=family.scope, durable=True) as conn:
            if _query_family_enabled_in_db(conn, family.name, family.scope):
                already_marked = True
                _note_marked_families(conn, root, family.scope)
            else:
                scanned = _scan_family_legacy_files(root, family)
                records = _read_legacy_records(scanned)
                imported = _insert_switched_family_rows(conn, family, records)
                if _crash_hook is not None:
                    _crash_hook("after_import")
                conn.execute(
                    """INSERT INTO kept_families(family, enabled, changes)
                       VALUES (?, 1, ?)
                       ON CONFLICT(family) DO UPDATE SET
                           enabled = 1,
                           changes = kept_families.changes + excluded.changes""",
                    (family.name, len(records)),
                )
                records_to_unlink = records
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_switch_error(family, exc)

    _mark_family_cached(root, family)
    if family.scope == "gateway" and not os.path.exists(root / "archive"):
        _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, "gateway"))

    if already_marked:
        if fam_key not in _CHECKED_LEGACY_FAMILIES:
            _reconcile_reappeared_legacy_files(root, family)
        return {"imported": 0, "removed": 0}

    _CHECKED_LEGACY_FAMILIES.add(fam_key)
    if _crash_hook is not None:
        _crash_hook("after_marker")
    if _crash_hook is not None:
        _crash_hook("before_unlink")

    removed = 0
    for _key, file_path, _body, _mtime_ns in records_to_unlink:
        if _unlink_legacy_file_and_lock(file_path):
            removed += 1
    return {"imported": imported, "removed": removed}


def _reconcile_reappeared_legacy_files(root: Path, family: KeptFileFamily) -> int:
    """标记已存在时每进程每类检查一次旧目录：文件 mtime 比行新则覆盖导入，否则删除旧文件。"""
    fam_key = _family_cache_key(root, family)
    _CHECKED_LEGACY_FAMILIES.add(fam_key)
    if not _scan_family_legacy_files(root, family):
        return 0
    updated = 0
    with transaction(root, scope=family.scope, durable=True) as conn:
        # 在写事务里重新列、重新读：另一个线程刚切换完并删掉的记录，不会被先前读到的旧文件带回来。
        records = _read_legacy_records(_scan_family_legacy_files(root, family))
        for key, _file_path, body, file_mtime_ns in records:
            row = conn.execute(
                "SELECT mtime_ns FROM kept_files WHERE family=? AND key=?",
                (family.name, key),
            ).fetchone()
            if row is None or file_mtime_ns > int(row[0]):
                conn.execute(
                    """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
                       VALUES (?, ?, ?, ?, 1)
                       ON CONFLICT(family, key) DO UPDATE SET
                           body = excluded.body,
                           mtime_ns = excluded.mtime_ns,
                           revision = kept_files.revision + 1""",
                    (family.name, key, body, file_mtime_ns),
                )
                updated += 1
        if updated:
            conn.execute(
                """INSERT INTO kept_families(family, enabled, changes)
                   VALUES (?, 1, ?)
                   ON CONFLICT(family) DO UPDATE SET
                       enabled = 1,
                       changes = kept_families.changes + excluded.changes""",
                (family.name, updated),
            )
    for _key, file_path, _body, _mtime_ns in records:
        _unlink_legacy_file_and_lock(file_path)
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
                    cursor = tx.execute(
                        """INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision)
                           VALUES (?, ?, ?, ?, 1)""",
                        (family_name, key, body, mtime_ns),
                    )
                    imported += cursor.rowcount
        if after_import is not None:
            after_import()
        with transaction(root, scope=scope) as tx:
            for family in scope_families:
                tx.execute(
                    """INSERT INTO kept_families(family, enabled, changes)
                       VALUES (?, 1, 0)
                       ON CONFLICT(family) DO UPDATE SET enabled = 1""",
                    (family.name,),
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
            if scope == "gateway" and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files_meta' LIMIT 1"
            ).fetchone() is not None:
                conn.execute("DELETE FROM kept_files_meta")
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
