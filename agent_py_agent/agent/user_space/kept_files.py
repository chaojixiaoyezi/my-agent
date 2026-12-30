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
import contextvars
import errno
import hashlib
import json
import logging
import os
import queue
import sqlite3
import stat as _stat_mod
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import partial
from itertools import batched, chain, islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar
from weakref import WeakValueDictionary, ref

from ..common import step_looks
from ..common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from ..common.nofollow_fs import (
    NoFollowPathError,
    _openat_directory,
    ensure_private_dir,
    open_directory_beneath,
    open_readonly_file_beneath,
)
from ..common.packed_body import PACKED_HEAD_SIZE_BYTES
from ..concurrency.lock_order import held_locks
from ..io import sqlite_pool
from ..io.history_maintenance import HISTORY_REPAIR_LOCK
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, sqlite_error_details
from ..io.sqlite_lease import SQLiteConnectionLease
from ..io.sqlite_pool import open_budgeted_sqlite, sqlite_writer_turn
from ..io.sqlite_scope import (
    SQLiteCommitDurability,
    sqlite_commit_durability,
    sqlite_connection_scope,
)
from ..observability import health_metrics
from ..runtime_db.recovery_guard import (
    begin_immediate,
    classify_sqlite_operational_error,
    runtime_connection_served_at,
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
    extract_user_owner_root,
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
_Older = TypeVar("_Older")
_ReadPile = TypeVar("_ReadPile")
_OPEN_BY_DIR_FD = os.open in os.supports_dir_fd

# measured: 2026-12-24 五十个新用户同时进来时，等满 3.0 秒就失败会丢 6 句话；改成和个人库一样的 30 秒，磁盘卡几秒也只是晚一点
_GATEWAY_SQLITE_TIMEOUT_SECONDS = 30.0
# measured: 2026-12-24 一句话里网关库最多三处同时在读写，池里只留 2 个时会关掉再开，每次 14 个文件调用；4 个就不再重开，最多多 4 个句柄
_GATEWAY_IDLE_POOL_MAX_COUNT = 4
# measured: 2026-12-23 目录范围扫描默认每页 512 条键，单次读取控制在 32 KiB 以内且不扫全表
_LISTING_DEFAULT_PAGE_ROWS = 512
# measured: 2026-12-23 网关库页大小 8 KB；在途请求 4-8 KB，用 4 KB 页每次更新要重写 13 页，8 KB 页可留在单页内
_GATEWAY_PAGE_BYTES = 8192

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
    # 终态按结束时间排队：归档每次只看满期的那几条，不用把七天内的全部翻一遍。
    """CREATE INDEX IF NOT EXISTS idx_kept_files_terminal_time
        ON kept_files(mtime_ns, key) WHERE family = 'gateway_request_terminal'""",
)

_GATEWAY_AUX_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS gateway_closeout_intents (
        request_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        body BLOB NOT NULL,
        mtime_ns INTEGER NOT NULL,
        PRIMARY KEY(request_id, attempt_id)
    )""",
    # 已经封口、还没抄进历史库的请求号；攒够一组一起抄（gateway_parts/gateway_history_index.py）。
    """CREATE TABLE IF NOT EXISTS gateway_history_waiting (
        seq INTEGER PRIMARY KEY,
        request_id TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS gateway_inbox_reservations (
        request_id TEXT PRIMARY KEY,
        owner_key TEXT NOT NULL,
        source TEXT NOT NULL,
        created_at REAL NOT NULL,
        bytes INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS gateway_inbox_usage (
        owner_key TEXT PRIMARY KEY,
        active_count INTEGER NOT NULL,
        active_bytes INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID""",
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
    # 排队和在途请求的查找表：只存调度和可见性要看的几项，正文仍在 kept_files。排队用的索引只收排队的行，
    # 在途请求的更新一般一页都不用写；每人每档排在最前的那条另存一张小表，挑下一条时不用把整队看一遍。
    """CREATE TABLE IF NOT EXISTS gateway_record_lookup (
        family TEXT, key TEXT, shard TEXT NOT NULL, owner TEXT, rank INTEGER, queued REAL,
        source_due REAL, source_wait INTEGER, due REAL, history_wait INTEGER, conversation TEXT,
        pin_thread TEXT, pin_attempt TEXT, pin_epoch TEXT, PRIMARY KEY(family, key),
        FOREIGN KEY(family, key) REFERENCES kept_files(family, key) ON DELETE CASCADE
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS gateway_ready_heads (
        owner TEXT, rank INTEGER, key TEXT, due REAL, queued REAL, PRIMARY KEY(owner, rank)
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS gateway_ready_queue_order ON gateway_record_lookup(due, rank, queued, key)
        WHERE family = 'gateway_request_pending' AND history_wait = 0""",
    """CREATE INDEX IF NOT EXISTS gateway_ready_lane_order ON gateway_record_lookup(owner, rank, history_wait, due, queued, key)
        WHERE owner IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS gateway_waiting_names ON gateway_record_lookup(key)
        WHERE family = 'gateway_request_pending' AND history_wait = 1""",
    "CREATE INDEX IF NOT EXISTS gateway_active_names ON gateway_record_lookup(shard, key)",
    """CREATE INDEX IF NOT EXISTS gateway_pinned_order ON gateway_record_lookup(conversation, rank, queued, key)
        WHERE pin_epoch IS NOT NULL""",
    "CREATE INDEX IF NOT EXISTS gateway_ready_heads_order ON gateway_ready_heads(due, rank, queued, key)",
    """CREATE INDEX IF NOT EXISTS gateway_recovery_heads_order ON gateway_ready_heads(rank, due, queued, key)
        WHERE rank <> 1""",
    *(f"""CREATE TRIGGER IF NOT EXISTS gateway_head_{name} AFTER {event} ON gateway_record_lookup
    WHEN {condition} BEGIN
        DELETE FROM gateway_ready_heads WHERE owner = {row}.owner AND rank = {row}.rank;
        INSERT INTO gateway_ready_heads(owner, rank, key, due, queued)
            SELECT owner, rank, key, due, queued FROM gateway_record_lookup
            WHERE owner = {row}.owner AND rank = {row}.rank AND history_wait = 0 ORDER BY due, queued, key LIMIT 1;
    END""" for name, event, row, condition in (
        ("insert", "INSERT", "NEW", "NEW.owner IS NOT NULL"),
        ("delete", "DELETE", "OLD", "OLD.owner IS NOT NULL"),
        ("update", "UPDATE OF owner, rank, due, queued, history_wait", "NEW", "NEW.owner IS NOT NULL"),
        ("moved", "UPDATE OF owner, rank, due, queued, history_wait", "OLD",
         "OLD.owner IS NOT NULL AND (OLD.owner, OLD.rank) IS NOT (NEW.owner, NEW.rank)"),
    )),
    *(f"""CREATE TRIGGER IF NOT EXISTS gateway_ready_terminal_{event} AFTER {event} ON kept_files
    WHEN {row}.family = 'gateway_request_terminal' BEGIN
        UPDATE gateway_record_lookup SET due = {due}, history_wait = {waiting}
        WHERE family = 'gateway_request_pending' AND key = {row}.key AND owner IS NOT NULL;
    END""" for event, row, due, waiting in (
        ("insert", "NEW", "0.0", "0"), ("delete", "OLD", "source_due", "source_wait"))),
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
    family_changes: dict[str, int | None] | None = None
    db_identity: tuple[int, int] = (0, 0)


class _ThreadTxnState(threading.local):
    def __init__(self) -> None:
        self.conns: dict[str, sqlite3.Connection] = {}
        self.txn_depth: dict[str, int] = {}
        self.after_commits: dict[str, list[Callable[[], None]]] = {}
        self.undone: dict[str, sqlite3.Error] = {}  # SQLite 出错时自己撤掉了整笔：最外层照这个错误报，不能当作写成了
        self.lock_scopes: dict[str, int] = {}
        self.observed_revisions: dict[str, int] = {}
        self.readonly_probes: dict[str, _ReadonlyProbeState] = {}
        self.plain_looks = False  # look() 正在重做那一遍：不再把冷库当成不会变的文件来读
        self.at_work = ""  # 本线程正在连着替这个库的人做事（working_on）


_LOCAL = _ThreadTxnState()


class _GatewayPool(collections.deque[sqlite3.Connection]):
    # 随原连接池一起退役。日志原地回绕时 inode 不变，必须连同本代盐值一起核对。
    confirmed: tuple[tuple[int, int, bytes], int] | None = None


_IDLE_POOLS: dict[str, _GatewayPool] = {}
_GATEWAY_DB_IDENTITIES: dict[str, tuple[int, int]] = {}
# 每个网关库最近一次核对无误的时刻，只读的共用
_GATEWAY_DB_SEEN_AT: dict[str, float] = {}
_USER_REPOS: dict[str, RuntimeRepository] = {}
_ENABLED_ROOTS: dict[str, str] = {}
_ENABLED_FAMILIES: set[str] = set()
_GATEWAY_SCHEMA_READY: set[str] = set()  # 本进程已经建好表的网关库；关掉或换了库时去掉
_CHECKED_LEGACY_FAMILIES: set[str] = set()
# 库文件 -> {类名: (摘要, 指纹)}：只是来读的那一次看过没有旧件，读的时候不占写权，等这个库下一笔写顺带存下。
_PROOFS_WAITING: dict[str, dict[str, tuple[bytes, bytes]]] = {}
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
    step_looks.forget(locked_path_scope)
    try:
        yield
    finally:
        step_looks.forget(locked_path_scope)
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
    # 事务、提交后的回调、连接都按这个路径登记，一律用绝对路径，同一个库才只有一个名字。
    return Path(os.path.abspath(root)) / db_filename_for_scope(scope)


def _root_cache_key(root: Path, scope: KeptScope) -> str:
    return f"{scope}:{root}"


def _family_cache_key(root: Path, family: KeptFileFamily) -> str:
    return f"{family.scope}:{root}:{family.name}"


def _configure_gateway_connection(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA busy_timeout={int(_GATEWAY_SQLITE_TIMEOUT_SECONDS * 1000)}")
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    if page_count == 0:
        conn.execute(f"PRAGMA page_size={_GATEWAY_PAGE_BYTES}")
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn._gateway_page_size = 0


def _gateway_page_size(conn) -> int:
    if not conn._gateway_page_size:
        conn._gateway_page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    return conn._gateway_page_size


def _gateway_log_end(conn, fd: int, size: int) -> tuple[bytes, int, bool]:
    # 3.51 起 NOOP 只读已提交帧数，不在问答线程复制任何页。旧 SQLite 会把未知参数当 PASSIVE。
    header = os.read(fd, 32)
    if len(header) < 32:
        return b"", 0, False
    salt = header[16:24]
    frames = sqlite_pool.committed_wal_frames(conn)
    if frames is not None:
        return salt, frames, True
    # 检查点正忙或旧版没有 NOOP 时，按盐值二分隔开上代尾巴。帧号是 32 位，至多 32 次定位。
    # 大事务撤销后可能留有溢写帧。末帧没有提交标记时仍等磁盘，但不认领这段尾巴。
    stride = _gateway_page_size(conn) + 24
    low, high = 0, min((size - 32) // stride, 0xFFFFFFFF)
    committed = False
    while low < high:
        mid = (low + high + 1) // 2
        os.lseek(fd, 32 + (mid - 1) * stride, os.SEEK_SET)
        frame = os.read(fd, 16)
        if frame[8:] == salt:
            low = mid
            committed = frame[4:8] != b"\x00" * 4
        else:
            high = mid - 1
    return salt, low, committed


def _sync_gateway_wal(
    path: Path, conn, pool: _GatewayPool, full: tuple[int, _FileStamp | None] | None,
) -> bool:
    """已交还写权，仍独占本连接。返回是否要在归还连接后交后台回填。"""
    wal = Path(f"{path}-wal")
    try:
        # FULL 已在提交时同步。小日志不另开文件认领帧，后续 NORMAL 最早会在本代第千帧再同步一次。
        frames = sqlite_pool.committed_wal_frames(conn)
        if (frames is not None and frames < 1000
                and 32 + frames * (_gateway_page_size(conn) + 24) < SQLITE_JOURNAL_SIZE_LIMIT_BYTES):
            return False
        try:
            info = os.stat(wal, follow_symlinks=False)
        except FileNotFoundError:  # absent: 关库时 SQLite 已收完并移除日志。
            return False
        due = info.st_size >= SQLITE_JOURNAL_SIZE_LIMIT_BYTES
        if full is not None:
            # 同值 UPDATE 也会增加 total_changes。看不到本次提交的写入证据，不能替旧帧确认。
            if full[1] is None or _stamp_of(info) == full[1]:
                return due
        elif info.st_size < 32 + 1000 * (_gateway_page_size(conn) + 24):
            return False
        if not _stat_mod.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise NoFollowPathError(f"网关日志不是普通单链接文件：{wal}")
        fd = (open_readonly_file_beneath(wal.parent, (wal.name,)) if _OPEN_BY_DIR_FD
              else os.open(wal, os.O_RDWR | os.__dict__.get("O_NOFOLLOW", 0)))
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise NoFollowPathError(f"网关日志在同步前被替换：{wal}")
            salt, frames, committed = _gateway_log_end(conn, fd, info.st_size)
            generation = (info.st_dev, info.st_ino, salt)
            previous = pool.confirmed
            if full is not None:
                # SQLite 已等过 FULL。取样前若另有连接提交，不能替后来者确认。
                if conn.execute("PRAGMA data_version").fetchone()[0] != full[0]:
                    return due
            else:
                confirmed = previous[1] if previous and previous[0] == generation else 0
                if frames - confirmed < 1000:
                    return due
                os.fsync(fd)
            # 同步期间别的连接可能已经确认了更多帧，迟到的结果不能覆盖它。
            if committed:
                with HISTORY_REPAIR_LOCK:
                    latest = pool.confirmed
                    if latest and latest[0] == generation:
                        frames = max(frames, latest[1])
                    elif latest is not previous:
                        return full is None or due
                    pool.confirmed = generation, frames
            return full is None or due
        finally:
            os.close(fd)
    except (OSError, sqlite3.Error) as exc:  # keep: 业务已提交，保留原日志并立即登记回填，不能重放这笔业务。
        _LOGGER.error("GATEWAY_WAL_SYNC_FAILED path=%s 已提交，同步未确认，交后台回填，请检查磁盘和文件身份：%s", wal, exc)
        return True


def _checkpoint_gateway(path: Path) -> bool | None:
    # 只借已打开的空闲连接。关库或换库后，迟到的通知不能重新建库。
    key = str(path)
    pool = _IDLE_POOLS.get(key)
    if pool is None:
        return
    try:
        conn = pool.pop()
    except IndexError:  # absent: 连接都已借出，留给后续提交或维护。
        return
    reusable = False
    try:
        identity = _GATEWAY_DB_IDENTITIES.get(key)
        if identity is None or _stat_db_identity(path) != identity:
            return
        with sqlite_attempt_busy_timeout(conn, 0):
            complete = sqlite_pool.checkpoint_wal(conn).truncated
        reusable = True
        return complete
    finally:
        if reusable and pool is _IDLE_POOLS.get(key) and len(pool) < _GATEWAY_IDLE_POOL_MAX_COUNT:
            pool.append(conn)
        else:
            conn.close()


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


# LLM: 换库只发生在停机恢复、回退的时候。要写的每次唤醒都核对，绝不写进已经被换掉的旧库；只读的几十个车道和线程共用最近的一次，
#   隔多久由 cache_freshness 的可信时限定，和别处“刚看过就算数”是同一把尺子。
def _verify_gateway_db_identity(root: Path, *, for_write: bool = True) -> bool:
    """每次拿连接之前核对网关库 (dev, ino)，同一次唤醒一次；被换掉时关旧连接、忘掉"哪些类已启用"，返回 True。

    只问"这一类启用了没有"的不核对：启用是单向的，库真被换掉时，接下来的读写在这里就会发现。"""
    db_path = db_path_for_root(root, "gateway")
    db_key = str(db_path)
    if db_key in _LOCAL.conns:
        return False
    recorded = _GATEWAY_DB_IDENTITIES.get(db_key)
    if recorded is None:
        return False
    wakeup = _current_wakeup_token()
    if wakeup is not None:
        if db_key in wakeup.checked:
            return False
    now = time.monotonic()
    if not for_write and now - _GATEWAY_DB_SEEN_AT.get(db_key, now - CACHE_TRUST_AGE_SECONDS) < CACHE_TRUST_AGE_SECONDS:
        return False
    if wakeup is not None:
        wakeup.checked.add(db_key)
    if _stat_db_identity(db_path) == recorded:
        _GATEWAY_DB_SEEN_AT[db_key] = now
        return False
    close_connections(root, scope="gateway")
    return True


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


def _pool_for(db_key: str) -> _GatewayPool:
    pool = _IDLE_POOLS.get(db_key)
    return pool if pool is not None else _IDLE_POOLS.setdefault(db_key, _GatewayPool())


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
    if _verify_gateway_db_identity(db_path.parent, for_write=initialize) and _WRITABLE_PROCESS:
        # 新换上来的可能是空库：先把表建好，这一次读到的就是"没有"，不是报错
        initialize = True
    pool = _pool_for(key)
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
    pool = _pool_for(db_key)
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


# LLM: SQLite 在一个进程里按库共用一份 -shm 登记。先有人以 readonly_shm 打开（上次没正常退出、-shm 还留着时），
#   同进程这时再打开的写连接就全成了只读，写入一直失败到这些连接全部关掉（3.53.1 和 3.55.0 实测）。所以只有从不写库的进程才用它。
# 函数用途: 这个进程只读打开一个库时，能不能连 -shm 也只读。
def may_keep_shm_readonly() -> bool:
    return not _WRITABLE_PROCESS


# LLM: 每天一次的清理要看一个人的库几百眼。一眼一眼地只读打开，每次都重新核对路径、读一遍表结构，一片二十毫秒只够看四五条
#   记录。这段时间里的每一眼都走平常的连接：第一眼时打开，做完归还。还没有库就照旧，不会因为来看一眼把它建出来。
# 函数用途: 本线程接下来连着替一个人做一段后台的活。
@contextmanager
def working_on(root: Path) -> Iterator[None]:
    db_path = db_path_for_root(root, "user")
    if not _WRITABLE_PROCESS or not db_path.exists():
        yield
        return
    before, _LOCAL.at_work = _LOCAL.at_work, str(db_path)
    try:
        with sqlite_connection_scope(True):
            yield
    finally:
        _LOCAL.at_work = before


# 函数用途: 这个人的库现在没有人在用：本进程没有为答他开着它，本线程也不在替他做事。
def _nobody_uses(db_path: Path) -> bool:
    return _LOCAL.at_work != str(db_path) and runtime_connection_served_at(db_path) is None


# LLM: 库已经开在本进程里就借那条连接看，不再打开一次文件；没开着的（冷用户、别的进程）才只读打开，用完即关。
#   借来的取原连接，不经过写门：看的人自己开的 BEGIN 只是读快照，不占写锁。借用不替这个人续期。
# 函数用途: 给一次只读探针一条连接。
def _enter_probe_connection(probe: _ReadonlyProbeState) -> sqlite3.Connection:
    from ..io.readonly_sqlite import _deadline_progress_guard, readonly_sqlite_connection

    enter = probe.stack.enter_context
    if probe.scope == "gateway":
        if str(probe.db_path) in _GATEWAY_DB_IDENTITIES:
            return enter(_borrow_gateway_connection(probe.db_path, initialize=False))
        return enter(readonly_sqlite_connection(
            probe.db_path, blocking=False, deadline=probe.deadline, timeout=0.0, require_private_directory=False,
            stable_wal_snapshot=True, readonly_shm=may_keep_shm_readonly(),
        ))
    if not _LOCAL.plain_looks and _nobody_uses(probe.db_path):
        try:
            return enter(_user_repo(probe.root, writable=False)._runtime_connection(
                deadline=probe.deadline, readonly_shm=may_keep_shm_readonly()))
        except (ProjectionReadUnavailableError, sqlite3.OperationalError) as exc:
            # keep: 正好有人在开或关这个库，改用平常的连接看
            if not _look_met_an_opening(exc):
                raise
    conn = enter(_user_repo(probe.root, writable=True)._kept_read_connection())._connection
    enter(_deadline_progress_guard(conn, probe.deadline, native_timeout=0.0, reused=True, interrupted_out=[False]))
    return conn


def _open_readonly_probe_conn(probe: _ReadonlyProbeState) -> sqlite3.Connection | None:
    if probe.attempted:
        if probe.error is not None:
            raise probe.error
        return probe.conn
    probe.attempted = True
    try:
        info = os.lstat(probe.db_path)
    except FileNotFoundError:  # absent: cold owner has no runtime.db on disk yet
        probe.attempted = False  # 库可能就在这次看的中途建好，下一次问要重新看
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
        probe.conn = _enter_probe_connection(probe)
    except BaseException as exc:
        probe.error = exc
        raise
    return probe.conn


def probe_read_version(root: Path, scope: KeptScope, conn: sqlite3.Connection) -> tuple | None:
    """只读探针跨借用只认本步、同库同连接上的同一版本，不保存连接或未提交的结果。"""
    if not step_looks.in_step() or conn.in_transaction:
        return None
    probe = _in_readonly_probe(root, scope)
    if probe is None or probe.conn is not conn:
        return None
    physical = conn._target if isinstance(conn, SQLiteConnectionLease) else conn
    if not isinstance(physical, sqlite3.Connection) or not type(physical).__weakrefoffset__:
        return None
    # 先取版本再读行。别的连接提交看 data_version，本连接的行和 DDL 分别看改动数和表结构版本。
    versions = conn.execute("SELECT data_version,schema_version FROM pragma_data_version,pragma_schema_version").fetchone()
    return probe.db_identity, ref(physical), conn.total_changes, *versions


def _probe_family_changes_map(probe: _ReadonlyProbeState, name: str) -> dict[str, int | None]:
    if probe.family_changes is None:
        probe.family_changes = {}
    if name in probe.family_changes:
        return probe.family_changes
    conn = _open_readonly_probe_conn(probe)
    if conn is None:
        return probe.family_changes
    version = probe_read_version(probe.root, probe.scope, conn)
    if version is not None:
        previous = step_looks.known_record(_probe_family_changes_map, (version, name))
        if previous is not None:
            probe.family_changes[name] = previous[0]
            return probe.family_changes
    # 工作区各有标记，只查本次要看的一个。零是有效的变更号，缺席另记。
    try:
        row = conn.execute("SELECT changes FROM kept_families WHERE family=? AND enabled=1", (name,)).fetchone()
    except sqlite3.OperationalError as exc:  # absent: 旧库尚未安装标记表。
        if "no such table" not in str(exc):
            raise
        row = None
    change = int(row[0]) if row is not None else None
    probe.family_changes[name] = change
    if version is not None:
        step_looks.remember_record(_probe_family_changes_map, (version, name), (change,))
    return probe.family_changes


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


# LLM: 这个人正被服务时借他停放着的连接，不为一眼另开一次库；没有人在用他时只读打开、看完就关。从不建库，也不延长他的闲置期限。
# 函数用途: 看一眼某个库在同一时刻的样子；库还没有时给 None。
@contextmanager
def readonly_snapshot(
    root: Path, *, scope: KeptScope = "user", deadline: float | None = None,
) -> Iterator[sqlite3.Connection | None]:
    from ..runtime_db.schema import one_read_snapshot

    with readonly_probe_scope(root, scope=scope, deadline=deadline) as look, ExitStack() as snapshot:
        conn = look()
        if conn is not None:
            snapshot.enter_context(one_read_snapshot(conn))
        yield conn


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
    read_scope=nullcontext,
) -> Iterator[sqlite3.Connection]:
    db_path = db_path_for_root(root, scope)
    db_key = str(db_path)
    if scope == "gateway":
        step_looks.forget_records(_gateway_exists)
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
    if db_key not in _USER_REPOS and not os.path.isdir(root):
        from ..runtime_db.schema import nobody_connection

        with nobody_connection() as conn:
            yield conn
        return
    writable = _WRITABLE_PROCESS if writable_hint is None else writable_hint
    if not writable and (not _WRITABLE_PROCESS or _nobody_uses(db_path)):
        with _user_repo(root, writable=False)._runtime_connection(readonly_shm=may_keep_shm_readonly()) as conn:
            yield conn
        return
    repo = _user_repo(root, writable=True)
    with repo._kept_read_connection(read_scope=read_scope) as conn:
        yield conn


# 函数用途: 只有在借用内取完结果的短读才把个人库版本核验和查询放进同一快照。
def read_leaf(root: Path, scope: KeptScope):
    from ..runtime_db.schema import one_read_snapshot

    return _borrow_read_connection(root, scope, read_scope=one_read_snapshot)


@contextmanager
def read_connection(
    root: Path,
    *,
    scope: KeptScope = "gateway",
) -> Iterator[sqlite3.Connection]:
    with _borrow_read_connection(root, scope) as conn:
        yield conn


# LLM: 别的连接打开或关掉这个库时，会独占约 2 毫秒，或者一时只有 -wal 没有 -shm。只读连接不等人，撞上就看不成；
#   平常的连接会等，也会自己把 -shm 建回来。只有会写库的进程能走平常的连接。权限、归属这类拒绝不改道。
# 函数用途: 这次没看成，是不是撞上了别人开库、关库，可以改用平常的连接再看。
def _look_met_an_opening(exc: ProjectionReadUnavailableError | sqlite3.OperationalError) -> bool:
    transient = (exc.retryable if isinstance(exc, ProjectionReadUnavailableError)
                 else classify_sqlite_operational_error(exc) == "bounded_backoff")
    return transient and _WRITABLE_PROCESS


# LLM: 没人在用的库是当成不会变的文件来读的；看的中途有人写完并关库，这一遍读到的全部作废，到最后才知道。
#   会写库的进程就改用平常的连接从头再看一遍，它看得见刚写进去的，也不会再作废。所以 question 只能是只读的活，它可能被做两遍。
# 函数用途: 做一件只读的活；中途撞上别人开库、关库，换平常的连接重做一遍。
def look(question: Callable[[], _Answer]) -> _Answer:
    try:
        return question()
    except (ProjectionReadUnavailableError, sqlite3.OperationalError) as exc:
        # keep: 正好有人在开或关这个库，下面换平常的连接重做
        if _LOCAL.plain_looks or not _look_met_an_opening(exc):
            raise
    _LOCAL.plain_looks = True
    try:
        return question()
    finally:
        _LOCAL.plain_looks = False


def peek(root: Path, question: Callable[[sqlite3.Connection], _Answer], *, scope: KeptScope = "user") -> _Answer:
    """只看一眼就走：能只读打开就只读，不给冷用户留连接和日志文件。"""
    try:
        with _borrow_read_connection(root, scope, writable_hint=False) as conn:
            return question(conn)
    except (ProjectionReadUnavailableError, sqlite3.OperationalError) as exc:
        # keep: 正好有人在开或关这个库，走平常的连接再问一次
        if not _look_met_an_opening(exc):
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
    step_looks.forget_records()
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
        _PROOFS_WAITING.clear()
        _ARCHIVED_ROOTS.clear()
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
        _PROOFS_WAITING.pop(db_key, None)
        cache_key = _root_cache_key(root, item_scope)
        _ENABLED_ROOTS.pop(cache_key, None)
        prefix = f"{item_scope}:{root}:"
        # 别的线程随时在登记新的类：先整份抄下来再挑。直接边看边挑，正好有人登记就报“集合大小变了”，停机后面的几步都不做了。
        for known in (_ENABLED_FAMILIES, _CHECKED_LEGACY_FAMILIES):
            known.difference_update([key for key in known.copy() if key.startswith(prefix)])
        if item_scope == "gateway":
            _ARCHIVED_ROOTS.discard(os.fspath(root))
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
        return _probe_family_changes_map(probe, family.name).get(family.name) is not None
    fam_key = _family_cache_key(root, family)
    if fam_key in _ENABLED_FAMILIES:
        return True
    db_path = db_path_for_root(root, family.scope)
    opened = open_transaction(db_path)
    if opened is not None:
        # 本线程正开着写事务：看到的标记可能还没提交，回滚就不算数，不记进缓存。
        return _query_family_enabled_in_db(opened, family.name, family.scope)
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
    """判断该根是否已有启用标记的类（兼容网关级开关判断）。命中缓存时 0 次系统调用。"""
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
        if open_transaction(db_path) is None:  # 本线程正开着写事务时，看到的标记可能还没提交，不记进缓存
            _ENABLED_ROOTS[cache_key] = str(db_path)
        return True
    return False


# 有归档目录的网关；它只会出现，不会消失。本进程自己第一次建它的时候也先登记在这里，再动库里的行。
_ARCHIVED_ROOTS: set[str] = set()


def note_archive(root: Path) -> None:
    _ARCHIVED_ROOTS.add(os.fspath(root))


# LLM: “没有”只在写数据的那个进程（网关自己）里、只在这一步里算数：归档只由它自己建，建之前先 note_archive，别的线程随即看见；
#   别的进程看不到这个登记，每次都看。
def has_archive(root: Path) -> bool:
    """网关有没有归档目录。"""
    name = os.fspath(root)
    if name in _ARCHIVED_ROOTS:
        return True

    def look() -> bool:
        return os.path.exists(os.path.join(name, "archive"))

    if not (step_looks.once(("archive", name), look) if _WRITABLE_PROCESS else look()):
        return False
    _ARCHIVED_ROOTS.add(name)
    return True


class _LegacyLook:
    """一类旧文件已经在这个写事务里看过、接过。排在最外层提交之后才记到全进程，事务回滚就不算看过。"""

    __slots__ = ("key", "finish", "__weakref__")
    all_seen = True

    def __init__(self, key: str, finish: Callable[[], None]) -> None:
        self.key, self.finish = key, finish

    def __call__(self) -> None:
        self.finish()
        _over_and_done(self)


# 本进程头一次接完、提交以后的收尾还没走完的那些类。收尾走完就划掉；那笔事务撤销了，对象一没，这里也就没有了。
_JUST_TAKEN_OVER: WeakValueDictionary[str, _LegacyLook | _Adoption] = WeakValueDictionary()


# LLM: 收尾走完不能等对象自己消失：出错的现场（日志、异常）可能还拿着它，那样这一类就一直算“别人刚接完”，再也不看剩下的旧文件。
# 函数用途: 收尾走完，把自己从“刚接完”里划掉；同一类后来又接了一次的，不动人家的。
def _over_and_done(finished: _LegacyLook | _Adoption) -> None:
    if _JUST_TAKEN_OVER.get(finished.key) is finished:
        _JUST_TAKEN_OVER.pop(finished.key, None)


# LLM: 两条线程同时要同一类：前一条提交完，等写权的后一条马上就进来了，这时前一条还没来得及记下“都看过了”，旧文件也还在后台慢慢删。
#   后一条要是当成“旧文件又冒出来了”，就会占着写权把几万份逐份重对一遍（12-26 真实主账号上量到 22 秒）。
#   只在自己的写事务里、看到库里已经打了标记以后才问：先看还没走完收尾的，再看都看过了的，前一条正好相反，先记后者再离开前者。
# 函数用途: 等写权的这会儿，本进程另一条线程是不是已经把这一类接完了。
def _taken_over_meanwhile(key: str) -> bool:
    return key in _JUST_TAKEN_OVER or key in _CHECKED_LEGACY_FAMILIES


# 函数用途: 本线程正开着的写事务里是不是已经接过这一类旧文件，接过就等它提交，不再把整个旧目录读一遍。
def _looked_in_this_transaction(root: Path, scope: KeptScope, key: str) -> bool:
    pending = _LOCAL.after_commits.get(str(db_path_for_root(root, scope)), ())
    return any(isinstance(item, (_LegacyLook, _Adoption)) and item.key == key and item.all_seen for item in pending)


def _ensure_family_active(root: Path, family: KeptFileFamily) -> bool:
    """确保指定类可用：已打标则每进程至多巡检一次回退遗留旧文件；未打标仅在会写的进程中当场切换。"""
    probe = _in_readonly_probe(root, family.scope)
    if probe is not None:
        return _probe_family_changes_map(probe, family.name).get(family.name) is not None
    fam_key = _family_cache_key(root, family)
    if fam_key in _ENABLED_FAMILIES or is_family_marked(root, family):
        if (_WRITABLE_PROCESS and fam_key not in _CHECKED_LEGACY_FAMILIES
                and not _looked_in_this_transaction(root, family.scope, fam_key)):
            _reconcile_reappeared_legacy_files(root, family)
        return True
    if not _WRITABLE_PROCESS:
        return False
    if family.scope == "user" and not os.path.isdir(root):
        return True  # 还没有这个人：读到的就是“没有”；第一次真写时才建他的文件夹和库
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


# 函数用途: 个人库的写事务由它自己的护栏开始，核对代际和排队都在那里面。
def _begin_through_fence(conn: RuntimeWriteFence) -> None:
    conn.execute("BEGIN IMMEDIATE")


# 本进程此刻正在替谁转换旧数据：那个人的库。正转着的线程拿着这个库的写权，所以同一个库同时最多一个。
_BEING_TAKEN_OVER: set[str] = set()


# 函数用途: 转换旧数据的这一段里，把这个库记成“正在转”；要在交出写权以前擦掉。
@contextmanager
def _taking_over(root: Path, scope: KeptScope) -> Iterator[None]:
    db_key = str(db_path_for_root(root, scope))
    outermost = db_key not in _BEING_TAKEN_OVER  # 转一类的半路上可能先转另一类：里面那一层不能替外面擦掉
    _BEING_TAKEN_OVER.add(db_key)
    try:
        yield
    finally:
        if outermost:
            _BEING_TAKEN_OVER.discard(db_key)


# LLM: 数据特别多、盘又慢的时候，转一类可能超过数据库统一的等待上限；那不是出错，是活还没干完。报“数据库忙”会让这句话白问。
# 函数用途: 等写权。等满了一次而本进程正在替这个人转换旧数据，就接着等；别的原因照样报忙。
def _begin_when_taken_over(begin: Callable[[Any], object], conn: sqlite3.Connection, db_path: Path) -> None:
    while True:
        converting = str(db_path) in _BEING_TAKEN_OVER
        try:
            begin(conn)
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or not (converting or str(db_path) in _BEING_TAKEN_OVER):
                raise


# 函数用途: 拿到写权再开始；给了 wait_ms 就最多等这么久，等不到报 BlockingIOError，由调用方留到下一次。
def _begin_write(
    conn: sqlite3.Connection,
    db_path: Path,
    wait_ms: int | None,
    *,
    observe_wait: bool = False,
    deadline: float | None = None,
) -> None:
    asked = health_metrics.monotonic() if observe_wait else 0.0
    begin = partial(begin_immediate, deadline=deadline) if isinstance(conn, sqlite3.Connection) else _begin_through_fence
    try:
        if wait_ms is None:
            _begin_when_taken_over(begin, conn, db_path)
            return
        with sqlite_attempt_busy_timeout(conn, wait_ms):
            try:
                begin(conn)
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
                    raise
                raise BlockingIOError(errno.EAGAIN, "another writer holds the database", str(db_path)) from exc
    finally:
        if observe_wait:
            health_metrics.SQLITE_DB_WRITE_WAIT.observe(health_metrics.monotonic() - asked, str(db_path))


# LLM: 磁盘满、读写出错时，SQLite 会自己撤掉整笔。里层把错误报上去，中间要是有人咽下了，最外层再提交就是空的，也不报错；
#   接着去删旧文件、去通知别人，东西就丢了。
# 函数用途: 里层记过“整笔已经被撤”时，最外层在提交之前把原来的错误报出来。
def refuse_undone(db_path: Path) -> None:
    error = _LOCAL.undone.pop(os.path.abspath(db_path), None)
    if error is not None:
        raise error


# 函数用途: 并进外层的那一段出了错：整笔还在就什么都不记，已经被 SQLite 撤掉才记下来。
def note_if_undone(db_path: Path, conn: sqlite3.Connection, error: sqlite3.Error) -> None:
    if not conn.in_transaction:
        _LOCAL.undone[os.path.abspath(db_path)] = error


@contextmanager
def transaction(
    root: Path,
    *,
    scope: KeptScope = "gateway",
    durable: bool = True,
    wait_ms: int | None = None,
    single_record: bool = False,
) -> Iterator[sqlite3.Connection]:
    """合并同一线程内的多次读写为一个事务，嵌套时并入外层；每次写使用 BEGIN IMMEDIATE。

    不能等的调用方传 wait_ms（0 为不等）：别人正在写时报 BlockingIOError；不传就按库的统一设置等。
    single_record 仅用于网关一条记录及其派生行的原子变更，不用于批处理、建表或导入。
    """
    db_path = db_path_for_root(root, scope)
    db_key = str(db_path)
    depth = _LOCAL.txn_depth.get(db_key, 0)
    if depth > 0:
        conn = _LOCAL.conns[db_key]
        if not conn.in_transaction:
            _begin_write(conn, db_path, wait_ms, observe_wait=(scope == "gateway"))
        _LOCAL.txn_depth[db_key] = depth + 1
        try:
            yield conn
        except sqlite3.Error as error:
            note_if_undone(db_path, conn, error)
            raise
        finally:
            if db_key in _LOCAL.conns:  # 外层已经先收尾的不再登记，否则这条线程以后写这个库都会找不到连接
                _LOCAL.txn_depth[db_key] = depth
        return

    durability = SQLiteCommitDurability.PRE_EFFECT if durable else SQLiteCommitDurability.POST_EFFECT
    if scope == "gateway":
        with _gateway_transaction(db_path, durability, wait_ms, single_record) as conn:
            yield conn
        return

    with sqlite_commit_durability(durability), _user_repo(root, writable=True).transaction() as conn:
        _begin_write(conn, db_path, wait_ms)
        _save_waiting_proofs(conn, db_path)
        yield conn


# LLM: 所有人的消息、投递、收尾都写这一个库，飞书那个进程也写它。先在本进程里排队再借连接：排着的人不占连接，
#   也不会有几十个线程同时去抢 SQLite 的锁。排队、借连接、拿写权共用同一份耐心；到点没排到的直接去问一次 SQLite，由它说忙不忙。
# 函数用途: SQLite 提交后先交还写权，再等本次需要的日志同步，最后才执行提交后回调。
@contextmanager
def _gateway_transaction(
    db_path: Path, durability: SQLiteCommitDurability, wait_ms: int | None, single_record: bool,
) -> Iterator[sqlite3.Connection]:
    db_key = str(db_path)
    patience = _GATEWAY_SQLITE_TIMEOUT_SECONDS if wait_ms is None else max(0, wait_ms) / 1000
    deadline = time.monotonic() + patience
    with ExitStack() as lease:
        with sqlite_writer_turn(db_path, patience):
            conn, _ = _checkout_gateway_connection(db_path, initialize=True)
            original = None

            def release() -> None:
                if original is not None and not conn.in_transaction:
                    try:
                        conn.execute(f"PRAGMA temp_store={original}")
                    except sqlite3.Error as exc:  # keep: 本笔已结束，无法还原的连接直接关掉，不影响提交后通知。
                        _LOGGER.warning("GATEWAY_TEMP_RESTORE_FAILED path=%s 已弃用连接，请核对临时库：%s", db_path, exc)
                        conn.close()
                        return
                _release_gateway_connection(db_key, conn)

            lease.callback(release)
            if single_record:
                # 同一页本笔改两次时 SQLite 要为语句回滚留副本。只让这一条的临时副本留在内存，主库 WAL 照常同步。
                original = conn.execute("PRAGMA temp_store").fetchone()[0]
                conn.execute("PRAGMA temp_store=MEMORY")
            pool = _pool_for(db_key)
            conn.execute(f"PRAGMA synchronous={durability.value}")
            _begin_write(conn, db_path, wait_ms, observe_wait=True, deadline=deadline)
            _LOCAL.conns[db_key] = conn
            _LOCAL.txn_depth[db_key] = 1
            after_commits = _LOCAL.after_commits[db_key] = []
            try:
                changes = conn.total_changes
                schema = conn.execute("PRAGMA main.schema_version").fetchone()
                yield conn
                refuse_undone(db_path)
                # DDL 不计入 total_changes。只读和未命中任何行的语句不探测日志。
                wrote = conn.in_transaction and (
                    changes != conn.total_changes or schema != conn.execute("PRAGMA main.schema_version").fetchone()
                )
                full = None
                if wrote and durability is SQLiteCommitDurability.PRE_EFFECT:
                    try:
                        before = _stamp_in(None, Path(f"{db_path}-wal"))
                    except OSError as exc:  # keep: 无法证明新增帧，不推进同步位置；仍按照 FULL 提交。
                        _LOGGER.warning("GATEWAY_WAL_STAT_FAILED path=%s 不提前确认，请检查日志路径：%s", db_path, exc)
                        before = None
                    full = conn.execute("PRAGMA data_version").fetchone()[0], before
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error as exc:  # keep: 撤销失败，退役这条连接，仍上抛业务原错。
                    _LOGGER.warning("GATEWAY_ROLLBACK_FAILED path=%s 关闭本次连接，请核对原事务：%s", db_path, exc)
                    lease.pop_all()
                    conn.close()
                raise
            finally:
                _LOCAL.txn_depth.pop(db_key, None)
                _LOCAL.conns.pop(db_key, None)
                _LOCAL.after_commits.pop(db_key, None)
                _LOCAL.undone.pop(db_key, None)
            if conn.in_transaction:
                try:
                    conn.execute("COMMIT")
                except BaseException:
                    # 提交失败时直接关掉物理连接，SQLite 随之撤销未结束的事务。
                    lease.pop_all()
                    conn.close()
                    raise
        checkpoint = wrote and _sync_gateway_wal(db_path, conn, pool, full)
    if checkpoint:
        sqlite_pool.schedule_wal_checkpoint(db_path, _checkpoint_gateway)
    for callback in after_commits:
        callback()


@contextmanager
def one_commit(
    root: Path, *, scope: KeptScope = "gateway", durable: bool = True, wait_ms: int | None = None,
) -> Iterator[None]:
    """同一步里的多次写合成一笔提交，要么都在，要么都不在；这个根还是旧文件布局时逐件写。"""
    if not is_enabled(root, scope=scope):
        yield
        return
    with transaction(root, scope=scope, durable=durable, wait_ms=wait_ms):
        yield


# 函数用途: 返回本线程正在这个库上开着的写事务连接；没有则返回 None。
def open_transaction(db_path: Path) -> sqlite3.Connection | None:
    return _LOCAL.conns.get(os.path.abspath(db_path))


# 函数用途: 本线程正开着的这笔写事务，是不是还套在更外面的一笔里。
def is_nested_transaction(root: Path, scope: KeptScope = "user") -> bool:
    return _LOCAL.txn_depth.get(str(db_path_for_root(Path(root), scope)), 0) > 1


# LLM: 库的写事务开着时，别的写者（别的线程、别的进程）都进不来，这条记录已经归本线程独占。
#   这时再等它的线程锁，会和“先拿锁、再等写库”的写者互等，一直等到对方的耐心用完；这段时间这个库谁也写不了，排在后面的一起停。
#   先拿了锁的那位随后写入时版本已变，收到 BlockingIOError，按锁忙处理。所以会撞上的地方仍要先取锁、再开写事务，这里只兜底。
# 函数用途: 判断本线程是否正开着这条记录所在库的写事务，是就不必再取这条记录的锁。
def owns_write(path: Path) -> bool:
    if not _LOCAL.conns:
        return False
    ref = resolve_kept_path(path)
    if ref is None:
        return False
    conn = open_transaction(db_path_for_root(ref.root, ref.family.scope))
    if conn is None or not conn.in_transaction:
        return False
    # 这个人的这一类还是独立文件时，库的写权管不住写文件的人，仍要取锁。
    return ref.family.scope == "gateway" or is_family_marked(ref.root, ref.family)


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
        _LOCAL.undone.pop(db_key, None)
        raise
    finally:
        conns.pop(db_key, None)
        depths.pop(db_key, None)
        step_looks.forget(step_looks.database_key(db_key))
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
    step_looks.forget_records(family_name)
    step_looks.forget_records(_gateway_exists)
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


# LLM: 没人看变更号的类（counted=False）只保证“已进库”的标记在，不改它，就不多写一页。新行的版本号用当前时间起头：
#   删掉再建的同名记录，版本也不会倒退到别人手里拿着的旧号。
#   变更号还有一个用处：别人改了原件而定位表没跟上时看得出来。indexed=True 的写者在同一笔里把定位表也写好了，用不着它。
# 函数用途: 在写事务里记下这一类又变了，返回新行版本号的下限；一次写好几行时给出行数，返回第一行的，后面的依次加一。
def _note_row_change_in_tx(conn: sqlite3.Connection, family: KeptFileFamily, indexed: bool = False, rows: int = 1) -> int:
    if family.counted and not indexed:
        return _bump_family_changes_in_tx(conn, family.name, rows) - rows + 1
    step_looks.forget_records(family.name)
    step_looks.forget_records(_gateway_exists)
    conn.execute("INSERT OR IGNORE INTO kept_families(family, enabled, changes) VALUES (?, 1, 0)", (family.name,))
    return time.time_ns()


# 函数用途: 这一类现在的变更号；平时不记的类按行数和最新的版本现算，每次写入两者至少变一个。
def _family_token(conn: sqlite3.Connection, family: KeptFileFamily, changes: int) -> int:
    if family.counted:
        return changes
    rows, newest = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(revision), 0) FROM kept_files WHERE family=?", (family.name,)).fetchone()
    return int.from_bytes(hashlib.blake2b(f"{rows}:{newest}".encode(), digest_size=7).digest())


# LLM: 「没办完」的标记上有部分索引：把没变的标记也写进 SET，SQLite 会把索引项删掉再插一遍，每次更新白写一页。
# 函数用途: 在调用方的写事务里存一行网关记录，返回新版本号；给了 expected 就只覆盖那一版，对不上返回 None。
def _save_gateway_row(
    conn: sqlite3.Connection,
    family: KeptFileFamily,
    key: str,
    payload: bytes,
    mtime_ns: int,
    *,
    expected: int | None = None,
    indexed: bool = False,
) -> int | None:
    pending = int(family.is_pending(payload, conn, key))
    stored = family.stored(payload)
    next_rev = _note_row_change_in_tx(conn, family, indexed)
    saved = conn.execute(
        """UPDATE kept_files SET body=?, mtime_ns=?, revision=MAX(revision + 1, ?)
            WHERE family=? AND key=? AND revision=coalesce(?, revision) RETURNING revision, pending""",
        (stored, mtime_ns, next_rev, family.name, key, expected),
    ).fetchone()
    if saved is None:
        if expected is not None:
            return None
        conn.execute(
            "INSERT INTO kept_files(family, key, body, mtime_ns, revision, pending) VALUES (?, ?, ?, ?, ?, ?)",
            (family.name, key, stored, mtime_ns, next_rev, pending),
        )
    elif saved[1] != pending:
        conn.execute("UPDATE kept_files SET pending=? WHERE family=? AND key=?", (pending, family.name, key))
    _after_gateway_upsert_in_tx(conn, family, key, payload)
    return next_rev if saved is None else int(saved[0])


# 函数用途: 同上，存进这个人自己的库；个人库的行没有「没办完」这一栏。
def _save_user_row(
    conn: sqlite3.Connection,
    family: KeptFileFamily,
    key: str,
    payload: bytes,
    mtime_ns: int,
    *,
    expected: int | None = None,
    indexed: bool = False,
) -> int | None:
    stored = family.stored(payload)
    next_rev = _note_row_change_in_tx(conn, family, indexed)
    saved = conn.execute(
        """UPDATE kept_files SET body=?, mtime_ns=?, revision=MAX(revision + 1, ?)
            WHERE family=? AND key=? AND revision=coalesce(?, revision) RETURNING revision""",
        (stored, mtime_ns, next_rev, family.name, key, expected),
    ).fetchone()
    if saved is not None:
        return int(saved[0])
    if expected is not None:
        return None
    conn.execute(
        "INSERT INTO kept_files(family, key, body, mtime_ns, revision) VALUES (?, ?, ?, ?, ?)",
        (family.name, key, stored, mtime_ns, next_rev),
    )
    return next_rev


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
    with read_leaf(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT body, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    _note_observed_revision(path, int(row[1]))
    return ref.family.plain(row[0])


# 函数用途: 只合并这一步内查阅同一请求的几处去向。持锁、写回和独立探针都重新取行。
def _gateway_look(ref: KeptFileRef) -> bool:
    if ref.family.scope != "gateway" or not ref.family.move_group or not step_looks.in_step():
        return False
    return not (_LOCAL.conns or _LOCAL.readonly_probes or _LOCAL.lock_scopes or held_locks())


def _gateway_places(root: Path, key: str, names: list[str]) -> set[str]:
    with read_leaf(root, "gateway") as conn:
        return {row[0] for row in conn.execute(
            f"SELECT family FROM kept_files WHERE family IN ({','.join('?' * len(names))}) AND key=?",
            (*names, key)).fetchall()}


def gateway_record_in_any(paths: tuple[Path, ...]) -> bool:
    """在同一份最新快照中核对同一请求，未接管的旧目录仍读原件。"""
    refs = []
    for path in paths:
        ref = active_ref(path)
        if ref is not None:
            refs.append(ref)
        elif path.is_file():
            return True
    if not refs:
        return False
    first = refs[0]
    if any(ref.family.scope != "gateway" or ref.root != first.root or ref.key != first.key for ref in refs):
        raise ValueError("核对请求位置需要同一网关和同一请求编号")
    return bool(_gateway_places(first.root, first.key, [ref.family.name for ref in refs]))


# LLM: 一条请求按主键一次查齐在哪几处，只看覆盖索引。答案只供挨着的几眼用，每处只回答一次；中间读写过别的网关记录
#   （见 _borrow_read_connection 和两个登记改动的函数）就作废。正文、停止标记、执行编号永远现读，不从这里带出去。
# 函数用途: 判断一条请求在不在某一处，挨着问的其余几处不再各查一遍。
def _gateway_exists(ref: KeptFileRef, families: Mapping[str, KeptFileFamily], group_id: object | None) -> bool:
    key = group_id, ref.root, ref.family.move_group, ref.key
    places = step_looks.known_record(_gateway_exists, key)
    if places is None or ref.family.name not in places:
        names = [f.name for f in families_for_scope("gateway", families) if f.move_group == ref.family.move_group]
        found = _gateway_places(ref.root, ref.key, names)
        places = {name: name in found for name in names}
        step_looks.remember_record(_gateway_exists, key, places)
    return places.pop(ref.family.name)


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
    whole = tail_bytes is None or ref.family.packed
    if whole:
        columns, params = "body, mtime_ns, revision", ()
    else:
        columns, params = "substr(body, -?, ?), mtime_ns, revision, length(body)", (tail_bytes, tail_bytes)
    with read_leaf(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            f"SELECT {columns} FROM kept_files WHERE family=? AND key=?",
            (*params, ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        return None
    body = ref.family.plain(row[0])
    rev = int(row[2])
    _note_observed_revision(path, rev)
    size = len(body) if whole else int(row[3])
    if whole and tail_bytes is not None:
        body = body[max(0, size - tail_bytes):]
    return body, KeptStat(st_size=size, st_mtime_ns=int(row[1]), revision=rev)


# 函数用途: 一次取回一叠记录的内容和版本，一类一条查询。不归库管的路径不在结果里；归库管而库里没有的是 None。
def read_together(paths: Iterable[Path]) -> dict[Path, tuple[bytes, KeptStat] | None]:
    asked: dict[tuple[Path, str], dict[str, Path]] = {}
    for path in paths:
        ref = active_ref(path)
        if ref is not None:
            asked.setdefault((ref.root, ref.family.name), {})[ref.key] = path
    found: dict[Path, tuple[bytes, KeptStat] | None] = {}
    for (root, name), by_key in asked.items():
        family = FAMILIES[name]
        found.update(dict.fromkeys(by_key.values()))
        with _borrow_read_connection(root, family.scope) as conn:
            rows = conn.execute(
                f"SELECT key, body, mtime_ns, revision FROM kept_files WHERE family=? AND key IN ({','.join('?' * len(by_key))})",
                (name, *by_key),
            ).fetchall()
        for key, stored, mtime_ns, revision in rows:
            body = family.plain(stored)
            found[by_key[key]] = body, KeptStat(len(body), int(mtime_ns), int(revision))
    return found


def read_within(
    path: Path,
    max_bytes: int,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[bytes | None, KeptStat] | None:
    """大小、版本和正文是同一眼看到的；正文超过 max_bytes 就不取，给 None。没有这条记录时整个是 None。"""
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    size = ref.family.size_sql()
    with read_leaf(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            f"SELECT {size}, mtime_ns, revision, CASE WHEN {size}<=? THEN body END FROM kept_files WHERE family=? AND key=?",
            (int(max_bytes), ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        return None
    rev = int(row[2])
    _note_observed_revision(path, rev)
    return (None if row[3] is None else ref.family.plain(row[3])), KeptStat(
        st_size=int(row[0]), st_mtime_ns=int(row[1]), revision=rev)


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
    if ref.family.packed:
        body = read(path, families=families)
        start = start if start <= len(body) else 0
        return body[start:start + limit], start
    with read_leaf(ref.root, ref.family.scope) as conn:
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
    wait_ms: int | None = None,
    indexed: bool = False,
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
    with transaction(ref.root, scope=ref.family.scope, durable=durable, wait_ms=wait_ms) as conn:
        if expected_rev == 0 and conn.execute(
                "SELECT 1 FROM kept_files WHERE family=? AND key=?", (ref.family.name, ref.key)).fetchone() is not None:
            raise BlockingIOError(errno.EAGAIN, "kept_files concurrent creation conflict", str(path))
        save = _save_gateway_row if ref.family.scope == "gateway" else _save_user_row
        new_rev = save(conn, ref.family, ref.key, payload, stamp, expected=expected_rev or None, indexed=indexed)
        if new_rev is None:
            raise BlockingIOError(errno.EAGAIN, "kept_files concurrent revision conflict", str(path))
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
    save = _save_gateway_row if ref.family.scope == "gateway" else _save_user_row
    with transaction(ref.root, scope=ref.family.scope, durable=durable) as conn:
        row = conn.execute(
            "SELECT body FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
        current = ref.family.plain(row[0]) if row is not None else None
        updated = fn(current)
        if not isinstance(updated, (bytes, bytearray)):
            raise TypeError("kept_files.update callback must return bytes")
        payload = bytes(updated)
        new_rev = save(conn, ref.family, ref.key, payload, time.time_ns() if mtime_ns is None else int(mtime_ns))
        after_commit(ref.root, lambda _r=ref.root, _f=ref.family: _mark_family_cached(_r, _f), scope=ref.family.scope)
    _advance_observed_revision(path, new_rev)
    return payload


# LLM: 大批原件由后台收走的这几十秒里，网关已经在干活：一条记录办完了，库里删掉，它的旧文件却还在原处。这时停机再启动，或者退回旧版，
#   会把办完的当成还没办的，再办一次。所以库里删掉哪一条，那一笔提交以后马上把它的原件也收走，不等后台轮到它。
# 函数用途: 在删掉一条记录的写事务里调用：它的原件还排着等收的，提交以后一起收走。
def _original_goes_too(ref: KeptFileRef) -> None:
    older = _ORIGINALS_LEAVING.get(_family_cache_key(ref.root, ref.family))
    if older is not None:
        original = ref.root.joinpath(*ref.family.materialize_relative_path(ref.key))
        after_commit(ref.root, partial(older.retire_one, original), scope=ref.family.scope)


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
        _note_row_change_in_tx(conn, ref.family)
        _original_goes_too(ref)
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
    save = _save_gateway_row if src_ref.family.scope == "gateway" else _save_user_row
    with transaction(src_ref.root, scope=src_ref.family.scope, durable=durable) as conn:
        row = conn.execute(
            "SELECT body, mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (src_ref.family.name, src_ref.key),
        ).fetchone()
        if row is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(src))
        payload = src_ref.family.plain(row[0]) if data is None else bytes(data)
        stamp = (int(row[1]) if data is None else time.time_ns()) if mtime_ns is None else int(mtime_ns)
        if src_ref == dst_ref and data is None and mtime_ns is None:
            return int(row[2])
        new_rev = save(conn, dst_ref.family, dst_ref.key, payload, stamp)
        if src_ref != dst_ref:
            conn.execute("DELETE FROM kept_files WHERE family=? AND key=?", (src_ref.family.name, src_ref.key))
            _note_row_change_in_tx(conn, src_ref.family)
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
    if (ref.family.scope == "gateway" and ref.family.move_group and step_looks.in_step()
            and _LOCAL.lock_scopes and not _LOCAL.conns and not _LOCAL.readonly_probes
            and os.path.abspath(path) not in _LOCAL.lock_scopes and len(held_locks()) == 1):
        return _gateway_exists(ref, families, step_looks.once(locked_path_scope, object))
    if _gateway_look(ref):
        return _gateway_exists(ref, families, None)
    with read_leaf(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        return False
    _note_observed_revision(path, int(row[0]))
    return True


# 函数用途: 一条记录的正文有多少字节；压着存的只读开头写着的长度，不把整条读进来。没有这条返回 None。
def body_size(conn: sqlite3.Connection | RuntimeWriteFence, ref: KeptFileRef) -> int | None:
    row = conn.execute("SELECT rowid, length(body) FROM kept_files WHERE family=? AND key=?",
                       (ref.family.name, ref.key)).fetchone()
    if row is None or not ref.family.packed:
        return None if row is None else int(row[1])
    with conn.blobopen("kept_files", "body", int(row[0]), readonly=True) as body:
        return ref.family.plain_size(body.read(PACKED_HEAD_SIZE_BYTES), int(row[1]))


def stat_file(
    path: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> KeptStat:
    ref = _require_ref(path, families=families)
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    with read_leaf(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            f"SELECT {ref.family.size_sql()}, mtime_ns, revision FROM kept_files WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        _note_observed_revision(path, 0)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    rev = int(row[2])
    _note_observed_revision(path, rev)
    return KeptStat(st_size=int(row[0]), st_mtime_ns=int(row[1]), revision=rev)


stat = stat_file


# 函数用途: 只复用普通查阅。锁下的改写、独立探针和已有事务都按自己的视图重新读。
def record_look(ref: KeptFileRef, look: Callable[[], _Answer]) -> _Answer:
    if _LOCAL.conns or _LOCAL.readonly_probes:
        step_looks.forget_records(ref.family.name)
        return look()
    if _LOCAL.lock_scopes or held_locks():
        # 锁内每次都读实库，解锁后的普通查阅能用刚核过的版本。写入仍立即清掉它。
        step_looks.forget_records(ref.family.name)
    answer = step_looks.known_record(ref.family.name, ref)
    if answer is None:
        answer = look()
        step_looks.remember_record(ref.family.name, ref, answer)
    return answer


# 函数用途: 供每次改写都会推进类变更号的查询缓存判新。锁内仍登记准确的单行版本，供后续条件写。
def lookup_version(path: Path) -> int:
    ref = _require_ref(path)
    if not ref.family.counted or os.path.abspath(os.fspath(path)) in _LOCAL.lock_scopes:
        return stat_file(path).revision
    if _WRITABLE_PROCESS:
        _ensure_family_active(ref.root, ref.family)
    # revision 在大正文后面，旧库为读它会逐页追到末尾。只从主键确认存在，变更号从小表取。
    with read_leaf(ref.root, ref.family.scope) as conn:
        row = conn.execute(
            "SELECT changes FROM kept_families JOIN kept_files USING(family) WHERE family=? AND key=?",
            (ref.family.name, ref.key),
        ).fetchone()
    if row is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    # 类变更号从零起，用负数和缺失的零、单行的正版本区分。
    return -1 - int(row[0])


def change_token(
    directory: Path,
    *,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int | None:
    """返回该类当前的变更代数；未启用或非登记目录返回 None。"""
    resolved = resolve_kept_dir_ref(directory, families=families)
    if resolved is None:
        return None
    probe = _in_readonly_probe(resolved.root, resolved.family.scope)
    if probe is not None:
        changes = _probe_family_changes_map(probe, resolved.family.name).get(resolved.family.name)
        if changes is None:
            return None
        return _family_token(probe.conn, resolved.family, changes)
    if not _ensure_family_active(resolved.root, resolved.family):
        return None
    with read_leaf(resolved.root, resolved.family.scope) as conn:
        row = conn.execute(
            "SELECT changes FROM kept_families WHERE family=?",
            (resolved.family.name,),
        ).fetchone()
        return _family_token(conn, resolved.family, int(row[0]) if row is not None else 0)


def change_tokens(directories: Sequence[Path]) -> tuple[int, ...] | None:
    """同一个库里几类记录的变更代数，一次查齐；有哪个目录还不归库管、或不在同一个库，返回 None。"""
    refs = [active_dir(directory) for directory in directories]
    if None in refs or len({(root, family.scope) for root, family in refs}) != 1:
        return None
    root, first = refs[0]
    names = [family.name for _root, family in refs]
    with read_leaf(root, first.scope) as conn:
        found = dict(conn.execute(
            f"SELECT family, changes FROM kept_families WHERE family IN ({','.join('?' * len(names))})", names).fetchall())
        return tuple(_family_token(conn, family, int(found.get(family.name, 0))) for _root, family in refs)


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
    with read_leaf(resolved.root, resolved.family.scope) as conn:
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
    with read_leaf(root, scope) as conn:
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
    from ..path_access_policy import real_folder_stat

    rel_parts = directory.relative_to(root).parts
    if ".." in rel_parts:
        raise ValueError("directory escapes owner root")
    if (found := real_folder_stat(directory)) is not None:
        return found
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


# 函数用途: 旧目录里还可能有没收进来的文件时才去看它；这个进程已经收干净的类直接当没有，不再逐级核对一遍路径。
def _older_directory_stat(root: Path, family: KeptFileFamily, directory: Path) -> os.stat_result | None:
    if _family_cache_key(root, family) in _CHECKED_LEGACY_FAMILIES:
        return None
    return _verified_legacy_directory_stat(root, directory)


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
        # 本进程接管过整类也挡不住旧版再写。目录是否存在由这一次的磁盘事实决定。
        disk_info = (None if step_looks.missing_directory(resolved.root, directory) else
                     _verified_legacy_directory_stat(resolved.root, directory))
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
            # 原件正在后台收走的类，盘上剩下的都是库里已经有的，不看它，也不为它把整个旧文件夹再对一遍。
            nothing_older = (_family_cache_key(resolved.root, resolved.family) in _ORIGINALS_LEAVING
                             or step_looks.missing_directory(resolved.root, directory))
            disk_info = None if nothing_older else _verified_legacy_directory_stat(resolved.root, directory)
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
                # 没有旧记录的空目录不触发接管。旧版重发的同名记录也要交给原有的两边比新旧逻辑。
                if any(pattern == "*" or fnmatchcase(item, pattern) for item in disk_names):
                    look_again(resolved.root, resolved.family.name, scope=resolved.family.scope)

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
        if _older_directory_stat(ref.root, ref.family, path.parent) is not None:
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
        if _older_directory_stat(ref.root, ref.family, path.parent) is not None:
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
    if include_body:
        return _list_entry_columns(directory, pattern, after, limit, lambda _family: "body",
                                   lambda family, stored: family.plain(stored), families)
    return _list_entry_columns(directory, pattern, after, limit, lambda _family: "X''",
                               lambda _family, _nothing: b"", families)


def list_stats(
    directory: Path, pattern: str = "*", *, families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> tuple[tuple[str, int, int, int], ...]:
    """仅返回匹配的 (叶名, mtime_ns, revision, 正文字节数)，不取正文。"""
    return _list_entry_columns(directory, pattern, "", None, KeptFileFamily.size_sql,
                               lambda _family, size: int(size), families)


def _list_entry_columns(
    directory: Path, pattern: str, after: str, limit: int | None, column: Callable[[KeptFileFamily], str],
    convert: Callable[[KeptFileFamily, Any], _Answer], families: Mapping[str, KeptFileFamily],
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
            sql = (f"SELECT key, mtime_ns, revision, {column(item.family)} FROM kept_files "
                   f"WHERE {' AND '.join(where)} ORDER BY key")
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            for raw_key, mtime_ns, rev, value in conn.execute(sql, params).fetchall():
                leaf = str(raw_key)[len(prefix):]
                if "/" in leaf:
                    continue
                if pattern == "*" or fnmatchcase(leaf, pattern):
                    collected.append((leaf, int(mtime_ns), int(rev), convert(item.family, value)))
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
    with read_leaf(root, scope) as conn:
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


def gateway_queue_counts(root: Path, folders: Mapping[str, Path]) -> dict[str, int] | None:
    """队列间的移动由一次提交完成，首屏也必须在同一条语句中数完各队列。"""
    names = {}
    for label, directory in folders.items():
        ref = resolve_kept_dir_ref(directory)
        if (ref is None or ref.root != root or ref.key_prefix or ref.family.scope != "gateway"
                or ref.family.filename_suffix != ".json" or not _ensure_family_active(root, ref.family)):
            return None
        names[label] = ref.family.name
    with read_leaf(root, "gateway") as conn:
        counts = dict(conn.execute(
            f"SELECT family, COUNT(*) FROM kept_files WHERE family IN ({','.join('?' * len(names))}) GROUP BY family",
            tuple(names.values()),
        ))
    return {label: counts.get(name, 0) for label, name in names.items()}


def marked_gateway_queue_stats(
    conn: sqlite3.Connection, root: Path, directory: Path, *, count_limit: int | None = None,
) -> tuple[int, int | None] | None:
    """只读状态观察：本根已迁的 JSON 队列返回计数及最早 mtime_ns；限行计数不求时间。"""
    refs = resolve_kept_dirs(directory) or ()
    family = next((ref.family for ref in refs if ref.root == root and ref.family.scope == "gateway"
                   and ref.family.filename_suffix == ".json"), None)
    if family is None or not _query_family_enabled_in_db(conn, family.name, "gateway"):
        return None
    if count_limit is not None:
        count = conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM kept_files WHERE family=? LIMIT ?)", (family.name, count_limit),
        ).fetchone()[0]
        return count, None
    return conn.execute(
        "SELECT COUNT(*), MIN(mtime_ns) FROM kept_files WHERE family=?", (family.name,),
    ).fetchone()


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
    plain = bytes if family is None else family.plain
    return tuple((str(r[0]), int(r[1]), int(r[2]), plain(r[3])) for r in rows)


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
    wait_ms: int | None = None,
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
    with transaction(ref.root, scope="gateway", durable=durable, wait_ms=wait_ms) as conn:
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
    wait_ms: int | None = None,
    families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> bool:
    ref = _require_ref(path, families=families)
    with transaction(ref.root, scope=ref.family.scope, durable=durable, wait_ms=wait_ms) as conn:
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
            _note_row_change_in_tx(conn, ref.family)
            _original_goes_too(ref)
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


def read_batch(root: Path, items: Sequence[tuple[str, str]]) -> dict[tuple[str, str], tuple[bytes, int, int]]:
    """同一时刻的一组网关记录，(类, 键) → (正文, 时间, 版本)；没有的不在结果里。"""
    found: dict[tuple[str, str], tuple[bytes, int, int]] = {}
    with _borrow_read_connection(Path(root), "gateway") as conn:
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            for item in items:
                row = conn.execute(
                    "SELECT body, mtime_ns, revision FROM kept_files WHERE family=? AND key=?", item,
                ).fetchone()
                if row is not None:
                    found[item] = (FAMILIES[item[0]].plain(row[0]), int(row[1]), int(row[2]))
        finally:
            if started:
                conn.rollback()
    return found


def revisions(root: Path, items: Sequence[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """这些网关记录现在的版本；没有的不在结果里。"""
    with _borrow_read_connection(Path(root), "gateway") as conn:
        rows = {item: conn.execute("SELECT revision FROM kept_files WHERE family=? AND key=?", item).fetchone()
                for item in items}
    return {item: int(row[0]) for item, row in rows.items() if row is not None}


def delete_batch_cas(root: Path, items: Sequence[tuple[str, str, int]]) -> list[tuple[str, str]]:
    """一笔落盘的提交里删掉这些 (类, 键, 版本)；版本已经变了的留下，返回真正删掉的。"""
    with transaction(Path(root), scope="gateway", durable=True) as conn:
        deleted = [
            (family, key) for family, key, revision in items
            if conn.execute("DELETE FROM kept_files WHERE family=? AND key=? AND revision=?",
                            (family, key, revision)).rowcount
        ]
        for family in dict.fromkeys(family for family, _ in deleted):
            _bump_family_changes_in_tx(conn, family)
    return deleted


def stat_is_regular(info: os.stat_result) -> bool:
    return _stat_mod.S_ISREG(info.st_mode)


# 函数用途: 逐层拒绝链接、重解析点和非目录，一次核验也拿到叶目录的代次。
def _legacy_directory_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):  # absent: 这一级旧目录尚未出现或已被移走。
        return None
    except OSError as exc:
        hold_older(path, exc)
        return None
    # absent: POSIX 的目录没有 Windows 重解析点属性。
    if _stat_mod.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & _stat_mod.FILE_ATTRIBUTE_REPARSE_POINT:
        return info
    return None


# 函数用途: 只按这一类的固定层数下降，通配层列一次，叶目录先不进去。
def _iter_family_legacy_dirs(root: Path, relative_dir: tuple[str, ...]):
    # 函数用途: 同一时刻只保留每个通配层的名字，不积攒每个叶目录的完整 stat。
    def visit(directory, parts, wilds):
        info = _legacy_directory_info(directory)
        if info is None:
            return
        if not parts:
            yield wilds, directory, info
        elif parts[0] != "*":
            yield from visit(directory / parts[0], parts[1:], wilds)
        else:
            try:
                with os.scandir(directory) as entries:
                    names = sorted(entry.name for entry in entries
                                   if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False))
            except FileNotFoundError:  # absent: 本次枚举前旧目录已被移走。
                return
            for name in names:
                yield from visit(directory / name, parts[1:], (*wilds, name))

    return visit(Path(root), relative_dir, ())


# 函数用途: 找出这一层属于该类的普通文件。读不到不能作为没有旧件的证明。
def _legacy_names(directory, family):
    try:
        with os.scandir(directory) as entries:
            return sorted(entry.name for entry in entries
                          if family.matches_name(entry.name) and entry.is_file(follow_symlinks=False))
    except FileNotFoundError:  # absent: 枚举前旧目录已经被移走，不记录它的代次。
        return None
    except (PermissionError, NotADirectoryError) as exc:
        hold_older(directory, exc)
        return None


def _scan_family_legacy_files(root: Path, family: KeptFileFamily) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for wilds, directory, _ in _iter_family_legacy_dirs(root, family.relative_dir):
        for name in _legacy_names(directory, family) or ():
            key = "/".join((*wilds, name)) if wilds else name
            found.append((key, directory / name))
    return found


# LLM: 几万份旧文件每份先造好一个键和一个 Path，要上百 MB；这里只留名字，用到哪一份才造哪一份的。
# 函数用途: 一类旧文件的清单，每一项是（键，路径）；按文件夹存，可以从头再走一遍。
class _OlderNames:
    __slots__ = ("_folders",)

    def __init__(self) -> None:
        self._folders: list[tuple[str, Path, list[str]]] = []

    def add(self, prefix: str, directory: Path, names: list[str]) -> None:
        self._folders.append((prefix, directory, names))

    def __len__(self) -> int:
        return sum(len(names) for _, _, names in self._folders)

    def __iter__(self) -> Iterator[tuple[str, Path]]:
        for prefix, directory, names in self._folders:
            for name in names:
                yield prefix + name, directory / name


# 函数用途: 每类只存一行。整批相同只读行头的摘要，变化时才取连续的指纹核出哪些叶子仍没变。没存过就不用算现在的摘要。
def _legacy_empty_proof(root, family, digest_now):
    current = None

    # 函数用途: 冷户核对旧目录只借只读连接，避免为了已存的证明再安装运行库结构。
    def read_proof(conn):
        nonlocal current
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='kept_legacy_empty' AND type='table'").fetchone():
            return None
        if not conn.execute("SELECT 1 FROM kept_legacy_empty WHERE family=?", (family.name,)).fetchone():
            return None
        current = digest_now()
        return conn.execute("SELECT digest, CASE WHEN digest<>? THEN entries END "
                            "FROM kept_legacy_empty WHERE family=?", (current, family.name)).fetchone()

    try:
        row = peek(root, read_proof, scope=family.scope)
        if row is None or row[0] == current:
            return (current if row is not None else None), set()
        digest, entries = row
        width = len(current)
        if not isinstance(entries, bytes) or len(entries) % width or hashlib.sha256(entries).digest() != digest:
            raise ValueError("旧目录核对摘要不匹配")
        return digest, {entries[i:i + width] for i in range(0, len(entries), width)}
    # keep: 派生记录不可用只多查这一类旧目录，原接管流程仍会核对原件。
    except (OSError, sqlite3.Error, ValueError) as exc:
        _LOGGER.warning("旧目录证明不可用，重新检查 root=%s family=%s error=%s", root, family.name, exc)
        return None, set()


# LLM: 收走原件的那一笔提交以后文件夹才变样，切换当时存的证明马上就对不上；以后每次重启第一个来的都只是读，
#   证明一直没处存，几万个文件的文件夹就次次重列（12-26 真实主账号：重启后第一句话多看 3.9 万个名字）。
# 函数用途: 正好在写就当场留证；只是来读的不去抢写权，先记着，等这个库下一笔写顺带存下。
def _save_legacy_empty_proof(root, family, digest, entries):
    db_path = db_path_for_root(root, family.scope)
    conn = open_transaction(db_path)
    if conn is not None and conn.in_transaction:
        _write_legacy_empty_proof(conn, db_path, family.name, digest, bytes(entries))
    elif family.scope == "user":
        _PROOFS_WAITING.setdefault(str(db_path), {})[family.name] = (digest, bytes(entries))


# 函数用途: 这一笔反正要写，把之前只读时记下的证明一起存了；这一笔要是没提交成，下次重启再列一遍就是。
def _save_waiting_proofs(conn: sqlite3.Connection, db_path: Path) -> None:
    for name, (digest, entries) in _PROOFS_WAITING.pop(str(db_path), {}).copy().items():
        _write_legacy_empty_proof(conn, db_path, name, digest, entries)


def _write_legacy_empty_proof(conn: sqlite3.Connection, db_path: Path, name: str, digest: bytes, entries: bytes) -> None:
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS kept_legacy_empty("
                     "family TEXT PRIMARY KEY,digest BLOB NOT NULL,entries BLOB NOT NULL)")
        conn.execute("INSERT INTO kept_legacy_empty(family,digest,entries) VALUES(?,?,?) "
                     "ON CONFLICT(family) DO UPDATE SET digest=excluded.digest,entries=excluded.entries",
                     (name, digest, entries))
    # keep: 仅省下次逐层枚举用的证明没有写成，下一次仍会核对旧目录。
    except (OSError, sqlite3.Error) as exc:
        if isinstance(exc, sqlite3.Error):
            note_if_undone(db_path, conn, exc)
        _LOGGER.warning("旧目录证明未保存 path=%s family=%s error=%s", db_path, name, exc)


# 函数用途: 切换后的通配目录只复用确实没找到匹配文件的代次。残件能原地修复，永远重新检查。
def _scan_reappeared_legacy_files(root, family):
    from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature

    if not family.wildcard_count:
        return _scan_family_legacy_files(root, family)
    started = time.time_ns()

    # 函数用途: 同一个真实目录、同一个匹配规则且跨过可信窗口，才可复用没有旧件的结论。
    def fingerprint(directory, info):
        signature = cache_stat_signature(info)
        if cache_entry_trustworthy(max(signature[3:]) + time.time_ns() - started):
            identity = (family.name, family.filename_suffix, str(directory), signature)
            return hashlib.sha256(repr(identity).encode()).digest()
        return None

    folders = list(_iter_family_legacy_dirs(root, family.relative_dir))
    if not folders:
        return []
    keys: list[bytes | None] = []

    # 函数用途: 每个文件夹现在的指纹合成的摘要；只在存过证明、要拿来比的时候才算。
    def digest_now() -> bytes:
        keys[:] = [fingerprint(directory, info) for _, directory, info in folders]
        return hashlib.sha256(b"".join(key for key in keys if key)).digest()

    before, known = _legacy_empty_proof(root, family, digest_now)
    current = hashlib.sha256(b"".join(key for key in keys if key)).digest() if keys else None
    if keys and current == before and all(keys):
        return []
    proven = [bool(key) and (before == current or key in known) for key in keys] or [False] * len(folders)
    empty, found = bytearray(), _OlderNames()
    to_list = [directory for (_, directory, _), done in zip(folders, proven, strict=True) if not done]
    # 有的类一个任务一个文件夹，几万个；一个一个列要十几秒，所以和读文件一样请几个读者同时列。
    with closing(older_piles(to_list, lambda pile: [_legacy_names(directory, family) for directory in pile])) as piles:
        listed = chain.from_iterable(piles)
        for n, (wilds, directory, info) in enumerate(folders):
            if proven[n]:
                empty.extend(keys[n])
                continue
            names = next(listed)
            if names:
                found.add("".join(f"{wild}/" for wild in wilds), directory, names)
            elif names is not None:
                key = keys[n] if keys else fingerprint(directory, info)
                observed = _legacy_directory_info(directory) if key else None
                if observed is not None and fingerprint(directory, observed) == key:
                    empty.extend(key)
    digest = hashlib.sha256(empty).digest()
    if empty and digest != before:
        _save_legacy_empty_proof(root, family, digest, empty)
    return found if len(found) else []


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


def _stamp_of(info: os.stat_result) -> _FileStamp:
    return int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns)


# LLM: 几万份旧文件都在同几个文件夹里；读每一份都从头核对着打开它的文件夹，比读文件本身还慢，几个读者还互相等。
#   只在连着处理一批的这段时间里留着上一个文件夹和它上一级的句柄。打开的时候已经逐级核对过，之后这个文件夹被换掉，
#   手里的也还是原来那个。有的类一个任务一个文件夹，几万个都在同一级下面，换文件夹时只多开最后这一级。
# 函数用途: 这个线程连着处理一批旧文件时，手里正打开着的那个文件夹。
class _FolderInHand(threading.local):
    def __init__(self) -> None:
        self.keeping = False
        self.above: str | None = None
        self.above_descriptor: int | None = None
        self.folder: str | None = None
        self.descriptor: int | None = None

    def _close_folder(self) -> None:
        descriptor, self.folder, self.descriptor = self.descriptor, None, None
        if descriptor is not None:
            os.close(descriptor)

    def put_down(self) -> None:
        self._close_folder()
        descriptor, self.above, self.above_descriptor = self.above_descriptor, None, None
        if descriptor is not None:
            os.close(descriptor)

    def take(self, path: Path, folder: str) -> int | None:
        """换到这份旧文件所在的文件夹；上一级还是手里那个，就只从那里往下开一级。"""
        self._close_folder()
        above, name = os.path.split(folder)
        if above != self.above:
            self.put_down()
            found = extract_user_owner_root(path.parts)
            if found is None or len(found[1]) < 3 or not _OPEN_BY_DIR_FD:
                self.descriptor = _open_older_folder(path)
                self.folder = folder
                return self.descriptor
            self.above_descriptor = open_directory_beneath(found[0], found[1][:-2], require_dir_fd=True)
            self.above = above
        if name in ("", ".", ".."):
            raise NoFollowPathError(f"older file is not in a plain folder: {path}")
        self.descriptor = _openat_directory(self.above_descriptor, name)
        self.folder = folder
        return self.descriptor


_FOLDER_IN_HAND = _FolderInHand()


# 函数用途: 这期间本线程接连处理的旧文件，同一个文件夹只打开一次；结束时关掉。
@contextmanager
def _one_folder_after_another() -> Iterator[None]:
    if _FOLDER_IN_HAND.keeping:
        yield
        return
    _FOLDER_IN_HAND.keeping = True
    try:
        yield
    finally:
        _FOLDER_IN_HAND.keeping = False
        _FOLDER_IN_HAND.put_down()


# LLM: 个人的旧文件夹归这个人管，列完以后它可能被换成通向别人文件夹的链接。看、读、删都从这个人的根起逐级不跟随链接
#   打开所在目录，再在目录句柄下按名字做：换成链接的打不开，别人的文件读不进来，也删不掉。
# 函数用途: 打开一份旧文件所在的目录；不在个人目录下、或系统没有目录句柄时给 None，按路径做。
def _open_older_folder(path: Path) -> int | None:
    found = extract_user_owner_root(path.parts)
    if found is None or not found[1] or not _OPEN_BY_DIR_FD:
        return None
    root, rest = found
    return open_directory_beneath(root, rest[:-1], require_dir_fd=True)


# 函数用途: 个人目录下的旧文件给出所在目录的句柄；连着处理一批的时候，下一份还在同一个文件夹就接着用。
@contextmanager
def _older_place(path: Path) -> Iterator[int | None]:
    hand, folder = _FOLDER_IN_HAND, os.path.dirname(path)
    if hand.keeping:
        yield hand.descriptor if hand.folder == folder else hand.take(path, folder)
        return
    descriptor = _open_older_folder(path)
    try:
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _look_in(place: int | None, path: Path) -> os.stat_result:
    return os.stat(path if place is None else path.name, dir_fd=place, follow_symlinks=False)


def _stamp_in(place: int | None, path: Path) -> _FileStamp | None:
    try:
        return _stamp_of(_look_in(place, path))
    except FileNotFoundError:  # absent: 没有这个旧文件，就没有要收走的东西
        return None


def _gone_from(place: int | None, path: Path) -> bool:
    """在看的那个目录里删一份；本来就不在了返回 False。"""
    try:
        os.unlink(path if place is None else path.name, dir_fd=place)
    except FileNotFoundError:  # absent: 这一份（或它的锁文件）早就没有了
        return False
    return True


def _file_stamp(path: Path) -> _FileStamp | None:
    """旧文件此刻的身份：设备、inode、大小、改动时间；不在了是 None。"""
    try:
        with _older_place(path) as place:
            return _stamp_in(place, path)
    except FileNotFoundError:  # absent: 连它所在的文件夹都没有，自然也没有这份旧文件
        return None


def _database_stamp_in(place: int | None, path: Path) -> tuple[_FileStamp | None, ...]:
    extras = (_stamp_in(place, Path(f"{path}{suffix}")) for suffix in ("-wal", "-journal"))
    return _stamp_in(place, path), *(extra if extra is not None and extra[2] else None for extra in extras)


def _database_stamp(path: Path) -> tuple[_FileStamp | None, ...]:
    """旧小库此刻的内容身份：主文件，加上不空的 -wal 和 -journal；只读打开会留下空的 -wal 和 -shm，不算变过。"""
    try:
        with _older_place(path) as place:
            return _database_stamp_in(place, path)
    except FileNotFoundError:  # absent: 连它所在的文件夹都没有
        return None, None, None


# LLM: 内容已经提交在库里，原件只是多余的副本；新版谁也不再看那个文件夹，晚一会儿删完没有人受影响。
#   没删完进程就停了：行都在，下次启动看到残件再收走。只有真有大批旧文件的进程才会有这个线程。
# 函数用途: 一个后台线程，按先后收走大批原件，不让正在等答复的人陪着等。
class _OlderRemover:
    def __init__(self) -> None:
        self._jobs: queue.Queue[Callable[[], None]] = queue.Queue()
        self._started = False

    def waiting(self) -> int:
        return self._jobs.unfinished_tasks

    def later(self, job: Callable[[], None]) -> None:
        self._jobs.put(job)
        if not self._started:
            self._started = True  # 两个人同时来，最多多一个线程，各领各的活
            threading.Thread(target=self._work, name="older-files-away", daemon=True).start()

    def _work(self) -> None:
        for job in iter(self._jobs.get, None):
            with _held_when_bad("older-files-away"), _stays_when_stuck("older-files-away"):
                job()
            del job  # 几十万份原件的名单跟着它；不放手，线程等下一份活时一直占着
            self._jobs.task_done()


_OLDER_REMOVER = _OlderRemover()
# 原件还在后台一份一份收的那些类，和各自的名单；收完就拿掉。
_ORIGINALS_LEAVING: dict[str, OlderFiles] = {}


def originals_waiting() -> int:
    """后台还有几批原件没删完。"""
    return _OLDER_REMOVER.waiting()


# LLM: 原件不在本来就是要的结果；删不掉多半是只读盘、坏盘。抛出去会让后面排着的收尾（叫醒别人、收走别的原件）都不做。
# 函数用途: 收走一份原件；收不走只记一条日志，那份多余的副本留着，下次启动再收。
@contextmanager
def _stays_when_stuck(what: object) -> Iterator[None]:
    try:
        yield
    except OSError as exc:  # keep: 内容已经提交在库里，留下的只是多余的副本；日志写明是哪一份、为什么
        _LOGGER.error("OLDER_SOURCE_HELD source=%s reason=%s: %.300s", what, type(exc).__name__, exc)


# 函数用途: 这条写连接上排着的“提交以后才做的事”；保存点撤掉时，排在保存点以后的要一起撤。
def _awaiting_commit(conn: sqlite3.Connection | RuntimeWriteFence) -> list[Callable[[], None]]:
    for db_key, opened in _LOCAL.conns.items():
        if opened is conn:
            return _LOCAL.after_commits[db_key]
    return conn.after_commits if isinstance(conn, RuntimeWriteFence) else []


# LLM: 看的时候是普通文件，读的时候可能已经被换成链接或另一份文件；换上来的不是他的旧内容，不能接进他的库。
# 函数用途: 读刚才看过的那一份旧文件；中途被换掉就报错，由外面把这一份留在原处。
def _read_what_was_seen(place: int | None, path: Path, seen: os.stat_result) -> bytes:
    flags = os.O_RDONLY | os.__dict__.get("O_NOFOLLOW", 0) | os.__dict__.get("O_CLOEXEC", 0) | os.__dict__.get("O_BINARY", 0)
    try:
        descriptor = os.open(path if place is None else path.name, flags, dir_fd=place)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise NoFollowPathError(f"older file was replaced by a link while it was being read: {path}") from exc
        raise
    with open(descriptor, "rb", buffering=0) as opened:
        now = os.fstat(descriptor)
        if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino):
            raise NoFollowPathError(f"older file was replaced while it was being read: {path}")
        return opened.read()


# LLM: 一个人有几十万份原件，每份留一个 Path 和四个整数要两千字节，几个人一起来就是几个 GB。
#   同一个文件夹的名字只存一次，身份写成一小段字节；用起来仍和“路径 → 身份”的字典一样。
class _SeenFiles(MutableMapping[Path, _FileStamp]):
    """读过的旧文件和它读的时候的身份，按文件夹放着，占的内存少。"""

    __slots__ = ("_folders",)

    def __init__(self) -> None:
        self._folders: dict[str, dict[str, bytes]] = {}

    def __setitem__(self, path: Path, stamp: _FileStamp) -> None:
        folder, name = os.path.split(path)
        self._folders.setdefault(folder, {})[name] = b"%d %d %d %d" % stamp

    def __getitem__(self, path: Path) -> _FileStamp:
        folder, name = os.path.split(path)
        try:
            return tuple(map(int, self._folders[folder][name].split()))
        except KeyError:
            raise KeyError(path) from None

    def __delitem__(self, path: Path) -> None:
        folder, name = os.path.split(path)
        del self._folders[folder][name]

    def __iter__(self) -> Iterator[Path]:
        for folder, names in self._folders.items():
            for name in names:
                yield Path(folder, name)

    def __len__(self) -> int:
        return sum(map(len, self._folders.values()))

    def __repr__(self) -> str:
        return repr(dict(self))


class OlderFiles:
    """搬一份旧存储时读过哪些旧文件、读的时候什么样。提交以后 retire 只收走没再变过的，变过的留到下次再接。"""

    def __init__(self) -> None:
        self._files = _SeenFiles()
        self._databases: dict[Path, tuple[_FileStamp | None, ...]] = {}
        self._afterwards: list[tuple[Callable[[], None], int]] = []
        self._sources: list[OlderFiles] = []
        self._undo: list[tuple[dict[Path, object], Path, object]] | None = None
        self.removed = 0
        self.all_seen = True  # 只接了一部分的改成假：这个进程就不把这一类当成都看过

    def _keep(self, stamps: dict[Path, object], path: Path, stamp: object) -> None:
        if self._undo is not None:
            self._undo.append((stamps, path, stamps.get(path)))
        stamps[path] = stamp

    @contextmanager
    def one_source(self, what: object, conn: sqlite3.Connection | None = None) -> Iterator[None]:
        """单独接一份旧来源。它的内容坏了只影响它自己：撤掉它刚写进库的行，原件不动，记一条日志，然后接着往下走。"""
        outer, self._undo = self._undo, []
        afterwards, sources = len(self._afterwards), len(self._sources)
        waiting = [] if conn is None else _awaiting_commit(conn)
        waited = len(waiting)
        if conn is not None:
            conn.execute("SAVEPOINT older_source")
        try:
            yield
        except OLDER_CONTENT_ERRORS as exc:  # keep: 一份坏的旧来源只影响它自己；它写的行、它排下的收尾一起撤，原件不动
            hold_older(what, exc)
            if conn is not None:
                conn.execute("ROLLBACK TO older_source")
                del waiting[waited:]  # 顺带接进来的别的旧文件也撤了，收走它们原件的那一步不能留下
            for stamps, path, before in reversed(self._undo):
                if before is None:
                    del stamps[path]
                else:
                    stamps[path] = before
            del self._afterwards[afterwards:], self._sources[sources:]
            self._undo = []
        finally:
            if outer is not None:
                outer += self._undo
            self._undo = outer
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
            with _older_place(path) as place:
                info = _look_in(place, path)
                if not stat_is_regular(info):
                    return None
                body = _read_what_was_seen(place, path, info)
        except FileNotFoundError:  # absent: 旧文件在读之前已经被别处删掉，没有内容可接
            return None
        self._keep(self._files, path, _stamp_of(info))
        return body

    def took(self, one: _OlderRecord) -> bool:
        """登记一份由别的读者读好的旧文件；读的时候已经不在了返回 False，没读成就把当时的错抛出来。"""
        if one.fault is not None:
            raise one.fault
        if one.stamp is None:
            return False
        self._keep(self._files, one.path, one.stamp)
        return True

    def stamp(self, path: Path) -> _FileStamp:
        return self._files[path]

    def note_if_before(self, path: Path, moment_ns: int) -> bool:
        """改动时间早于那一刻的旧文件不用读，直接登记；返回登记了没有。"""
        stamp = _file_stamp(path)
        if stamp is None or stamp[3] >= moment_ns:
            return False
        self._keep(self._files, path, stamp)
        return True

    def note(self, path: Path) -> None:
        """登记一份由调用方自己读的旧文件，要在读之前登记。"""
        stamp = _file_stamp(path)
        if stamp is not None:
            self._keep(self._files, path, stamp)

    def mtime_ns(self, path: Path) -> int:
        return self._files[path][3]

    @contextmanager
    def database(self, path: Path, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection | None]:
        """只读打开一份旧小库，里面的查询看到的是同一个时刻；没有这个库时给 None。"""
        stamp = _database_stamp(path)
        if stamp[0] is None:
            yield None
            return
        self._keep(self._databases, path, stamp)
        conn = sqlite3.connect(f"{Path(os.path.abspath(path)).as_uri()}?mode=ro", uri=True, timeout=timeout)
        try:
            conn.execute("BEGIN")
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()  # 到这里才真的打开文件
            if _database_stamp(path) != stamp:
                raise NoFollowPathError(f"older database was replaced while it was being opened: {path}")
            yield conn
        finally:
            conn.close()

    def drop_database(self, path: Path) -> None:
        """登记一份不用读的旧小库（能从别处重建出来的索引），提交以后连同旁边的文件一起收走。"""
        self._keep(self._databases, path, _database_stamp(path))

    def afterwards(self, action: Callable[[], None], *, files: int = 0) -> None:
        """内容提交以后要做的收尾，按登记的先后做；files 是它会收走几份原件。"""
        self._afterwards.append((action, files))

    def holds_nothing(self) -> bool:
        return self.file_count() == 0

    # LLM: 外层是不等落盘的轻量提交时，刚接进来的行还只在系统缓存里；这时删掉原件再断电，两边都没有了。
    #   先补一笔落盘的提交：WAL 里排在它前面的内容一起刷下去。值没变的 UPDATE 一页都不写、也就不落盘，所以真的把计数加一。
    #   这一笔没写成就先不删，下次启动再收。
    # 函数用途: 接进来的内容确实在盘上以后再收走原件。
    def retire_from(self, root: Path, scope: KeptScope, name: str, landed: bool) -> bool:
        if not landed and not self.holds_nothing():
            try:
                with transaction(root, scope=scope, durable=True) as conn:
                    marked = conn.execute("UPDATE kept_families SET changes = changes + 1 WHERE family = ?", (name,)).rowcount
            except sqlite3.Error as exc:  # keep: 用户的那笔写已经提交成功，收尾没写成只是晚一点收走原件
                _LOGGER.warning("OLDER_SOURCE_KEPT_FOR_NOW family=%s reason=%s: %s", name, type(exc).__name__, exc)
                return False
            if not marked:
                _LOGGER.warning("OLDER_SOURCE_KEPT_FOR_NOW family=%s reason=mark_is_gone", name)
                return False
        return self.retire()

    def file_count(self) -> int:
        return (len(self._files) + len(self._databases) + sum(files for _, files in self._afterwards)
                + sum(source.file_count() for source in self._sources))

    # 函数用途: 接进来的内容提交以后当场收走原件，返回收走几份；没能全部收走的，下次再看。
    def go_away(self, root: Path, scope: KeptScope, name: str, landed: bool, key: str) -> int:
        if self.all_seen:
            _CHECKED_LEGACY_FAMILIES.add(key)
        if not self.retire_from(root, scope, name, landed):
            _CHECKED_LEGACY_FAMILIES.discard(key)
        return self.removed

    # LLM: 只给“一份文件一行”的类用：收着的时候库里删掉哪一行，它的原件跟着走（_original_goes_too）。自己建表的存储分不出哪一行来自
    #   哪份文件，一律当场收完再让人用。网关的类在开门以前收完，那时还没有人在等，别的收拾散文件的后台也还没开始。
    # 函数用途: 同上；一个人的原件很多时交给后台慢慢收，这一类当场就算接完，返回零。
    def go_away_in_time(self, root: Path, scope: KeptScope, name: str, landed: bool, key: str) -> int:
        if scope == "gateway" or self.file_count() <= _OLDER_REMOVED_AT_ONCE_COUNT:
            return self.go_away(root, scope, name, landed, key)

        def work() -> None:
            try:
                self.go_away(root, scope, name, landed, key)
            finally:
                del _ORIGINALS_LEAVING[key]

        _ORIGINALS_LEAVING[key] = self
        _CHECKED_LEGACY_FAMILIES.add(key)
        _OLDER_REMOVER.later(work)
        return 0

    # 函数用途: 只收走这一份原件；不在名单上的是没接成的，留在原处。
    def retire_one(self, path: Path) -> None:
        if path in self._files:
            with _stays_when_stuck(path):
                _unlink_legacy_file_and_lock(path, self._files[path])

    def retire(self) -> bool:
        settled = True
        for source in self._sources:
            settled = source.retire() and settled
        with _one_folder_after_another():
            for path, stamp in self._files.items():
                with _stays_when_stuck(path):
                    removed = _unlink_legacy_file_and_lock(path, stamp)
                    settled = removed is not None and settled
                    self.removed += bool(removed)
        for path, stamps in self._databases.items():
            with _stays_when_stuck(path):
                settled = _unlink_older_database(path, stamps) and settled
        for action, _ in self._afterwards:
            with _held_when_bad("afterwards"), _stays_when_stuck("afterwards"):
                action()
        return settled


# 函数用途: 正开着的这笔写事务，提交时会不会等内容真正落盘（synchronous=FULL 或更高）。
def _lands_on_disk(conn: sqlite3.Connection) -> bool:
    return int(conn.execute("PRAGMA synchronous").fetchone()[0]) >= 2


class _Adoption:
    """一份旧存储搬完以后的收尾。排在最外层提交之后，事务回滚就不发生，旧文件还在。"""

    __slots__ = ("key", "place", "older", "landed", "__weakref__")

    def __init__(self, root: Path, scope: KeptScope, name: str, older: OlderFiles, landed: bool) -> None:
        self.key, self.place, self.older, self.landed = f"{scope}:{root}:{name}", (root, scope, name), older, landed

    @property
    def all_seen(self) -> bool:
        return self.older.all_seen

    def __call__(self) -> None:
        _ENABLED_FAMILIES.add(self.key)
        self.older.go_away(*self.place, self.landed, self.key)
        _over_and_done(self)


# LLM: 不是“一个文件一行”、而是自己建表的存储，接手旧小库和旧文件都走这里；标记和小文件的类同在 kept_families，缓存也是同一份。
#   install 在写事务里把旧东西读进自己的表，要能重复执行（first 为假时是旧文件又冒出来了，已有的行不动）；读过的旧文件记进 older。
#   旧东西坏了也照样启用：没接成的原件留在原处，这个进程不再反复去接，下次启动再看一次。有好几份来源的，install 里用
#   older.one_source 一份一份接，坏一份不连累别的。
#   标记生效、收走旧文件都等最外层提交。只读的进程和只读探针不接手。没有旧东西、又只是来读的，不为它写标记。
#   found 返回 None：眼前要用的那一份没有旧的，别的还在外面等着接，这个进程不能当成都看过了。
# 函数用途: 确认一份自己建表的存储在这个人的库里可用；还没接手过旧存储就当场接手。返回 False 表示仍要按旧文件读。
def adopt_tables(
    root: Path,
    name: str,
    *,
    found: Callable[[], bool | None],
    install: Callable[[sqlite3.Connection, bool, OlderFiles], None],
    scope: KeptScope = "user",
    for_write: bool = True,
    wait_ms: int | None = None,
    tables: Sequence[str] = (),
) -> bool:
    key = f"{scope}:{root}:{name}"
    probe = _in_readonly_probe(root, scope)
    if probe is not None:
        return _probe_family_changes_map(probe, name).get(name) is not None
    if scope == "gateway":
        _verify_gateway_db_identity(root)
    if key in _CHECKED_LEGACY_FAMILIES:
        return True
    marked = is_name_marked(root, name, scope=scope)
    if not _WRITABLE_PROCESS:
        return marked
    if _looked_in_this_transaction(root, scope, key):
        return True
    older, has_older, readable = OlderFiles(), True, False
    with older.one_source(name):
        has_older = found()
        readable = True
    if not has_older and (marked or not for_write):
        if marked and has_older is not None:
            after_commit(root, lambda: _CHECKED_LEGACY_FAMILIES.add(key), scope=scope)
        return True
    with transaction(root, scope=scope, durable=bool(has_older), wait_ms=wait_ms) as conn:
        first = not _query_family_enabled_in_db(conn, name, scope)
        if not first and _taken_over_meanwhile(key):
            return True
        for statement in tables:  # 和标记同一笔：库刚被换掉时，绝不留下“已接手”而没有表的新库
            conn.execute(statement)
        if readable:
            with older.one_source(name, conn), _taking_over(root, scope):
                install(conn, first, older)
        conn.execute(
            """INSERT INTO kept_families(family, enabled, changes, switched_ns)
               VALUES (?, 1, 1, ?)
               ON CONFLICT(family) DO UPDATE SET enabled = 1, changes = kept_families.changes + 1""",
            (name, time.time_ns()),
        )
        adoption = _Adoption(root, scope, name, older, _lands_on_disk(conn))
        if first and adoption.all_seen:
            _JUST_TAKEN_OVER[key] = adoption
        after_commit(root, adoption, scope=scope)
    return True


def look_again(root: Path, name: str, *, scope: KeptScope = "user") -> None:
    """旧文件又出现在原处了：忘掉本进程"已经看过"的结论，下一次 adopt_tables 重新接。"""
    _CHECKED_LEGACY_FAMILIES.discard(f"{scope}:{root}:{name}")


# 原件可能刚由另一个写者补回。只在拿到原锁后查缺，最后用同一目录句柄核对文件名。
def retire_empty_lock_at(place: int | None, name: str, inode: int | None = None) -> bool:
    if os.name != "posix":
        return False
    import fcntl

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        # BSD 的 O_EXLOCK 与 flock 共用同一把锁，打开时就尝试取得。
        exclusive = os.O_EXLOCK if sys.platform == "darwin" else 0
        descriptor = os.open(name, flags | exclusive, dir_fd=place)
        try:
            if not exclusive:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:  # 数据库的代次锁叫 <库名>.generation.lock，它的原件就是那个库
                os.stat(name[:-5].removesuffix(".generation"), dir_fd=place, follow_symlinks=False)
            except FileNotFoundError:  # absent: 原件已经移走，接着核对锁文件的身份
                pass
            else:
                return False
            # 同一目录，列出时的 inode 与原子开锁后的名字必须一致。逐件移交或分两步取锁时另核句柄。
            if not exclusive or inode is None:
                inode = os.fstat(descriptor).st_ino
            current = os.stat(name, dir_fd=place, follow_symlinks=False)
            if (current.st_ino != inode or not _stat_mod.S_ISREG(current.st_mode)
                    or current.st_size or current.st_nlink != 1):
                return False
            os.unlink(name, dir_fd=place)
            return True
        finally:
            os.close(descriptor)
    except (FileNotFoundError, BlockingIOError):  # keep: 已收走或正忙，不能等写者
        return False


def _unlink_legacy_file_and_lock(file_path: Path, stamp: _FileStamp) -> bool | None:
    """原件还是读的时候那一份就连同锁文件删掉，返回删没删；变过了不删，返回 None。看和删用同一个目录句柄。"""
    from ..common import json_io

    try:
        with _older_place(file_path) as place:
            # 旧进程仍能在切换提交后用原文件锁发布收尾。不能在核对和删除之间放开它。
            lock = file_path.with_name(file_path.name + ".lock")
            with json_io._locked_file_path(file_path, blocking=False) as fd:
                if (not json_io._descriptor_matches_lock_path(fd, lock, directory_fd=place)
                        or _stamp_in(place, file_path) not in (stamp, None)):
                    return None
                removed = _gone_from(place, file_path)
                if not os.fstat(fd).st_size:
                    os.unlink(str(lock) if place is None else lock.name, dir_fd=place)
                return removed
    except BlockingIOError:  # keep: 原写者正在收尾，原件和锁一起留给下次接管。
        return None
    except FileNotFoundError:  # absent: 连它所在的文件夹都没有了
        return False


def _unlink_older_database(path: Path, stamps: tuple[_FileStamp | None, ...]) -> bool:
    """旧小库还是读的时候那一份就连同旁边的文件删掉；变过了、或登记时没有后来才出现的，不是这一份，不删，返回 False。"""
    try:
        with _older_place(path) as place:
            if _database_stamp_in(place, path) not in (stamps, (None, None, None)):
                return False
            for suffix in ("", "-wal", "-shm", "-journal", ".recovery-intent.json"):
                _gone_from(place, Path(f"{path}{suffix}"))
            for suffix in (".lock", ".generation.lock"):
                retire_empty_lock_at(place, (str(path) if place is None else path.name) + suffix)
    except FileNotFoundError:  # absent: 连它所在的文件夹都没有了
        pass
    return True


# 接旧文件时一叠的份数：一叠读一次、写一次。
_OLDER_PILE_FILES_COUNT = 16  # measured: 12-24 一叠一起写，每份从 0.12 毫秒降到 0.02 毫秒（文件已在缓存里）
# 重看库里的记录时一叠的份数：一叠一条查询。
_ROWS_PER_PILE_COUNT = 128  # measured: 12-26 每叠开头的准备约 0.2 毫秒，摊到 128 份就看不出来；再大，读在前面的占内存
# 同时读旧文件的读者数。
_OLDER_READERS_COUNT = 8  # measured: 12-24 没读过的旧文件每份：1 个读者 0.56–0.67 毫秒，4 个 0.14–0.20，8 个 0.09–0.10
# 读在前面、还没写进库的最多这么多叠；一类旧文件连这么多叠都没有，就不另请读者。
_OLDER_PILES_AHEAD_COUNT = 16  # measured: 12-24 八个读者每人手里一叠、后面再排一叠，写库的一直有活；普通用户一类只有几十份
# 一个人的一类旧文件超过这么多份，接进库以后就由后台线程去删，不让他等。
_OLDER_REMOVED_AT_ONCE_COUNT = 1000  # measured: 12-24 删一份连同锁文件，Linux 0.1 毫秒，Mac 0.2–0.6 毫秒：一千份不到一秒


class _OlderRecord(NamedTuple):
    """读好、压好、还没写进库的一份旧文件。stamp 为空是读的时候它已经不在了；body 只在要看内容的类里有；fault 是没读成的原因。"""

    key: str
    path: Path
    stamp: _FileStamp | None = None
    body: bytes = b""
    stored: bytes = b""
    fault: Exception | None = None


def _read_older_pile(family: KeptFileFamily, pile: Iterable[tuple[str, Path]]) -> list[_OlderRecord]:
    seen, got = OlderFiles(), []
    with _one_folder_after_another():
        for key, path in pile:
            try:
                body = seen.read(path)
            except OLDER_CONTENT_ERRORS as exc:  # keep: 一份读不了只影响它自己；错误跟着它交回去，接的人记日志、留原件
                got.append(_OlderRecord(key, path, fault=exc))
                continue
            if body is None:
                got.append(_OlderRecord(key, path))
            else:
                got.append(_OlderRecord(key, path, seen.stamp(path), body if family.looks_inside else b"", family.stored(body)))
    return got


class TakeOverStopped(Exception):
    """网关要停了，或者这个人开口了：手上这一类先不接，写到一半的整笔撤掉，旧文件原样留着，以后再接。"""


class _Leaving(threading.local):
    asked: Callable[[], bool] | None = None


_LEAVING = _Leaving()


# 函数用途: 这个线程接旧数据的这段时间里，每写完一叠问一次要不要停；要停就抛出 TakeOverStopped。
@contextmanager
def leave_when(asked: Callable[[], bool]) -> Iterator[None]:
    before, _LEAVING.asked = _LEAVING.asked, asked
    try:
        yield
    finally:
        _LEAVING.asked = before


def _leave_if_asked() -> None:
    if _LEAVING.asked is not None and _LEAVING.asked():
        raise TakeOverStopped


# LLM: 老用户一类就有几万份，旧文件多半不在系统缓存里，一份一份读要等几十秒，而这几十秒里他的库一直锁着。
#   读者只读旧文件、旧小库，不碰正在写的数据库；顺序不变，读在前面还没写的最多 _OLDER_PILES_AHEAD_COUNT 叠，不会全堆在内存里。
# 函数用途: 把一长串旧东西读出来，一叠一叠按原来的顺序交回；多的时候请几个读者同时读。read 收一叠、交回读好的一叠。
def older_piles(
    items: Iterable[_Older], read: Callable[[tuple[_Older, ...]], _ReadPile], *, size: int | None = None,
) -> Iterator[_ReadPile]:
    piles = batched(items, size or _OLDER_PILE_FILES_COUNT)
    ahead = list(islice(piles, _OLDER_PILES_AHEAD_COUNT + 1))
    if len(ahead) <= _OLDER_PILES_AHEAD_COUNT:
        for pile in ahead:
            _leave_if_asked()
            yield read(pile)
        return
    # 每一叠用一个空的上下文：来接手的这个请求自己的期限、它正借着的连接，都不带给读者。
    with ThreadPoolExecutor(_OLDER_READERS_COUNT, thread_name_prefix="older-files") as readers:
        waiting = collections.deque(readers.submit(contextvars.Context().run, read, pile) for pile in ahead)
        while waiting:
            _leave_if_asked()
            yield waiting.popleft().result()
            waiting.extend(readers.submit(contextvars.Context().run, read, pile) for pile in islice(piles, 1))


# LLM: 读者各用自己的只读连接，看到的是最近一次提交，不搬旧文件、不写库，所以不会反过来等正在写库的线程。
#   没提交的行他们看不到，这笔事务里已经改过的他们看到的是旧样子；调用方要么核对版本，要么确认这笔事务还没改过，
#   读者说没有的、读不懂的，一律在自己的事务里再看一遍才算数，漏看才不会变成丢行。
# 函数用途: 接手一份旧索引时，把库里的几万条记录重看一遍：请几个读者同时看，按原来的顺序交回。look 收一叠，交回同样多份看到的。
def rows_side_by_side(
    root: Path, items: Iterable[_Older], look: Callable[[tuple[_Older, ...]], Sequence[_ReadPile]],
) -> Iterator[tuple[_Older, _ReadPile]]:
    here = db_path_for_root(root, "user")

    def look_at(pile: tuple[_Older, ...]) -> list[tuple[_Older, _ReadPile]]:
        if open_transaction(here) is not None:  # 份数少，没有另请读者：就用这个事务自己的连接看
            return list(zip(pile, look(pile), strict=True))
        with working_on(root), readonly_probe_scope(root, scope="user"):
            return list(zip(pile, look(pile), strict=True))

    with closing(older_piles(items, look_at, size=_ROWS_PER_PILE_COUNT)) as piles:
        yield from chain.from_iterable(piles)


# LLM: 哪一份读不懂，只撤它自己那一行，原件留着，别的照常接。不看内容的类除了读不会再出错，一叠一起写；
#   要看内容的类，每一份还要算待办标记、改索引，可能单独失败，仍一份一份写。
# 函数用途: 第一次切换时把一类旧文件全部接进库，返回接了几份。
def _insert_switched_family_rows(
    conn: sqlite3.Connection, family: KeptFileFamily, items: Iterable[tuple[str, Path]], older: OlderFiles,
) -> int:
    imported = 0
    with closing(older_piles(items, partial(_read_older_pile, family))) as piles:
        for pile in piles:
            if not family.looks_inside:
                imported += _insert_older_pile(conn, family, pile, older)
                continue
            for one in pile:
                with older.one_source(one.path, conn):
                    if older.took(one):
                        imported += _insert_older_record(conn, family, one)
    return imported


def _insert_older_pile(conn: sqlite3.Connection, family: KeptFileFamily, pile: list[_OlderRecord], older: OlderFiles) -> int:
    good = []
    for one in pile:
        with older.one_source(one.path):
            if older.took(one):
                good.append(one)
    if not good:
        return 0
    first_rev = _note_row_change_in_tx(conn, family, rows=len(good))
    return conn.executemany(
        "INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision) VALUES (?, ?, ?, ?, ?)",
        [(family.name, one.key, one.stored, one.stamp[3], first_rev + n) for n, one in enumerate(good)],
    ).rowcount


def _insert_older_record(conn: sqlite3.Connection, family: KeptFileFamily, one: _OlderRecord) -> int:
    next_rev = _note_row_change_in_tx(conn, family)
    added = conn.execute(
        "INSERT OR IGNORE INTO kept_files(family, key, body, mtime_ns, revision, pending) VALUES (?, ?, ?, ?, ?, ?)",
        (family.name, one.key, one.stored, one.stamp[3], next_rev, int(family.is_pending(one.body, conn, one.key))),
    ).rowcount
    if added:
        _after_gateway_upsert_in_tx(conn, family, one.key, one.body)
    return added


# LLM: 坏库里抢救出来的行和升级时读旧文件走同一条路：定位表、“没办完”的标记跟着一起建好，新库里已经有的不动。
# 函数用途: 把 (类, 键, 库里的内容, 改动时间) 放进网关的新库，返回放回了几条；看不懂的那一条跳过并记日志。
def put_back_rows(
    root: Path, rows: Iterable[tuple[str, str, bytes, int]], *, families: Mapping[str, KeptFileFamily] = FAMILIES,
) -> int:
    known = {family.name: family for family in families_for_scope("gateway", families)}
    older, back = OlderFiles(), 0
    with transaction(root, scope="gateway", durable=True) as conn:
        for name, key, stored, mtime_ns in rows:
            if name not in known:
                continue
            with older.one_source(f"{name}/{key}", conn):
                body = known[name].plain(stored)
                for whole in body.splitlines() if key.endswith(".jsonl") else (body,):
                    json.loads(whole)  # 一条记录可能只剩前半截，库自己看不出来；残缺的不放回去
                back += _insert_older_record(conn, known[name], _OlderRecord(key, Path(root), (0, 0, 0, mtime_ns), body, stored))
    return back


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
    already_marked = meanwhile = False
    try:
        with transaction(root, scope=family.scope, durable=True) as conn:
            if _query_family_enabled_in_db(conn, family.name, family.scope):
                already_marked, meanwhile = True, _taken_over_meanwhile(fam_key)
                def _mark_already_committed() -> None:
                    _mark_family_cached(root, family)
                after_commit(root, _mark_already_committed, scope=family.scope)
            else:
                older = OlderFiles()
                with _taking_over(root, family.scope):
                    imported = _insert_switched_family_rows(conn, family, _scan_reappeared_legacy_files(root, family), older)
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
                landed = _lands_on_disk(conn)
                def _finish_switch() -> None:
                    _mark_family_cached(root, family)
                    if _crash_hook is not None:
                        _crash_hook("after_marker")
                    if _crash_hook is not None:
                        _crash_hook("before_unlink")
                    removed_box[0] = older.go_away_in_time(root, family.scope, family.name, landed, fam_key)
                look = _JUST_TAKEN_OVER[fam_key] = _LegacyLook(fam_key, _finish_switch)
                after_commit(root, look, scope=family.scope)
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_switch_error(family, exc)

    if already_marked:
        if not meanwhile:
            _reconcile_reappeared_legacy_files(root, family)
        return {"imported": 0, "removed": 0}

    return {"imported": imported, "removed": removed_box[0]}


# LLM: 切换那一刻没读成的旧文件（没有权限、内容坏）原件一直留在原处，后来能读了，改动时间仍早于切换时刻，和没删干净的残件长得一样。
#   已有行只和那一行比，读入到切换之间旧进程仍可能写入。库里没有、切换以后又动过的（改了内容，或者刚改好权限）接进来；库里没有、也没动过的，
#   分不清是没接成，还是接过以后这条记录被删了：原件留着不动，记一条日志，既不删也不放回。
# 函数用途: 切换以后又看到旧文件时逐份处理，返回接了几份；登记进 older 的提交以后收走，没登记的留在原处。
def _merge_reappeared_rows_in_tx(
    conn: sqlite3.Connection, family: KeptFileFamily, items: Iterable[tuple[str, Path]], older: OlderFiles,
) -> int:
    updated = 0
    switched = conn.execute("SELECT switched_ns FROM kept_families WHERE family=?", (family.name,)).fetchone()
    switched_ns = int(switched[0]) if switched is not None and switched[0] is not None else 0
    save = _save_gateway_row if family.scope == "gateway" else _save_user_row
    claims = family.relative_dir[-1] == "background_claims"
    for key, path in items:
        row = conn.execute("SELECT mtime_ns FROM kept_files WHERE family=? AND key=?", (family.name, key)).fetchone()
        if row is None and _untouched_since(path, switched_ns):
            _LOGGER.error("OLDER_SOURCE_HELD source=%s reason=no_row_and_older_than_switch", path)
            continue
        if row is not None and not claims and older.note_if_before(path, row[0]):
            continue  # 库里这一行严格更新，旧件不必重读。
        with older.one_source(path, conn):
            body = older.read(path)
            if body is None:
                continue
            modified = older.mtime_ns(path)
            if row is not None and modified <= row[0]:
                stored, = conn.execute("SELECT body FROM kept_files WHERE family=? AND key=?", (family.name, key)).fetchone()
                previous = family.plain(stored)
                if previous == body:
                    continue
                if claims:
                    from ..conversation.store_claims import _FINISH_STATUSES

                    # 同一次领取的收尾不能被续租覆盖，文件系统时间精度不足以判定先后。
                    current, incoming = json.loads(previous), json.loads(body)
                    if not (isinstance(current, dict) and isinstance(incoming, dict)
                            and current.get("status") == "running" and incoming.get("status") in _FINISH_STATUSES
                            and incoming.get("claim_id") and incoming["claim_id"] == current.get("claim_id")
                            and incoming.get("thread_id") == current.get("thread_id")):
                        raise ValueError(f"领取内容冲突，保留原件供核对 family={family.name} key={key}")
                elif modified == row[0]:
                    raise ValueError(f"修改时间相同但正文不同，保留原件供核对 family={family.name} key={key}")
                else:
                    continue
            save(conn, family, key, body, modified)
            updated += 1
    return updated


def _untouched_since(path: Path, moment_ns: int) -> bool:
    """这份旧文件从那一刻起内容和权限都没再动过。"""
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 列完目录以后它已经被别处收走，后面读它时按没有处理
        return False
    return max(info.st_mtime_ns, info.st_ctime_ns) < moment_ns


def _reconcile_reappeared_legacy_files(root: Path, family: KeptFileFamily) -> int:
    """标记已存在时每进程每类检查一次旧目录：早于切换时刻的残文件只删不导入，晚于切换时刻且比行新则覆盖导入。"""
    fam_key = _family_cache_key(root, family)
    if not _scan_reappeared_legacy_files(root, family):
        after_commit(root, _LegacyLook(fam_key, lambda: _CHECKED_LEGACY_FAMILIES.add(fam_key)), scope=family.scope)
        return 0
    updated = 0
    with transaction(root, scope=family.scope, durable=True) as conn:
        if _taken_over_meanwhile(fam_key):
            return 0
        # 在写事务里重新列、重新读：另一个线程刚切换完并删掉的记录，不会被先前读到的旧文件带回来。
        older = OlderFiles()
        updated = _merge_reappeared_rows_in_tx(conn, family, _scan_reappeared_legacy_files(root, family), older)
        landed = _lands_on_disk(conn)
        after_commit(root, _LegacyLook(fam_key, partial(
            older.go_away_in_time, root, family.scope, family.name, landed, fam_key)), scope=family.scope)
    return updated


# 函数用途: 这个人的这一类还有旧文件留在原处，就现在接进他的库；找到第一份就知道有没有。
def take_over_family(root: Path, family: KeptFileFamily) -> None:
    folders = _iter_family_legacy_dirs(root, family.relative_dir)
    if any(_legacy_names(directory, family) for _, directory, _ in folders):
        _ensure_family_active(root, family)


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


# LLM: 导回的位置上本来就有一份：当年没接成、一直留着的，或者刚接好、还没来得及收走的。旧版要用的是库里这一份；
#   原件改名留在旁边，不盖掉，也不因为它拒绝退回——一份对不上的原件不能把所有人都挡在新版里。
# 函数用途: 把写回位置上的原件连同它旁边的附属文件改名放到旁边；folder 是另外放到哪个文件夹。
def set_aside(dest: Path, *, beside: Sequence[str] = (), folder: Path | None = None) -> None:
    aside = f"{(folder or dest.parent) / dest.name}.older-{uuid.uuid4().hex[:8]}"
    for suffix in ("", *beside):
        if os.path.lexists(f"{dest}{suffix}"):
            os.rename(f"{dest}{suffix}", f"{aside}{suffix}")
    _LOGGER.error("OLDER_SOURCE_DIFFERS source=%s kept_as=%s", dest, aside)


# 函数用途: 导回以前，把同名而内容不同的原件改名放到旁边；内容相同的不动。
def _set_aside_different(dest: Path, body: bytes) -> None:
    try:
        if body.startswith(dest.read_bytes()):  # 一样，或者原处那份整个都在库里这一份的开头：盖过去不丢东西
            return
    except FileNotFoundError:  # absent: 原来的位置上没有旧件，直接把库里这一份写回去
        return
    except OSError as exc:  # keep: 读不了的旧件也不能盖掉，和内容不同的一样改名放在旁边
        _LOGGER.warning("OLDER_SOURCE_UNREADABLE source=%s reason=%s", dest, type(exc).__name__)
    set_aside(dest)


# 退回旧版写回小文件时，一叠的份数：一叠一起落盘一次。
_BACK_PILE_FILES_COUNT = 1024  # measured: 12-26 见 write_back；再大，一叠的正文占内存，也不再更快
# 同时写回的线程数。
_BACK_WRITERS_COUNT = 8  # measured: 12-26 见 write_back


# 函数用途: 写好一份临时文件，内容和修改时间都放好，还没有等它落盘。
def _back_beside(dest: Path, body: bytes, mtime_ns: int) -> Path:
    tmp, whole = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp", False
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(body)
        os.utime(tmp, ns=(mtime_ns, mtime_ns))
        whole = True
        return tmp
    finally:
        if not whole:  # 多半是盘满了，半份也占着地方
            tmp.unlink(missing_ok=True)


# 函数用途: 等一份写好的文件落盘；写坏了在这里报错。
def _settle(tmp: Path) -> None:
    fd = os.open(tmp, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# LLM: 用得久的人退回旧版要写回几十万份。写一份等一次磁盘，一个人就要十几分钟，几十个人就是几个钟头，这段时间谁都用不了。
#   所以一叠一起写成临时文件，Linux 上先让系统把这一叠一次全部落盘，再逐份确认（这时已经没有要等的），确认完才换上正式的名字。
#   每一份都是内容先落盘、再改名，和一份一份写时一样；断电留下的只会是没改名的临时文件，库里的行还在，再导一次就好。
# 函数用途: 把一串“位置、内容、修改时间”写回成文件，交回写了哪些；调用方在这以后才能删库里的行。
def write_back(files: Iterable[tuple[Path, bytes, int]]) -> list[Path]:
    written: list[Path] = []
    folders: set[Path] = set()
    with ThreadPoolExecutor(_BACK_WRITERS_COUNT, thread_name_prefix="files-back") as writers:
        for pile in batched(files, _BACK_PILE_FILES_COUNT):
            for folder in {dest.parent for dest, _, _ in pile} - folders:
                ensure_private_dir(folder)
                folders.add(folder)
            begun, moved = [writers.submit(_back_beside, *one) for one in pile], 0
            try:
                beside = [one.result() for one in begun]
                if sys.platform == "linux":  # 只有 Linux 的 sync 会等到真的写完；别处逐份等也不慢
                    os.sync()
                for _ in writers.map(_settle, beside):
                    continue
                for tmp, (dest, body, _) in zip(beside, pile, strict=True):
                    _set_aside_different(dest, body)
                    tmp.replace(dest)
                    written.append(dest)
                    moved += 1
            finally:
                for one in begun[moved:]:
                    if one.exception() is None:
                        one.result().unlink()
    for folder in folders:
        _sync_parent_dir(folder)
    return written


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
        rows = conn.execute("SELECT family, key, body, mtime_ns FROM kept_files ORDER BY family, key") if has_rows else ()

        def originals() -> Iterator[tuple[Path, bytes, int]]:
            for family_name, key, stored, mtime_ns in rows:
                family = families[str(family_name)]
                yield dest_root.joinpath(*family.materialize_relative_path(str(key))), family.plain(stored), int(mtime_ns)

        written = write_back(originals())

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
