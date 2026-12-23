"""由数据库保管的登记小文件通用层。

所有已登记文件共用一张表：
    kept_files(family TEXT, key TEXT, body BLOB, mtime_ns INTEGER, revision INTEGER,
               PRIMARY KEY(family, key)) WITHOUT ROWID
每个根在自己的库里记录启用标记；未启用时调用方继续走原磁盘文件。
连接按线程与库路径长持（不新增锁），单次读不触发 open/lstat。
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
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from .kept_file_families import (
    FAMILIES,
    KeptFileFamily,
    KeptFileRef,
    KeptScope,
    db_filename_for_scope,
    families_for_scope,
    resolve_kept_dir,
    resolve_kept_path,
)

_LOGGER = logging.getLogger(__name__)

_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS kept_files (
        family TEXT NOT NULL,
        key TEXT NOT NULL,
        body BLOB NOT NULL,
        mtime_ns INTEGER NOT NULL,
        revision INTEGER NOT NULL CHECK(revision > 0),
        PRIMARY KEY(family, key)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS kept_files_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    ) WITHOUT ROWID""",
)


@dataclass(frozen=True, slots=True)
class KeptStat:
    st_size: int
    st_mtime_ns: int
    revision: int


class _ThreadTxnState(threading.local):
    def __init__(self) -> None:
        self.conns: dict[str, sqlite3.Connection] = {}
        self.txn_depth: dict[str, int] = {}


_LOCAL = _ThreadTxnState()
# 空闲连接池（SimpleQueue 无新增锁，每库最多常驻 2 条，避免每线程长持导致句柄随线程数膨胀）。
_IDLE_POOLS: dict[str, queue.SimpleQueue[sqlite3.Connection]] = {}
# 已确认启用的根缓存：key = f"{scope}:{root}" -> str(db_path)。不加锁，单键读写原子。
_ENABLED_ROOTS: dict[str, str] = {}
_NO_LEGACY_ARCHIVE_ROOTS: set[str] = set()
_BACKGROUND_MIGRATIONS: dict[str, threading.Thread] = {}
_CLOSE_HOOKS: list[Callable[[Path | None], None]] = []


def register_close_hook(hook: Callable[[Path | None], None]) -> None:
    if hook not in _CLOSE_HOOKS:
        _CLOSE_HOOKS.append(hook)


def db_path_for_root(root: Path, scope: KeptScope = "gateway") -> Path:
    return Path(root) / db_filename_for_scope(scope)


def _root_cache_key(root: Path, scope: KeptScope) -> str:
    return f"{scope}:{root}"


def _configure_connection(conn: sqlite3.Connection) -> None:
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


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _SCHEMA_SQL:
            conn.execute(stmt)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _pool_for(db_key: str) -> queue.SimpleQueue[sqlite3.Connection]:
    pool = _IDLE_POOLS.get(db_key)
    if pool is None:
        pool = _IDLE_POOLS.setdefault(db_key, queue.SimpleQueue())
    return pool


def _create_connection(db_path: Path, *, initialize: bool) -> sqlite3.Connection:
    if initialize:
        ensure_private_dir(db_path.parent)
    created = initialize and not os.path.lexists(db_path)
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=3.0, check_same_thread=False)
    try:
        if created and os.name == "posix":
            os.chmod(db_path, 0o600)
        _configure_connection(conn)
        if initialize:
            _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _checkout_connection(db_path: Path, *, initialize: bool) -> tuple[sqlite3.Connection, bool]:
    key = str(db_path)
    active = _LOCAL.conns.get(key)
    if active is not None:
        return active, False
    pool = _pool_for(key)
    try:
        conn = pool.get_nowait()
    except queue.Empty:  # absent: no idle connection currently in pool
        return _create_connection(db_path, initialize=initialize), True
    if initialize:
        _ensure_schema(conn)
    return conn, True


def _release_connection(db_key: str, conn: sqlite3.Connection) -> None:
    pool = _pool_for(db_key)
    if pool.qsize() < 2:
        pool.put(conn)
    else:
        conn.close()


@contextmanager
def _borrow_connection(db_path: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    conn, owned = _checkout_connection(db_path, initialize=initialize)
    try:
        yield conn
    finally:
        if owned:
            _release_connection(str(db_path), conn)


def _drain_pool(pool: queue.SimpleQueue[sqlite3.Connection]) -> None:
    while not pool.empty():
        try:
            pool.get_nowait().close()
        except queue.Empty:  # absent: pool drained concurrently
            return


def close_connections(root: Path | None = None, *, scope: KeptScope | None = None) -> None:
    """关闭空闲池与当前线程持有的数据库连接；指定 root 时同时清理该根的内存启用缓存。"""
    if root is None:
        for conn in list(_LOCAL.conns.values()):
            conn.close()
        _LOCAL.conns.clear()
        _LOCAL.txn_depth.clear()
        for pool in list(_IDLE_POOLS.values()):
            _drain_pool(pool)
        _IDLE_POOLS.clear()
        _NO_LEGACY_ARCHIVE_ROOTS.clear()
        for hook in tuple(_CLOSE_HOOKS):
            hook(None)
        return
    scopes: tuple[KeptScope, ...] = (scope,) if scope is not None else ("gateway", "user")
    for item_scope in scopes:
        db_key = str(db_path_for_root(root, item_scope))
        conn = _LOCAL.conns.pop(db_key, None)
        _LOCAL.txn_depth.pop(db_key, None)
        if conn is not None:
            conn.close()
        pool = _IDLE_POOLS.pop(db_key, None)
        if pool is not None:
            _drain_pool(pool)
        cache_key = _root_cache_key(root, item_scope)
        _ENABLED_ROOTS.pop(cache_key, None)
        _NO_LEGACY_ARCHIVE_ROOTS.discard(cache_key)
        if item_scope == "gateway":
            for hook in tuple(_CLOSE_HOOKS):
                hook(root)


def is_enabled(root: Path, *, scope: KeptScope = "gateway") -> bool:
    """判断该根是否已启用数据库保管。已命中缓存时 0 次系统调用。"""
    cache_key = _root_cache_key(root, scope)
    if cache_key in _ENABLED_ROOTS:
        return True
    db_path = db_path_for_root(root, scope)
    if not os.path.exists(db_path):
        return False
    with _borrow_connection(db_path, initialize=False) as conn:
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files_meta' LIMIT 1"
        ).fetchone()
        if has_meta is None:
            return False
        row = conn.execute(
            "SELECT value FROM kept_files_meta WHERE key='enabled'"
        ).fetchone()
    if row is not None and row[0] == "1":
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


def active_ref(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptFileRef | None:
    """若 path 属于“已启用的根 + 已登记的类”，返回 KeptFileRef，否则返回 None。"""
    ref = resolve_kept_path(path, families=families)
    if ref is None:
        return None
    if not is_enabled(ref.root, scope=ref.family.scope):
        return None
    return ref


def active_dir(
    directory: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[Path, KeptFileFamily] | None:
    """若 directory 属于“已启用的根 + 已登记的类目录”，返回 (root, family)。"""
    resolved = resolve_kept_dir(directory, families=families)
    if resolved is None:
        return None
    root, family = resolved
    if not is_enabled(root, scope=family.scope):
        return None
    return root, family


def _require_ref(
    path: Path,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptFileRef:
    ref = resolve_kept_path(path, families=families)
    if ref is None:
        raise ValueError(f"path is not a registered kept file: {path}")
    return ref


@contextmanager
def transaction(root: Path, *, scope: KeptScope = "gateway") -> Iterator[sqlite3.Connection]:
    """合并同一线程内的多次读写为一个事务，嵌套时并入外层；每次写使用 BEGIN IMMEDIATE。"""
    db_path = db_path_for_root(root, scope)
    db_key = str(db_path)
    depth = _LOCAL.txn_depth.get(db_key, 0)
    if depth == 0:
        conn, _ = _checkout_connection(db_path, initialize=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
        except BaseException:
            _release_connection(db_key, conn)
            raise
        _LOCAL.conns[db_key] = conn
    else:
        conn = _LOCAL.conns[db_key]
    _LOCAL.txn_depth[db_key] = depth + 1
    try:
        yield conn
    except BaseException:
        remaining = _LOCAL.txn_depth.get(db_key, 1) - 1
        if remaining <= 0:
            _LOCAL.txn_depth.pop(db_key, None)
            _LOCAL.conns.pop(db_key, None)
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            finally:
                _release_connection(db_key, conn)
        else:
            _LOCAL.txn_depth[db_key] = remaining
        raise
    else:
        remaining = _LOCAL.txn_depth.get(db_key, 1) - 1
        if remaining <= 0:
            _LOCAL.txn_depth.pop(db_key, None)
            _LOCAL.conns.pop(db_key, None)
            try:
                if conn.in_transaction:
                    conn.execute("COMMIT")
            finally:
                _release_connection(db_key, conn)
        else:
            _LOCAL.txn_depth[db_key] = remaining


def read(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bytes:
    ref = _require_ref(path, families=families)
    with _borrow_connection(db_path_for_root(ref.root, ref.family.scope)) as conn:
        row = conn.execute(
            "SELECT body FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    return bytes(row[0])


def read_with_stat(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[bytes, KeptStat] | None:
    ref = _require_ref(path, families=families)
    with _borrow_connection(db_path_for_root(ref.root, ref.family.scope)) as conn:
        row = conn.execute(
            "SELECT body, mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        return None
    body = bytes(row[0])
    return body, KeptStat(st_size=len(body), st_mtime_ns=int(row[1]), revision=int(row[2]))


def write(
    path: Path,
    data: bytes,
    *,
    mtime_ns: int | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("kept_files.write requires bytes")
    ref = _require_ref(path, families=families)
    payload = bytes(data)
    stamp = time.time_ns() if mtime_ns is None else int(mtime_ns)
    with transaction(ref.root, scope=ref.family.scope) as conn:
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
        return int(row[0])


def update(
    path: Path,
    fn: Callable[[bytes | None], bytes],
    *,
    mtime_ns: int | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bytes:
    ref = _require_ref(path, families=families)
    with transaction(ref.root, scope=ref.family.scope) as conn:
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
        conn.execute(
            """INSERT INTO kept_files(family, key, body, mtime_ns, revision)
               VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(family, key) DO UPDATE SET
                   body = excluded.body,
                   mtime_ns = excluded.mtime_ns,
                   revision = kept_files.revision + 1""",
            (ref.family.name, ref.key, payload, stamp),
        )
        return payload


def remove(
    path: Path,
    *,
    missing_ok: bool = False,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    ref = _require_ref(path, families=families)
    with transaction(ref.root, scope=ref.family.scope) as conn:
        cursor = conn.execute(
            "DELETE FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        )
        if cursor.rowcount == 0:
            if missing_ok:
                return False
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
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
    with _borrow_connection(db_path_for_root(ref.root, ref.family.scope)) as conn:
        row = conn.execute(
            "SELECT 1 FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    return row is not None


def stat_file(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptStat:
    ref = _require_ref(path, families=families)
    with _borrow_connection(db_path_for_root(ref.root, ref.family.scope)) as conn:
        row = conn.execute(
            "SELECT length(body), mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    return KeptStat(st_size=int(row[0]), st_mtime_ns=int(row[1]), revision=int(row[2]))


stat = stat_file


def listing(
    directory: Path,
    pattern: str = "*",
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[str, ...]:
    resolved = resolve_kept_dir(directory, families=families)
    if resolved is None:
        raise ValueError(f"directory is not a registered kept family directory: {directory}")
    root, family = resolved
    with _borrow_connection(db_path_for_root(root, family.scope)) as conn:
        rows = conn.execute(
            "SELECT key FROM kept_files WHERE family=? ORDER BY key",
            (family.name,),
        ).fetchall()
    if pattern == "*":
        return tuple(str(row[0]) for row in rows)
    return tuple(str(row[0]) for row in rows if fnmatchcase(str(row[0]), pattern))


def _scan_legacy_files(
    root: Path,
    scope: KeptScope,
    families: Mapping[str, KeptFileFamily],
) -> list[tuple[KeptFileFamily, Path]]:
    found: list[tuple[KeptFileFamily, Path]] = []
    for family in families_for_scope(scope, families):
        directory = root.joinpath(*family.relative_dir)
        if not directory.is_dir():
            continue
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
            found.append((family, directory / name))
    return found


def has_legacy_files(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    for family in families_for_scope(scope, families):
        directory = root.joinpath(*family.relative_dir)
        if not directory.is_dir():
            continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if family.matches_name(entry.name) and entry.is_file(follow_symlinks=False):
                        return True
        except FileNotFoundError:  # absent: legacy family directory removed concurrently
            continue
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
    """为指定根启用数据库保管：分批导入原文件 -> 写启用标记 -> 清理原文件。

    任意两步之间被强杀，重启后再次调用可断点续搬，不丢不重。
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    root = Path(root)
    db_path = db_path_for_root(root, scope)
    with _borrow_connection(db_path, initialize=True) as conn:
        row = conn.execute(
            "SELECT value FROM kept_files_meta WHERE key='enabled'"
        ).fetchone()
    already_enabled = row is not None and row[0] == "1"
    legacy = _scan_legacy_files(root, scope, families)
    imported = 0

    if not already_enabled:
        for start in range(0, len(legacy), batch_size):
            batch = legacy[start:start + batch_size]
            records: list[tuple[str, str, bytes, int]] = []
            for family, file_path in batch:
                try:
                    info = file_path.lstat()
                    if not stat_is_regular(info):
                        continue
                    body = file_path.read_bytes()
                except FileNotFoundError:  # absent: legacy file removed concurrently before import
                    continue
                records.append((family.name, file_path.name, body, info.st_mtime_ns))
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
            tx.execute(
                "INSERT OR REPLACE INTO kept_files_meta(key, value) VALUES ('enabled', '1')"
            )
        _ENABLED_ROOTS[_root_cache_key(root, scope)] = str(db_path)
        if scope == "gateway" and not os.path.exists(root / "archive"):
            _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, scope))
        if after_marker is not None:
            after_marker()
    else:
        _ENABLED_ROOTS[_root_cache_key(root, scope)] = str(db_path)
        if scope == "gateway" and not os.path.exists(root / "archive"):
            _NO_LEGACY_ARCHIVE_ROOTS.add(_root_cache_key(root, scope))

    removed = 0
    for family, file_path in legacy:
        with _borrow_connection(db_path) as check_conn:
            present = check_conn.execute(
                "SELECT 1 FROM kept_files WHERE family=? AND key=?",
                (family.name, file_path.name),
            ).fetchone()
        if present is None:
            continue
        try:
            file_path.unlink()
            removed += 1
        except FileNotFoundError:  # absent: legacy file already unlinked
            pass
        lock_path = file_path.with_name(file_path.name + ".lock")
        try:
            lock_path.unlink()
        except FileNotFoundError:  # absent: sidecar lock file does not exist
            pass

    return {"imported": imported, "removed": removed}


def stat_is_regular(info: os.stat_result) -> bool:
    return _stat_mod.S_ISREG(info.st_mode)


def enable_gateway_on_startup(
    root: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> None:
    """网关启动入口：新家目录同步启用，已有旧文件时启动后台线程分批搬迁。"""
    root = Path(root)
    cache_key = _root_cache_key(root, "gateway")
    if not has_legacy_files(root, scope="gateway", families=families):
        enable_root(root, scope="gateway", families=families)
        return
    existing = _BACKGROUND_MIGRATIONS.get(cache_key)
    if existing is not None and existing.is_alive():
        return

    def worker() -> None:
        try:
            enable_root(root, scope="gateway", families=families)
        finally:
            close_connections(root, scope="gateway")
            _BACKGROUND_MIGRATIONS.pop(cache_key, None)

    thread = threading.Thread(target=worker, name="kept-files-migrate", daemon=True)
    _BACKGROUND_MIGRATIONS[cache_key] = thread
    thread.start()


def export_all(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    target_root: Path | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> list[Path]:
    """通用导回：把 kept_files 中所有行按原相对路径、原字节与原 mtime_ns 写回磁盘。"""
    root = Path(root)
    dest_root = root if target_root is None else Path(target_root)
    db_path = db_path_for_root(root, scope)
    if not os.path.exists(db_path):
        return []
    with _borrow_connection(db_path, initialize=False) as conn:
        if not has_kept_rows(conn):
            return []
        rows = conn.execute(
            "SELECT family, key, body, mtime_ns FROM kept_files ORDER BY family, key"
        ).fetchall()

    written: list[Path] = []
    for family_name, key, body, mtime_ns in rows:
        family = families[str(family_name)]
        dest = dest_root.joinpath(*family.relative_dir, str(key))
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
            written.append(dest)
        finally:
            if not replaced:
                try:
                    tmp.unlink()
                except FileNotFoundError:  # absent: temp file not created or already removed
                    pass
    return written


def has_kept_rows(conn: sqlite3.Connection) -> bool:
    """供 fr_export_state 检查库里是否存在待导回的 kept_files 行。"""
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files' LIMIT 1"
    ).fetchone()
    if table is None:
        return False
    return conn.execute("SELECT 1 FROM kept_files LIMIT 1").fetchone() is not None
