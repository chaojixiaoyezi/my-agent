"""子代理 owner 级整批容量预留：跨项目统计活跃孩子，在根创建锁之前用 owner 短事务原子预留整批名额。"""

# 原预留账本与项目索引之间按运行身份交接。先提交保守占用，再提交本地投影；
# 最后按令牌收敛，进程退出留下的令牌由后台以本地已提交状态恢复。
from __future__ import annotations

import atexit
import hashlib
import heapq
import json
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache, partial
from itertools import islice
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar
from weakref import WeakValueDictionary

from ....common import host_identity
from ....common.heartbeat import process_start_time, start_time_relation, windows_process_alive
from ....common.json_io import (
    locked_json_path,
    write_private_json_file_atomic_unlocked,
)
from ....common.nofollow_fs import _supports_dir_fd, read_bytes_beneath
from ....common.opaque_id import validate_opaque_id
from ....common.process_identity import linux_process_exited
from ....concurrency.lock_order import LockLevel, held_locks
from ....contracts.owner_capacity_residual import (
    OWNER_CAPACITY_DATABASE_NAME,
    UNSUPERVISED_ACTIVE_RUNS_ISSUE,
    UNSUPERVISED_LISTED_IDS,
    owner_capacity_directory,
)
from ....io.bounded_directory import (
    directory_generation,
    directory_page,
    native_directory_cursor_supported,
)
from ....io.sqlite_pool import nonblocking_sqlite_checkout
from ....observability import health_metrics
from ....runtime_db.schema import RuntimeWriteFence
from ....runtime_errors import RecoverableRuntimeError
from ....user_space import kept_files
from ....user_space.kept_file_families import extract_user_owner_root
from ...coordination import (
    holds_any_creation_guard,
    subagent_creation_guard,
    try_subagent_creation_guard,
)
from ...models import SUBAGENT_ENDED_STATUSES, task_status_in
from ...process_control import is_pid_alive
from ...runner_session_liveness import has_fresh_runner_session
from .run_index import (
    CAPACITY_INVENTORY_CONTRIBUTORS,
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
    _reparse_point,
)

# 整批预留的租期：过期后、且在其根创建锁内核实从未发表，才可被别的 owner 事务回收。
_OWNER_RESERVATION_LEASE_SECONDS = 300
# owner 预留短事务等待 owner 锁的上限；超时按账本忙碌拒绝，本批未启动。
_OWNER_CAPACITY_LOCK_WAIT_SECONDS = 5
# 库存维护每次提交固定页，过期核验也有独立的单轮上限。
_MIGRATION_PAGE = 64
# 容量投影库的日志回收目标，WAL 超过该字节数时由维护尝试检查点。
_OWNER_CAPACITY_JOURNAL_SIZE_LIMIT_BYTES = 4 * 1024 * 1024
# 项目容量来源无变化时按秒推迟重验，避免重复读写同一未决记录。
_PROJECT_DEFERRAL_RECHECK_SECONDS = 60
# 子代理所有者容量发现及其维护切片的时间预算。
_DISCOVERY_TICK_SECONDS = 0.05
# 子代理所有者容量发现单轮最多推进的分页数量。
_DISCOVERY_TICK_PAGES = 4
# 一次所有者容量回收检查处理的过期预约数量上限。
_RECLAIM_BATCH = 16
logger = logging.getLogger(__name__)
_LEDGER_NAME = "ledger.json"
# 所有者子代理容量账本允许读取的最大字节数。
_OWNER_CAPACITY_MAX_LEDGER_BYTES = 2 * 1024 * 1024
# 当前线程正在提交的本批预留；锁内重新准备时容量快照不把自己的预留再算一遍。
_BOUND_RESERVATION: ContextVar[str] = ContextVar("subagent_owner_reservation", default="")
# 跨库结算时把 .run-index 已提交的 outbox 版本传给 settle_capacity_changes，并回传已在 capacity.sqlite3 确认的版本。
_SETTLEMENT_VERSIONS: ContextVar[dict[str, int] | None] = ContextVar("subagent_capacity_settlement_versions", default=None)
_SETTLEMENT_CONFIRMED: ContextVar[dict[str, int] | None] = ContextVar("subagent_capacity_settlement_confirmed", default=None)
_PRE_STAGE_COLLECTOR: ContextVar[list[tuple[str, str, str]] | None] = ContextVar(
    "subagent_capacity_pre_stage_collector", default=None,
)
# 他进程预暂存意图的过期时长（秒）：超过后即使该进程仍存活也不再视为进行中。
_PRE_STAGE_STALE_SECONDS = 30.0
# 已删除占位的版本墓碑保留期：超过该窗口且确认无在途维护快照与未决 outbox 时才分批清理。
_TOMBSTONE_RETENTION_SECONDS = 300.0
_STAGE_VERSIONS: ContextVar[dict[str, int] | None] = ContextVar("subagent_capacity_stage_versions", default=None)
_STAGE_PRUNE_EPOCH: ContextVar[tuple[str, int] | None] = ContextVar(
    "subagent_capacity_stage_prune_epoch", default=None,
)
_IN_FLIGHT_INTENTS_LOCK = threading.Lock()
_IN_FLIGHT_INTENTS: dict[tuple[str, str, str], int] = {}
_ACTIVE_SNAPSHOTS_LOCK = threading.Lock()
_ACTIVE_CAPACITY_SNAPSHOTS: dict[str, int] = {}
_RECLAIM_SWEEP_LOCK = threading.Lock()
_RECLAIM_SWEEP_STATE: OrderedDict[Path, tuple[str, bool]] = OrderedDict()
# 过期预留清扫跟踪表最多保留的 owner 目录游标条目数，避免长跑无界增长。
_RECLAIM_SWEEP_STATE_MAX_ENTRIES = 256
_HEALTH_LOCK = threading.Lock()


def _initial_health_state() -> dict[str, object]:
    return {
        "generation_migrations": 0,
        "reconciled_prior_gen_runs": 0,
        "settled_vanished_projects": 0,
        "reclaimed_expired_reservations": 0,
        "reclaimed_expired_slots": 0,
        "reclaim_skipped_busy": 0,
        "reclaim_skipped_partial_ids": 0,
        "stuck_incomplete_projects": 0,
        "last_maintenance_at": None,
    }


_HEALTH_STATE: dict[str, object] = _initial_health_state()


def _bump_health(increments: dict[str, int]) -> None:
    if not increments:
        return
    with _HEALTH_LOCK:
        for key, delta in increments.items():
            if delta:
                _HEALTH_STATE[key] = int(_HEALTH_STATE.get(key) or 0) + int(delta)


def _set_health(updates: dict[str, object]) -> None:
    if not updates:
        return
    with _HEALTH_LOCK:
        _HEALTH_STATE.update(updates)


def owner_capacity_health_snapshot() -> dict[str, object]:
    """零 I/O 读取本进程子代理 owner 容量维护及回收健康计数，供 /status 健康段展示。"""
    with _HEALTH_LOCK:
        return dict(_HEALTH_STATE)


health_metrics.register_health_provider("execution", "subagent_owner_capacity", owner_capacity_health_snapshot)


@contextmanager
def _bind_settlement_versions(versions: dict[str, int], confirmed: dict[str, int]):
    t_ver = _SETTLEMENT_VERSIONS.set(versions)
    t_conf = _SETTLEMENT_CONFIRMED.set(confirmed)
    try:
        yield
    finally:
        _SETTLEMENT_CONFIRMED.reset(t_conf)
        _SETTLEMENT_VERSIONS.reset(t_ver)


@contextmanager
def _bind_stage_versions(versions: dict[str, int] | None):
    token = _STAGE_VERSIONS.set(versions)
    try:
        yield
    finally:
        _STAGE_VERSIONS.reset(token)


@contextmanager
def _bind_stage_prune_epoch(epoch: tuple[str, int] | None):
    token = _STAGE_PRUNE_EPOCH.set(epoch)
    try:
        yield
    finally:
        _STAGE_PRUNE_EPOCH.reset(token)


@contextmanager
def _track_capacity_snapshot(project: str):
    with _ACTIVE_SNAPSHOTS_LOCK:
        _ACTIVE_CAPACITY_SNAPSHOTS[project] = _ACTIVE_CAPACITY_SNAPSHOTS.get(project, 0) + 1
    try:
        yield
    finally:
        with _ACTIVE_SNAPSHOTS_LOCK:
            count = _ACTIVE_CAPACITY_SNAPSHOTS.get(project, 0)
            if count <= 1:
                _ACTIVE_CAPACITY_SNAPSHOTS.pop(project, None)
            else:
                _ACTIVE_CAPACITY_SNAPSHOTS[project] = count - 1


@contextmanager
def _bind_pre_stage_collector(collector: list[tuple[str, str, str]]):
    token = _PRE_STAGE_COLLECTOR.set(collector)
    try:
        yield
    finally:
        _PRE_STAGE_COLLECTOR.reset(token)


def _register_in_flight_intent(intent) -> list[tuple[str, str, str]]:
    _, project, _, token, changes = intent
    keys = [(project, run_id, token) for run_id in changes]
    if not keys:
        return []
    with _IN_FLIGHT_INTENTS_LOCK:
        for key in keys:
            _IN_FLIGHT_INTENTS[key] = _IN_FLIGHT_INTENTS.get(key, 0) + 1
    return keys


def _unregister_in_flight_intent(keys: list[tuple[str, str, str]]) -> None:
    if not keys:
        return
    with _IN_FLIGHT_INTENTS_LOCK:
        for key in keys:
            count = _IN_FLIGHT_INTENTS.get(key, 0)
            if count <= 1:
                _IN_FLIGHT_INTENTS.pop(key, None)
            else:
                _IN_FLIGHT_INTENTS[key] = count - 1


def _is_in_flight_pre_stage(
    project: str, run_id: str, token: str, intent_pid: int, intent_at: float, now: float,
) -> bool:
    if not token:
        return False
    with _IN_FLIGHT_INTENTS_LOCK:
        if (project, run_id, token) in _IN_FLIGHT_INTENTS:
            return True
    if intent_pid <= 0 or intent_pid == os.getpid():
        return False
    if intent_at > 0 and (now - intent_at) >= _PRE_STAGE_STALE_SECONDS:
        return False
    return is_pid_alive(intent_pid)


def _defer_capacity_settlement(index, error: Exception) -> None:
    from ....io.sqlite_pool import sqlite_checkout_may_wait

    logger.warning("subagent capacity settlement deferred: %s", type(error).__name__)
    if not sqlite_checkout_may_wait():
        return
    directory = getattr(index, "capacity_directory", None)
    if directory is None:
        directory = _capacity_for_workspace(index.workspace.resolve())
    if directory is not None:
        _start_owner_capacity_maintenance(directory, ensure_followup=True)


class OwnerCapacityUnavailable(RuntimeError):
    """owner 级预留账本不可读、owner 锁忙或项目过多；不能当成零占用。"""

    error_code = "OWNER_CAPACITY_UNAVAILABLE"
    retryable = True


# 类用途: 一条已写入 owner 账本的整批预留，供锁内核验与释放引用。
@dataclass(frozen=True)
class OwnerCapacityReservation:
    reservation_id: str
    directory: Path
    workspace: str
    count: int
    expires_at: float


# 类用途: 一次 owner 短事务的裁决：是否整批预留，以及裁决时的 owner 级占用事实。
@dataclass(frozen=True)
class OwnerCapacityDecision:
    admitted: bool
    reservation: OwnerCapacityReservation | None
    # 本批之前的 owner 级占用：已提交活跃数、待核实库存的上界和未发表的预留名额。
    owner_active: int
    # owner_active 中尚未发表的预留名额。
    reserved: int
    # 本事务按“租期已过且核实从未发表”回收的名额。
    reclaimed: int
    # 各 owner 级上限剩余量的最小值。
    available: int


# LLM: 无 owner home（本地非托管）时没有跨项目 owner 范围，返回 None 由调用方沿用原项目内容量。
# 函数用途: 返回 owner 级子代理容量账本目录。
def owner_capacity_dir(manager: object) -> Path | None:
    workspace = getattr(getattr(manager, "home_paths", manager), "owner_workspace_dir", None)
    if not isinstance(workspace, str | Path) or not str(workspace).strip():
        owner_home = getattr(manager, "owner_home_dir", "")
        if not isinstance(owner_home, str | Path) or not str(owner_home).strip():
            return None
        workspace = Path(owner_home) / "workspace"
    return owner_capacity_directory(workspace)


def _workspace_key(workspace: str | Path) -> str:
    return str(Path(workspace).resolve())


OWNER_CAPACITY_V2_DATABASE_NAME = "capacity.v2.sqlite3"
_CAP_FAMILY_NAME = "owner_capacity_index"
_CAP_ENABLED_ROOTS: set[str] = set()

_UNIFIED_CAP_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS cap_projects (
    path TEXT PRIMARY KEY,
    generation TEXT NOT NULL,
    complete INTEGER NOT NULL DEFAULT 0,
    after_run TEXT NOT NULL DEFAULT '',
    retirement_registered INTEGER NOT NULL DEFAULT 0,
    issue TEXT NOT NULL DEFAULT '',
    capacity_slots INTEGER,
    capacity_seeded INTEGER NOT NULL DEFAULT 0,
    inventory_after INTEGER NOT NULL DEFAULT 0,
    inventory_slots INTEGER NOT NULL DEFAULT 0,
    inventory_complete_basis INTEGER NOT NULL DEFAULT 0,
    prune_epoch INTEGER NOT NULL DEFAULT 0,
    pruned_version_floor INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cap_projects_incomplete ON cap_projects(complete, path);
CREATE INDEX IF NOT EXISTS idx_cap_projects_retirement ON cap_projects(path) WHERE retirement_registered=1;
CREATE INDEX IF NOT EXISTS idx_cap_projects_unproven ON cap_projects(path) WHERE capacity_slots IS NULL;
CREATE TABLE IF NOT EXISTS cap_occupancy (
    project TEXT NOT NULL,
    run_id TEXT NOT NULL,
    active INTEGER NOT NULL,
    generation TEXT NOT NULL,
    intent TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    intent_pid INTEGER NOT NULL DEFAULT 0,
    intent_at REAL NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    tombstone_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(project, run_id)
);
CREATE INDEX IF NOT EXISTS idx_cap_occupancy_active ON cap_occupancy(active, project, run_id);
CREATE INDEX IF NOT EXISTS idx_cap_occupancy_intents ON cap_occupancy(project, run_id) WHERE intent IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_cap_occupancy_active_key ON cap_occupancy(project, run_id) WHERE active=1;
CREATE INDEX IF NOT EXISTS idx_cap_occupancy_tombstones ON cap_occupancy(deleted, tombstone_at) WHERE deleted=1;
CREATE TABLE IF NOT EXISTS cap_active_total (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1),
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cap_residual_total (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1),
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cap_coverage (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1),
    complete INTEGER NOT NULL,
    verified_after TEXT NOT NULL,
    discovery_generation TEXT NOT NULL DEFAULT '',
    discovery_cursor TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cap_maintenance_progress (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1),
    after_project TEXT NOT NULL,
    retry_pass INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cap_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cap_ledger (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1),
    payload TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS trg_cap_occupancy_active_ins
AFTER INSERT ON cap_occupancy WHEN NEW.active=1
BEGIN
    UPDATE cap_active_total SET value=value+1 WHERE only_row=1;
END;
CREATE TRIGGER IF NOT EXISTS trg_cap_occupancy_active_del
AFTER DELETE ON cap_occupancy WHEN OLD.active=1
BEGIN
    UPDATE cap_active_total SET value=value-1 WHERE only_row=1;
END;
CREATE TRIGGER IF NOT EXISTS trg_cap_occupancy_active_upd
AFTER UPDATE OF active ON cap_occupancy WHEN OLD.active!=NEW.active
BEGIN
    UPDATE cap_active_total SET value=value+NEW.active-OLD.active WHERE only_row=1;
END;
CREATE TRIGGER IF NOT EXISTS trg_cap_projects_residual_ins
AFTER INSERT ON cap_projects WHEN coalesce(NEW.capacity_slots, 0) > 0
BEGIN
    UPDATE cap_residual_total SET value=value+NEW.capacity_slots WHERE only_row=1;
END;
CREATE TRIGGER IF NOT EXISTS trg_cap_projects_residual_del
AFTER DELETE ON cap_projects WHEN coalesce(OLD.capacity_slots, 0) > 0
BEGIN
    UPDATE cap_residual_total SET value=value-OLD.capacity_slots WHERE only_row=1;
END;
CREATE TRIGGER IF NOT EXISTS trg_cap_projects_residual_upd
AFTER UPDATE OF capacity_slots ON cap_projects
WHEN coalesce(OLD.capacity_slots, 0) != coalesce(NEW.capacity_slots, 0)
BEGIN
    UPDATE cap_residual_total
    SET value=value+coalesce(NEW.capacity_slots, 0)-coalesce(OLD.capacity_slots, 0)
    WHERE only_row=1;
END;
"""

_LEGACY_CAP_SCHEMA_DDL = """
PRAGMA auto_vacuum=INCREMENTAL;
CREATE TABLE IF NOT EXISTS projects (
    path TEXT PRIMARY KEY, generation TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
    after_run TEXT NOT NULL DEFAULT '', retirement_registered INTEGER NOT NULL DEFAULT 0,
    issue TEXT NOT NULL DEFAULT '',
    capacity_slots INTEGER,
    capacity_seeded INTEGER NOT NULL DEFAULT 0,
    inventory_after INTEGER NOT NULL DEFAULT 0,
    inventory_slots INTEGER NOT NULL DEFAULT 0,
    inventory_complete_basis INTEGER NOT NULL DEFAULT 0,
    prune_epoch INTEGER NOT NULL DEFAULT 0,
    pruned_version_floor INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS projects_incomplete ON projects(complete, path);
CREATE INDEX IF NOT EXISTS projects_retirement_registered ON projects(path) WHERE retirement_registered=1;
CREATE INDEX IF NOT EXISTS projects_capacity_unproven ON projects(path) WHERE capacity_slots IS NULL;
CREATE TABLE IF NOT EXISTS occupancy (
    project TEXT NOT NULL, run_id TEXT NOT NULL, active INTEGER NOT NULL,
    generation TEXT NOT NULL, intent TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    intent_pid INTEGER NOT NULL DEFAULT 0,
    intent_at REAL NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    tombstone_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(project, run_id)
);
CREATE INDEX IF NOT EXISTS occupancy_active ON occupancy(active, project, run_id);
CREATE INDEX IF NOT EXISTS occupancy_intents ON occupancy(project, run_id) WHERE intent IS NOT NULL;
CREATE INDEX IF NOT EXISTS occupancy_capacity_active_key ON occupancy(project, run_id) WHERE active=1;
CREATE INDEX IF NOT EXISTS occupancy_tombstones ON occupancy(deleted, tombstone_at) WHERE deleted=1;
CREATE TABLE IF NOT EXISTS active_total (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1), value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS residual_total (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1), value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS coverage (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1), complete INTEGER NOT NULL,
    verified_after TEXT NOT NULL, discovery_generation TEXT NOT NULL DEFAULT '',
    discovery_cursor TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS capacity_maintenance_progress (
    only_row INTEGER PRIMARY KEY CHECK(only_row=1), after_project TEXT NOT NULL,
    retry_pass INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
PRAGMA user_version=4;
"""


def _install_unified_cap_schema(db) -> None:
    db.executescript(_UNIFIED_CAP_SCHEMA_DDL)
    _ensure_cap_singletons_in_tx(db)


def install_legacy_cap_schema(db: sqlite3.Connection) -> None:
    """仅供 1208 回滚导出建旧无前缀 capacity 表结构，主路径不调用。"""
    db.executescript(_LEGACY_CAP_SCHEMA_DDL)


def _cap_file_stat_sig(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:  # absent: 该旧容量文件尚未创建或已被清理。
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _owner_root_for_capacity_dir(directory: Path) -> Path | None:
    extracted = extract_user_owner_root(Path(os.path.abspath(directory)).parts)
    if extracted is None:
        return None
    return extracted[0]


def _is_cap_family_marked(owner_root: Path) -> bool:
    key = str(owner_root)
    if key in _CAP_ENABLED_ROOTS:
        return True
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return False
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1").fetchone() is None:
            return False
        row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (_CAP_FAMILY_NAME,)).fetchone()
    if row is not None and int(row[0]) == 1:
        _CAP_ENABLED_ROOTS.add(key)
        return True
    return False


def _is_cap_lazy_empty(directory: Path) -> bool:
    owner_root = _owner_root_for_capacity_dir(directory)
    if owner_root is None:
        return False
    if _is_cap_family_marked(owner_root):
        return False
    if os.path.exists(directory / OWNER_CAPACITY_DATABASE_NAME) or os.path.exists(directory / _LEDGER_NAME):
        return False
    candidate_dirs = (owner_root / "workspaces", Path(directory).parent.parent / "workspaces")
    for workspaces_dir in candidate_dirs:
        try:
            with os.scandir(workspaces_dir) as entries:
                for entry in entries:
                    if entry.is_symlink() or _reparse_point(entry.stat(follow_symlinks=False)):
                        return False
                    if entry.is_dir(follow_symlinks=False) and os.path.lexists(os.path.join(entry.path, "subagents")):
                        return False
        except FileNotFoundError:  # absent: 该 owner 尚未创建该 workspaces 目录。
            pass
        except OSError:  # keep: 目录无法扫描时保守退出懒空态并走完整检查。
            return False
    return True


def _clear_cap_enabled_cache(root: Path | None = None) -> None:
    if root is None:
        _CAP_ENABLED_ROOTS.clear()
        return
    _CAP_ENABLED_ROOTS.discard(str(root))


kept_files.register_close_hook(_clear_cap_enabled_cache)


class _ScopedCapConnection:
    """封装 owner runtime.db 或内存只读快照连接，直接执行统一 cap_* SQL，不做正则改写。"""

    def __init__(self, conn: sqlite3.Connection, *, read_snapshot: bool = False) -> None:
        self._conn = conn
        self._read_snapshot = read_snapshot
        self._started_read_tx = False

    def execute(self, sql: str, parameters=()):
        if sql.strip().upper() == "BEGIN":
            if self._conn.in_transaction:
                return self._conn.execute("SELECT 1")
            self._started_read_tx = True
            if self._read_snapshot and isinstance(self._conn, RuntimeWriteFence):
                return self._conn._connection.execute("BEGIN")
            return self._conn.execute("BEGIN")
        return self._conn.execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters):
        return self._conn.executemany(sql, seq_of_parameters)

    def executescript(self, sql: str):
        return self._conn.executescript(sql)

    def finish_read_snapshot(self) -> None:
        if self._started_read_tx and self._conn.in_transaction:
            raw = self._conn._connection if isinstance(self._conn, RuntimeWriteFence) else self._conn
            raw.execute("ROLLBACK")
            self._started_read_tx = False


def _unlink_legacy_capacity_files(
    directory: Path,
    *,
    expected_db_sig: tuple[int, int, int, int] | None,
    expected_ledger_sig: tuple[int, int, int, int] | None,
) -> None:
    targets: list[str] = []
    if expected_db_sig is not None:
        cur = _cap_file_stat_sig(directory / OWNER_CAPACITY_DATABASE_NAME)
        if cur == expected_db_sig:
            targets.extend((
                OWNER_CAPACITY_DATABASE_NAME,
                f"{OWNER_CAPACITY_DATABASE_NAME}-wal",
                f"{OWNER_CAPACITY_DATABASE_NAME}-shm",
                f"{OWNER_CAPACITY_DATABASE_NAME}-journal",
            ))
        elif cur is not None:
            logger.warning("OWNER_CAPACITY_LEGACY_DB_CHANGED_SKIP_UNLINK dir=%s", directory)
    if expected_ledger_sig is not None:
        cur = _cap_file_stat_sig(directory / _LEDGER_NAME)
        if cur == expected_ledger_sig:
            targets.extend((_LEDGER_NAME, f"{_LEDGER_NAME}.lock"))
        elif cur is not None:
            logger.warning("OWNER_CAPACITY_LEGACY_LEDGER_CHANGED_SKIP_UNLINK dir=%s", directory)
    for name in targets:
        try:
            (directory / name).unlink()
        except FileNotFoundError:  # absent: 该旧容量侧车或锁文件本就不存在。
            pass


def _ensure_cap_singletons_in_tx(conn) -> None:
    conn.execute("INSERT OR IGNORE INTO cap_active_total(only_row, value) VALUES (1, 0)")
    conn.execute("INSERT OR IGNORE INTO cap_residual_total(only_row, value) VALUES (1, 0)")
    conn.execute(
        "INSERT OR IGNORE INTO cap_coverage(only_row, complete, verified_after, discovery_generation, discovery_cursor) "
        "VALUES (1, 0, '', '', '')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO cap_maintenance_progress(only_row, after_project, retry_pass) VALUES (1, '', 0)"
    )


def _read_legacy_cap_snapshot(legacy_db: Path) -> tuple[tuple[int, int, int, int] | None, dict[str, object]]:
    """在写锁之外只读拍摄旧 capacity.sqlite3 一致快照，避免持 runtime.db 写锁读外部旧库。"""
    sig = _cap_file_stat_sig(legacy_db)
    if sig is None:
        return None, {}
    uri = legacy_db.absolute().as_uri() + "?mode=ro"
    if not Path(f"{legacy_db}-wal").exists() and not Path(f"{legacy_db}-shm").exists() and not Path(f"{legacy_db}-journal").exists():
        uri += "&immutable=1"
    src = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        src.execute("BEGIN")
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        snapshot: dict[str, object] = {}
        if "projects" in tables:
            cols = {row[1] for row in src.execute("PRAGMA table_info(projects)")}
            select_cols = [
                "path", "generation", "complete", "after_run", "retirement_registered", "issue",
                "capacity_slots" if "capacity_slots" in cols else "NULL",
                "capacity_seeded" if "capacity_seeded" in cols else "0",
                "inventory_after" if "inventory_after" in cols else "0",
                "inventory_slots" if "inventory_slots" in cols else "0",
                "inventory_complete_basis" if "inventory_complete_basis" in cols else "0",
                "prune_epoch" if "prune_epoch" in cols else "0",
                "pruned_version_floor" if "pruned_version_floor" in cols else "0",
            ]
            snapshot["projects"] = src.execute(f"SELECT {','.join(select_cols)} FROM projects").fetchall()
        else:
            snapshot["projects"] = []
        if "occupancy" in tables:
            cols = {row[1] for row in src.execute("PRAGMA table_info(occupancy)")}
            select_cols = [
                "project", "run_id", "active", "generation", "intent",
                "version" if "version" in cols else "0",
                "intent_pid" if "intent_pid" in cols else "0",
                "intent_at" if "intent_at" in cols else "0",
                "deleted" if "deleted" in cols else "0",
                "tombstone_at" if "tombstone_at" in cols else "0",
            ]
            snapshot["occupancy"] = src.execute(f"SELECT {','.join(select_cols)} FROM occupancy").fetchall()
        else:
            snapshot["occupancy"] = []
        snapshot["coverage"] = (
            src.execute("SELECT complete,verified_after,discovery_generation,discovery_cursor FROM coverage LIMIT 1").fetchone()
            if "coverage" in tables else None
        )
        snapshot["maintenance_progress"] = (
            src.execute("SELECT after_project,retry_pass FROM capacity_maintenance_progress WHERE only_row=1").fetchone()
            if "capacity_maintenance_progress" in tables else None
        )
        snapshot["meta"] = src.execute("SELECT key,value FROM meta").fetchall() if "meta" in tables else []
        return sig, snapshot
    finally:
        src.close()


def _write_cap_snapshot_into_conn(conn, snapshot: dict[str, object]) -> None:
    _ensure_cap_singletons_in_tx(conn)
    projects = snapshot.get("projects") or []
    if projects:
        conn.executemany(
            "INSERT OR REPLACE INTO cap_projects("
            "path,generation,complete,after_run,retirement_registered,issue,"
            "capacity_slots,capacity_seeded,inventory_after,inventory_slots,inventory_complete_basis,"
            "prune_epoch,pruned_version_floor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            projects,
        )
    occupancy = snapshot.get("occupancy") or []
    if occupancy:
        conn.executemany(
            "INSERT OR REPLACE INTO cap_occupancy("
            "project,run_id,active,generation,intent,version,intent_pid,intent_at,deleted,tombstone_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            occupancy,
        )
    cov = snapshot.get("coverage")
    if cov is not None:
        conn.execute(
            "UPDATE cap_coverage SET complete=?,verified_after=?,discovery_generation=?,discovery_cursor=? WHERE only_row=1",
            cov,
        )
    prog = snapshot.get("maintenance_progress")
    if prog is not None:
        conn.execute(
            "UPDATE cap_maintenance_progress SET after_project=?,retry_pass=? WHERE only_row=1",
            prog,
        )
    meta_rows = snapshot.get("meta") or []
    if meta_rows:
        conn.executemany("INSERT OR REPLACE INTO cap_meta(key,value) VALUES (?,?)", meta_rows)
    conn.execute("UPDATE cap_active_total SET value=(SELECT count(*) FROM cap_occupancy WHERE active=1) WHERE only_row=1")
    conn.execute(
        "UPDATE cap_residual_total SET value=(SELECT coalesce(sum(capacity_slots),0) FROM cap_projects WHERE capacity_slots>0) WHERE only_row=1"
    )


def _finalize_cap_migration(
    owner_root: Path,
    directory: Path,
    *,
    legacy_db_sig: tuple[int, int, int, int] | None,
    legacy_ledger_sig: tuple[int, int, int, int] | None,
) -> None:
    _CAP_ENABLED_ROOTS.add(str(owner_root))
    if legacy_db_sig is not None or legacy_ledger_sig is not None:
        from ....io.sqlite_pool import invalidate

        invalidate(directory / OWNER_CAPACITY_DATABASE_NAME)
        _unlink_legacy_capacity_files(
            directory,
            expected_db_sig=legacy_db_sig,
            expected_ledger_sig=legacy_ledger_sig,
        )


def _ensure_cap_migrated(owner_root: Path, directory: Path) -> None:
    if _is_cap_family_marked(owner_root):
        return
    legacy_db = directory / OWNER_CAPACITY_DATABASE_NAME
    legacy_ledger = directory / _LEDGER_NAME
    # 先在写锁之外拍旧库与旧账本快照，避免持 runtime.db 写锁读外部旧文件。
    legacy_db_sig, snapshot = _read_legacy_cap_snapshot(legacy_db)
    legacy_ledger_sig = _cap_file_stat_sig(legacy_ledger)
    legacy_ledger_payload = _read_legacy_ledger_file(directory) if legacy_ledger_sig is not None else None
    db_path = kept_files.db_path_for_root(owner_root, "user")
    nested = kept_files._LOCAL.txn_depth.get(str(db_path), 0) > 0
    if not nested and snapshot:
        batch_size = 500
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (_CAP_FAMILY_NAME,)).fetchone()
            if row is not None and int(row[0]) == 1:
                _CAP_ENABLED_ROOTS.add(str(owner_root))
                return
            _ensure_cap_singletons_in_tx(conn)
        for rows, sql in (
            (
                snapshot.get("projects") or [],
                "INSERT OR REPLACE INTO cap_projects("
                "path,generation,complete,after_run,retirement_registered,issue,"
                "capacity_slots,capacity_seeded,inventory_after,inventory_slots,inventory_complete_basis,"
                "prune_epoch,pruned_version_floor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ),
            (
                snapshot.get("occupancy") or [],
                "INSERT OR REPLACE INTO cap_occupancy("
                "project,run_id,active,generation,intent,version,intent_pid,intent_at,deleted,tombstone_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ),
        ):
            for idx in range(0, len(rows), batch_size):
                chunk = rows[idx : idx + batch_size]
                with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                    row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (_CAP_FAMILY_NAME,)).fetchone()
                    if row is not None and int(row[0]) == 1:
                        _CAP_ENABLED_ROOTS.add(str(owner_root))
                        return
                    conn.executemany(sql, chunk)
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (_CAP_FAMILY_NAME,)).fetchone()
            if row is not None and int(row[0]) == 1:
                _CAP_ENABLED_ROOTS.add(str(owner_root))
                return
            cov = snapshot.get("coverage")
            if cov is not None:
                conn.execute(
                    "UPDATE cap_coverage SET complete=?,verified_after=?,discovery_generation=?,discovery_cursor=? WHERE only_row=1",
                    cov,
                )
            prog = snapshot.get("maintenance_progress")
            if prog is not None:
                conn.execute(
                    "UPDATE cap_maintenance_progress SET after_project=?,retry_pass=? WHERE only_row=1",
                    prog,
                )
            meta_rows = snapshot.get("meta") or []
            if meta_rows:
                conn.executemany("INSERT OR REPLACE INTO cap_meta(key,value) VALUES (?,?)", meta_rows)
            conn.execute("UPDATE cap_active_total SET value=(SELECT count(*) FROM cap_occupancy WHERE active=1) WHERE only_row=1")
            conn.execute(
                "UPDATE cap_residual_total SET value=(SELECT coalesce(sum(capacity_slots),0) FROM cap_projects WHERE capacity_slots>0) WHERE only_row=1"
            )
            if legacy_ledger_payload is not None:
                conn.execute(
                    "INSERT INTO cap_ledger(only_row, payload) VALUES (1, ?) "
                    "ON CONFLICT(only_row) DO UPDATE SET payload=excluded.payload",
                    (json.dumps(legacy_ledger_payload, ensure_ascii=False, separators=(",", ":")),),
                )
            gen_row = conn.execute("SELECT value FROM cap_meta WHERE key='capacity_generation_id'").fetchone()
            if gen_row is None or not (isinstance(gen_row[0], str) and gen_row[0].startswith("cap:") and len(gen_row[0]) > 4):
                conn.execute(
                    "INSERT OR REPLACE INTO cap_meta(key,value) VALUES ('capacity_generation_id', ?)",
                    (f"cap:{uuid.uuid4().hex}",),
                )
            conn.execute(
                "INSERT INTO kept_families(family, enabled, changes) VALUES (?, 1, 0) "
                "ON CONFLICT(family) DO UPDATE SET enabled=1",
                (_CAP_FAMILY_NAME,),
            )
        _finalize_cap_migration(
            owner_root, directory, legacy_db_sig=legacy_db_sig, legacy_ledger_sig=legacy_ledger_sig,
        )
        return

    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        row = conn.execute("SELECT enabled FROM kept_families WHERE family=?", (_CAP_FAMILY_NAME,)).fetchone()
        if row is not None and int(row[0]) == 1:
            if not nested:
                _CAP_ENABLED_ROOTS.add(str(owner_root))
            return
        _ensure_cap_singletons_in_tx(conn)
        if snapshot:
            _write_cap_snapshot_into_conn(conn, snapshot)
        if legacy_ledger_payload is not None:
            conn.execute(
                "INSERT INTO cap_ledger(only_row, payload) VALUES (1, ?) "
                "ON CONFLICT(only_row) DO UPDATE SET payload=excluded.payload",
                (json.dumps(legacy_ledger_payload, ensure_ascii=False, separators=(",", ":")),),
            )
        gen_row = conn.execute("SELECT value FROM cap_meta WHERE key='capacity_generation_id'").fetchone()
        if gen_row is None or not (isinstance(gen_row[0], str) and gen_row[0].startswith("cap:") and len(gen_row[0]) > 4):
            conn.execute(
                "INSERT OR REPLACE INTO cap_meta(key,value) VALUES ('capacity_generation_id', ?)",
                (f"cap:{uuid.uuid4().hex}",),
            )
        conn.execute(
            "INSERT INTO kept_families(family, enabled, changes) VALUES (?, 1, 0) "
            "ON CONFLICT(family) DO UPDATE SET enabled=1",
            (_CAP_FAMILY_NAME,),
        )
    # HOOK: kept_files.after_commits — 嵌套事务外层尚未提交时，不得提前置内存就绪标记或删除旧容量文件。
    if not nested:
        _finalize_cap_migration(
            owner_root, directory, legacy_db_sig=legacy_db_sig, legacy_ledger_sig=legacy_ledger_sig,
        )


@contextmanager
def _open_legacy_cap_readonly_connection(legacy_db: Path):
    """冷只读打开尚未迁移的旧 capacity.sqlite3：装入内存统一 cap_* 表，只读不触发迁移。"""
    _sig, snapshot = _read_legacy_cap_snapshot(legacy_db)
    mem = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        _install_unified_cap_schema(mem)
        if snapshot:
            _write_cap_snapshot_into_conn(mem, snapshot)
        mem.commit()
        mem.execute("PRAGMA query_only=ON").close()
        proxy = _ScopedCapConnection(mem, read_snapshot=True)
        try:
            yield proxy
        finally:
            proxy.finish_read_snapshot()
    finally:
        mem.close()


def read_owner_capacity_residual_summary(directory: Path) -> dict[str, object] | None:
    """只读读取 owner 级容量余留汇总（供状态快照与 IM 任务状态共用，支持 runtime.db、.v2 与冷旧库）。"""
    owner_root = _owner_root_for_capacity_dir(directory)
    has_live = (
        (owner_root is not None and _is_cap_family_marked(owner_root))
        or (directory / OWNER_CAPACITY_V2_DATABASE_NAME).exists()
        or (directory / OWNER_CAPACITY_DATABASE_NAME).exists()
    )
    if not has_live:
        return None
    with _capacity_index(directory, read_only=True).committed() as db:
        db.execute("BEGIN")
        cov = db.execute("SELECT complete, verified_after FROM cap_coverage WHERE only_row=1").fetchone()
        active_row = db.execute("SELECT value FROM cap_active_total WHERE only_row=1").fetchone()
        residual_row = db.execute("SELECT value FROM cap_residual_total WHERE only_row=1").fetchone()
        unproven_row = db.execute("SELECT count(*) FROM cap_projects WHERE capacity_slots IS NULL").fetchone()
        intent_row = db.execute("SELECT count(*) FROM cap_occupancy WHERE intent IS NOT NULL").fetchone()
        return {
            "complete": bool(cov is not None and cov[0] == 1),
            "verified_after": cov[1] if cov is not None else "",
            "active_total": int(active_row[0]) if active_row is not None else 0,
            "residual_total": int(residual_row[0]) if residual_row is not None else 0,
            "unproven_projects": int(unproven_row[0]) if unproven_row is not None else 0,
            "open_intents": int(intent_row[0]) if intent_row is not None else 0,
        }


def _validate_ledger_payload(payload: object, source_label: str) -> dict:
    if not isinstance(payload, dict):
        raise OwnerCapacityUnavailable("owner 容量账本不是对象")
    workspaces, reservations = payload.get("workspaces"), payload.get("reservations")
    if (payload.get("schema") != 1 or not isinstance(workspaces, list) or not isinstance(reservations, dict)
            or not all(isinstance(item, str) and item for item in workspaces)):
        raise OwnerCapacityUnavailable(f"owner subagent capacity ledger is invalid: {source_label}")
    for row in reservations.values():
        if (not isinstance(row, dict) or not isinstance(row.get("workspace"), str)
                or type(row.get("count")) is not int or row["count"] < 0
                or type(row.get("expires_at")) not in (int, float) or not isinstance(row.get("run_ids"), list)):
            raise OwnerCapacityUnavailable(f"owner subagent capacity reservation is invalid: {source_label}")
        try:
            for run_id in row["run_ids"]:
                validate_opaque_id(run_id, kind="run_id")
        except ValueError as exc:
            raise OwnerCapacityUnavailable("owner subagent capacity reservation run id is invalid") from exc
    ledger = {"schema": 1, "workspaces": list(workspaces), "reservations": dict(reservations)}
    cursor = payload.get("reclaim_after")
    if isinstance(cursor, str) and cursor:
        ledger["reclaim_after"] = cursor
    return ledger


def _read_legacy_ledger_file(directory: Path) -> dict:
    retries = 2 if _supports_dir_fd() else 0
    try:
        content = read_bytes_beneath(
            directory,
            (_LEDGER_NAME,),
            max_bytes=_OWNER_CAPACITY_MAX_LEDGER_BYTES,
            snapshot_retries=retries,
        )
    except FileNotFoundError:  # absent: 尚未写入任何容量预留账本时按空账本处理。
        content = None
    except (OSError, ValueError) as exc:
        raise OwnerCapacityUnavailable(f"读取 owner 容量账本失败（{type(exc).__name__}）") from exc
    if content is None:
        return {"schema": 1, "workspaces": [], "reservations": {}}
    try:
        payload = json.loads(content)
    except (UnicodeError, ValueError) as exc:
        raise OwnerCapacityUnavailable(f"解析 owner 容量账本失败（{type(exc).__name__}）") from exc
    return _validate_ledger_payload(payload, str(directory / _LEDGER_NAME))


# LLM: 账本优先走 owner runtime.db 的 cap_ledger；缺失即空账本，坏数据或字段不合规按不可读 fail closed，绝不当作没有预留。
# 函数用途: 读取并校验 owner 级预留账本。
def _read_ledger(directory: Path) -> dict:
    owner_root = _owner_root_for_capacity_dir(directory)
    if owner_root is not None:
        if _is_cap_family_marked(owner_root):
            try:
                with kept_files._borrow_read_connection(owner_root, "user") as conn:
                    row = conn.execute("SELECT payload FROM cap_ledger WHERE only_row=1").fetchone()
            except (OSError, sqlite3.Error) as exc:
                raise OwnerCapacityUnavailable(f"读取 owner 容量账本失败（{type(exc).__name__}）") from exc
            if row is None:
                return {"schema": 1, "workspaces": [], "reservations": {}}
            try:
                payload = json.loads(row[0])
            except (UnicodeError, ValueError) as exc:
                raise OwnerCapacityUnavailable(f"解析 owner 容量账本失败（{type(exc).__name__}）") from exc
            return _validate_ledger_payload(payload, f"{owner_root}/runtime.db:cap_ledger")
        if (directory / _LEDGER_NAME).exists() or (directory / OWNER_CAPACITY_DATABASE_NAME).exists():
            if kept_files.is_writable_process():
                _ensure_cap_migrated(owner_root, directory)
                return _read_ledger(directory)
            return _read_legacy_ledger_file(directory)
        return {"schema": 1, "workspaces": [], "reservations": {}}
    return _read_legacy_ledger_file(directory)


def _write_ledger(directory: Path, ledger: dict) -> None:
    owner_root = _owner_root_for_capacity_dir(directory)
    if owner_root is not None:
        _ensure_cap_migrated(owner_root, directory)
        encoded = json.dumps(ledger, ensure_ascii=False, separators=(",", ":"))
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            conn.execute(
                "INSERT INTO cap_ledger(only_row, payload) VALUES (1, ?) "
                "ON CONFLICT(only_row) DO UPDATE SET payload=excluded.payload",
                (encoded,),
            )
        return
    write_private_json_file_atomic_unlocked(directory / _LEDGER_NAME, ledger)


def registered_owner_creation_workspaces(home, *, after_project="", limit=None, owner_scope=None) -> tuple[Path, ...]:
    """只读取已登记项目。维护方传入续点和页大小，读完尾部后从头补齐。"""
    directory = owner_capacity_dir(home)
    if directory is None or limit == 0:
        return ()
    if limit is not None and owner_scope is None:
        owner_scope = Path(home.owner_home_dir).resolve()
    owner_root = _owner_root_for_capacity_dir(directory)
    has_cap_db = (
        (owner_root is not None and _is_cap_family_marked(owner_root))
        or (directory / OWNER_CAPACITY_V2_DATABASE_NAME).exists()
        or (directory / OWNER_CAPACITY_DATABASE_NAME).exists()
    )
    if not has_cap_db:
        paths = {Path(path) for path in _read_ledger(directory)["workspaces"]}
        if limit is None:
            return tuple(sorted(paths))
        scoped = (path for path in paths if path.is_relative_to(owner_scope))
        return tuple(sorted(scoped, key=lambda path: (str(path) <= after_project, str(path)))[:limit])
    with _capacity_index(directory, read_only=True).committed() as db:
        db.execute("BEGIN")
        if limit is None:
            rows = db.execute("SELECT path FROM cap_projects ORDER BY path").fetchall()
            return tuple(Path(row[0]) for row in rows)
        rows = db.execute("SELECT path FROM cap_projects WHERE path>? ORDER BY path LIMIT ?", (after_project, limit)).fetchall()
        if len(rows) < limit and after_project:
            rows.extend(db.execute("SELECT path FROM cap_projects WHERE path<=? ORDER BY path LIMIT ?",
                                   (after_project, limit - len(rows))).fetchall())
        result = []
        for (path_text,) in rows:
            path = Path(path_text)
            if path.is_relative_to(owner_scope):
                result.append(path)
        return tuple(result)


def _is_sqlite_busy_error(error: sqlite3.OperationalError) -> bool:
    code = error.sqlite_errorcode
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(error).lower()
    return "locked" in msg or "busy" in msg


# LLM: 预留锁只包短账本更新；已持任意创建门或同级/更高级锁时只能非阻塞尝试，
#   否则在固定上限内等待。拿不到统一报忙碌，由调用方整批 not_started。
# 函数用途: 进入 owner 级预留短事务。
@contextmanager
def _owner_transaction(directory: Path, *, nonblocking: bool = False):
    owner_root = _owner_root_for_capacity_dir(directory)
    if owner_root is not None:
        try:
            _ensure_cap_migrated(owner_root, directory)
            with kept_files.transaction(owner_root, scope="user", durable=True):
                yield
        except sqlite3.OperationalError as error:
            if _is_sqlite_busy_error(error):
                raise OwnerCapacityUnavailable("owner subagent capacity ledger is busy") from error
            raise
        return
    ledger = directory / _LEDGER_NAME
    try_only = (nonblocking or holds_any_creation_guard()
                or any(entry.level is not None and entry.level >= LockLevel.OWNER_CAPACITY for entry in held_locks()))
    with ExitStack() as stack:
        try:
            if try_only:
                stack.enter_context(locked_json_path(ledger, blocking=False, category=LockLevel.OWNER_CAPACITY))
            else:
                stack.enter_context(locked_json_path(
                    ledger, category=LockLevel.OWNER_CAPACITY,
                    deadline_s=time.monotonic() + _OWNER_CAPACITY_LOCK_WAIT_SECONDS))
        except BlockingIOError as error:
            raise OwnerCapacityUnavailable("owner subagent capacity ledger is busy") from error
        yield


class _CapacityIndex(SubagentRunIndex):
    filename = OWNER_CAPACITY_V2_DATABASE_NAME

    def __init__(self, workspace: Path, *, read_only: bool = False, capacity_directory=None):
        self._bound_generation = None
        self._cached_capacity_generation_id = ""
        self._cap_legacy_path = Path(workspace) / OWNER_CAPACITY_DATABASE_NAME
        owner_root = _owner_root_for_capacity_dir(Path(workspace))
        super().__init__(workspace, read_only=read_only, capacity_directory=capacity_directory, owner_root=owner_root)

    def _require_bound_generation(self):
        if self._owner_root is not None:
            return
        expected = self._bound_generation
        if expected is None:
            return
        try:
            current = _capacity_generation(self.workspace)
        except OSError as error:
            raise SubagentRunIndexUnavailable(
                f"owner capacity index generation unavailable: {type(error).__name__}",
            ) from error
        if current != expected:
            raise SubagentRunIndexUnavailable("owner capacity index generation changed")

    @contextmanager
    def connect(self, *, write=False):
        if self._owner_root is not None:
            if write:
                if self.read_only:
                    raise SubagentRunIndexUnavailable("owner capacity index is read-only")
                _ensure_cap_migrated(self._owner_root, self.workspace)
                with kept_files.transaction(self._owner_root, scope="user", durable=True) as conn:
                    yield _ScopedCapConnection(conn)
                return
            if not self.read_only:
                _ensure_cap_migrated(self._owner_root, self.workspace)
            with kept_files._borrow_read_connection(self._owner_root, "user", writable_hint=not self.read_only) as conn:
                yield _ScopedCapConnection(conn)
            return
        self._require_bound_generation()
        with super().connect(write=write) as db:
            self._require_bound_generation()
            yield db

    @contextmanager
    def committed(self):
        if self._owner_root is not None:
            if not self.read_only:
                _ensure_cap_migrated(self._owner_root, self.workspace)
            if self.read_only and not _is_cap_family_marked(self._owner_root) and self._cap_legacy_path.exists():
                with _open_legacy_cap_readonly_connection(self._cap_legacy_path) as proxy:
                    yield proxy
                return
            with kept_files._borrow_read_connection(self._owner_root, "user", writable_hint=not self.read_only) as conn:
                proxy = _ScopedCapConnection(conn, read_snapshot=True)
                try:
                    yield proxy
                finally:
                    proxy.finish_read_snapshot()
            return
        if not self.path.exists() and self._cap_legacy_path.exists():
            with _open_legacy_cap_readonly_connection(self._cap_legacy_path) as proxy:
                yield proxy
            return
        self._require_bound_generation()
        with super().committed() as db:
            self._require_bound_generation()
            yield db

    def _open_verified(self):
        self._require_bound_generation()
        db = super()._open_verified()
        if not self.read_only:
            try:
                db.execute(f"PRAGMA journal_size_limit={_OWNER_CAPACITY_JOURNAL_SIZE_LIMIT_BYTES}").close()
            except BaseException:
                db.close()
                raise
        return db

    def checkpoint_oversized_wal(self):
        if self._owner_root is not None:
            return
        wal = self.path.with_name(self.path.name + "-wal")
        try:
            size = wal.lstat().st_size
        except FileNotFoundError:  # absent: 独立容量库尚未生成 WAL 文件。
            return
        if size > _OWNER_CAPACITY_JOURNAL_SIZE_LIMIT_BYTES:
            # 复用受配额管理的写连接，无写事务；PASSIVE 不等待读写者。
            with self.connect() as db:
                db.execute("PRAGMA wal_checkpoint(PASSIVE)").close()

    @staticmethod
    def schema_current(db):
        row = db.execute("PRAGMA user_version").fetchone()
        return row is not None and row[0] == 5

    def _runtime_schema_current(self, db):
        if self.read_only:
            return True
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cap_meta'",
        ).fetchone() is None:
            return False
        return db.execute(
            "SELECT 1 FROM cap_meta WHERE key='capacity_generation_id'",
        ).fetchone() is not None

    @staticmethod
    def _ensure_capacity_generation_id(db) -> tuple[bool, str]:
        row = db.execute("SELECT value FROM cap_meta WHERE key='capacity_generation_id'").fetchone()
        if row is not None and isinstance(row[0], str) and row[0].startswith("cap:") and len(row[0]) > 4:
            return False, row[0]
        gen_id = f"cap:{uuid.uuid4().hex}"
        db.execute(
            "INSERT OR REPLACE INTO cap_meta(key,value) VALUES ('capacity_generation_id', ?)",
            (gen_id,),
        )
        return True, gen_id

    def capacity_generation_id(self, db=None) -> str:
        """读取跨重启稳定的 capacity 持久代次标识。"""
        if self._cached_capacity_generation_id and db is None:
            return self._cached_capacity_generation_id

        def _read(conn) -> str:
            row = conn.execute("SELECT value FROM cap_meta WHERE key='capacity_generation_id'").fetchone()
            return row[0] if row is not None and isinstance(row[0], str) and row[0].startswith("cap:") else ""

        if db is not None:
            gen = _read(db)
            if not gen and not self.read_only:
                _, gen = self._ensure_capacity_generation_id(db)
        elif self.read_only:
            with self.committed() as rdb:
                rdb.execute("BEGIN")
                gen = _read(rdb)
        else:
            with self.connect(write=True) as wdb:
                gen = _read(wdb)
                if not gen:
                    _, gen = self._ensure_capacity_generation_id(wdb)
        if gen:
            self._cached_capacity_generation_id = gen
        return gen

    def _ensure_schema(self, db):
        if self.schema_current(db):
            if self.read_only:
                return False
            gen_added, _ = self._ensure_capacity_generation_id(db)
            return bool(gen_added)
        if self.read_only:
            raise OwnerCapacityUnavailable("owner 容量库存尚未初始化")
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        _install_unified_cap_schema(db)
        if self._owner_root is None and self._cap_legacy_path.exists():
            _sig, snapshot = _read_legacy_cap_snapshot(self._cap_legacy_path)
            if snapshot:
                _write_cap_snapshot_into_conn(db, snapshot)
        self._ensure_capacity_generation_id(db)
        db.execute("PRAGMA user_version=5")
        return True


_CAPACITY_INDEX_LOCK = threading.Lock()
_CAPACITY_INDEXES = OrderedDict()
_INDEX_GENERATION_LOCK = threading.Lock()
_INDEX_GENERATION_CACHE: OrderedDict[tuple[str, int, int, bool], str] = OrderedDict()
_legacy_dev_ino_re = re.compile(r"^(?:\d+|legacy-ino):(\d+)$")


def _file_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 目标索引文件尚未创建，返回 None。
        return None
    return info.st_dev, info.st_ino


def _capacity_generation(directory):
    owner_root = _owner_root_for_capacity_dir(Path(directory))
    if owner_root is not None and (_is_cap_family_marked(owner_root) or not (Path(directory) / _CapacityIndex.filename).exists()):
        return ("runtime_db", str(owner_root))
    return _file_identity(directory), _file_identity(directory / _CapacityIndex.filename)


def _capacity_index(directory, *, read_only=False):
    """缓存索引及其路径绑定，SQLite 连接仍受共享池配额和代次检查。"""
    directory = Path(os.path.abspath(directory))
    key = directory, read_only
    generation = _capacity_generation(directory)
    with _CAPACITY_INDEX_LOCK:
        current = _CAPACITY_INDEXES.get(key)
        if current is not None and current[0] == generation:
            _CAPACITY_INDEXES.move_to_end(key)
            return current[1]

    index = _CapacityIndex(directory, read_only=read_only)
    observed = _capacity_generation(directory)
    if generation[0] != "runtime_db" and generation[1] is not None and generation != observed:
        raise SubagentRunIndexUnavailable("owner capacity index generation changed during lookup")
    index._bound_generation = observed
    with _CAPACITY_INDEX_LOCK:
        current = _CAPACITY_INDEXES.get(key)
        if current is not None and current[0] == observed:
            _CAPACITY_INDEXES.move_to_end(key)
            return current[1]
        _CAPACITY_INDEXES[key] = observed, index
        _CAPACITY_INDEXES.move_to_end(key)
        if len(_CAPACITY_INDEXES) > _MIGRATION_PAGE:
            _CAPACITY_INDEXES.popitem(last=False)
    return index


def _index_generation(index):
    if isinstance(index, SubagentRunIndex) and index._owner_root is not None:
        try:
            gen_id = index.index_generation_id()
        except (OSError, sqlite3.Error, SubagentRunIndexUnavailable) as exc:
            raise OwnerCapacityUnavailable(f"项目运行索引代次不可读（{type(exc).__name__}）") from exc
        if gen_id and gen_id.startswith("uuid:"):
            return gen_id
        raise OwnerCapacityUnavailable("项目运行索引缺少代次标识")
    path = Path(index.path)
    if not isinstance(index, SubagentRunIndex):
        reader = SubagentRunIndex(path.parent, read_only=True)
        if reader._owner_root is not None:
            try:
                gen_id = reader.index_generation_id()
            except (OSError, sqlite3.Error, SubagentRunIndexUnavailable) as exc:
                raise OwnerCapacityUnavailable(f"项目运行索引代次不可读（{type(exc).__name__}）") from exc
            if gen_id and gen_id.startswith("uuid:"):
                return gen_id
            raise OwnerCapacityUnavailable("项目运行索引缺少代次标识")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OwnerCapacityUnavailable("项目运行索引缺少可验证的文件身份")
    if info.st_size == 0:
        return f"empty:{info.st_ino}"
    abs_path = os.path.abspath(path)
    cache_key = (abs_path, info.st_dev, info.st_ino, True)
    with _INDEX_GENERATION_LOCK:
        cached = _INDEX_GENERATION_CACHE.get(cache_key)
        if cached is not None:
            _INDEX_GENERATION_CACHE.move_to_end(cache_key)
            return cached
    if isinstance(index, SubagentRunIndex):
        inst_cached = getattr(index, "_cached_generation", None)
        if inst_cached is not None and inst_cached[0] == (info.st_dev, info.st_ino):
            gen_id = inst_cached[1]
            with _INDEX_GENERATION_LOCK:
                _INDEX_GENERATION_CACHE[cache_key] = gen_id
                _INDEX_GENERATION_CACHE.move_to_end(cache_key)
                if len(_INDEX_GENERATION_CACHE) > _MIGRATION_PAGE * _MIGRATION_PAGE:
                    _INDEX_GENERATION_CACHE.popitem(last=False)
            return gen_id
        reader = index
    else:
        reader = SubagentRunIndex(path.parent, read_only=True)
    try:
        gen_id = reader.index_generation_id()
    except (OSError, sqlite3.Error, SubagentRunIndexUnavailable) as exc:
        raise OwnerCapacityUnavailable(f"项目运行索引代次不可读（{type(exc).__name__}）") from exc
    if gen_id and gen_id.startswith("uuid:"):
        with _INDEX_GENERATION_LOCK:
            _INDEX_GENERATION_CACHE[cache_key] = gen_id
            _INDEX_GENERATION_CACHE.move_to_end(cache_key)
            if len(_INDEX_GENERATION_CACHE) > _MIGRATION_PAGE * _MIGRATION_PAGE:
                _INDEX_GENERATION_CACHE.popitem(last=False)
        return gen_id
    # 旧版 schema v4 索引尚未写入 index_generation_id 时返回基于 inode 的过渡代次且不缓存，
    # 待首个可写打开补写 UUID 后无缝原地迁移。
    return f"legacy-ino:{info.st_ino}"


def _legacy_generation_matches_inode(recorded: str, index_path: Path, new_generation: str) -> bool:
    if not recorded or not new_generation.startswith("uuid:"):
        return False
    match = _legacy_dev_ino_re.match(recorded)
    if match is None:
        return False
    try:
        info = index_path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0:
        return False
    return int(match.group(1)) == info.st_ino


def _migrate_project_generation_in_tx(db, project: str, recorded: str, new_generation: str) -> bool:
    if not _legacy_generation_matches_inode(recorded, Path(project) / SubagentRunIndex.filename, new_generation):
        return False
    if not db.execute(
        "UPDATE cap_projects SET generation=? WHERE path=? AND generation=?",
        (new_generation, project, recorded),
    ).rowcount:
        return False
    db.execute(
        "UPDATE cap_occupancy SET generation=? WHERE project=? AND generation=?",
        (new_generation, project, recorded),
    )
    _bump_health({"generation_migrations": 1})
    return True


def _capacity_for_workspace(workspace):
    if workspace.name == "subagents" and workspace.parent.parent.name == "workspaces":
        runtime = workspace.parent.parent.parent
        if runtime.name == "runtime":
            return runtime / "services" / "subagent_capacity"
    return None


def _register_project(db, project, generation):
    existing = db.execute("SELECT generation FROM cap_projects WHERE path=?", (project,)).fetchone()
    if existing is not None and existing[0] != generation:
        if _migrate_project_generation_in_tx(db, project, existing[0], generation):
            return
    db.execute(
        "INSERT INTO cap_projects(path,generation) VALUES (?,?) ON CONFLICT(path) DO UPDATE SET "
        "generation=excluded.generation,complete=0,after_run='',issue='',capacity_slots=NULL,"
        "capacity_seeded=0,inventory_after=0,inventory_slots=0,inventory_complete_basis=0,"
        "prune_epoch=cap_projects.prune_epoch+1,pruned_version_floor=0 "
        "WHERE cap_projects.generation!=excluded.generation",
        (project, generation),
    )


def _project_prune_fences(db, project: str) -> tuple[str, int, int]:
    row = db.execute(
        "SELECT generation,prune_epoch,pruned_version_floor FROM cap_projects WHERE path=?",
        (project,),
    ).fetchone()
    if row is None:
        return "", 0, 0
    return str(row[0] or ""), int(row[1] or 0), int(row[2] or 0)


def _read_project_prune_epoch(directory: Path | None, project: str) -> tuple[str, int] | None:
    if directory is None:
        return None
    owner_root = _owner_root_for_capacity_dir(directory)
    has_runtime_cap = owner_root is not None and _is_cap_family_marked(owner_root)
    db_path = Path(os.path.abspath(directory)) / _CapacityIndex.filename
    if not has_runtime_cap and not db_path.exists():
        return None
    try:
        projection = _capacity_index(directory, read_only=True)
        with projection.committed() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT prune_epoch FROM cap_projects WHERE path=?", (project,)).fetchone()
            return (project, int(row[0])) if row is not None else (project, 0)
    except (OSError, sqlite3.Error, SubagentRunIndexUnavailable):
        return None


def _set_run_occupancy(db, project, generation, run_id, row, *, version=None, now=None):
    if row is None:
        if version is None:
            existing = db.execute(
                "SELECT version FROM cap_occupancy WHERE project=? AND run_id=?",
                (project, run_id),
            ).fetchone()
            if existing is not None and existing[0] > 0:
                ts = float(time.time() if now is None else now)
                db.execute(
                    "UPDATE cap_occupancy SET active=0,intent=NULL,intent_pid=0,intent_at=0,"
                    "deleted=1,tombstone_at=CASE WHEN tombstone_at>0 THEN tombstone_at ELSE ? END "
                    "WHERE project=? AND run_id=? AND version>0",
                    (ts, project, run_id),
                )
            else:
                db.execute("DELETE FROM cap_occupancy WHERE project=? AND run_id=?", (project, run_id))
        else:
            ver = int(version)
            ts = float(time.time() if now is None else now)
            db.execute(
                "INSERT INTO cap_occupancy(project,run_id,active,generation,intent,version,intent_pid,intent_at,"
                "deleted,tombstone_at) VALUES (?,?,0,?,NULL,?,0,0,1,?) "
                "ON CONFLICT(project,run_id) DO UPDATE SET "
                "active=0,generation=excluded.generation,intent=NULL,"
                "version=CASE WHEN cap_occupancy.generation=excluded.generation "
                "THEN max(cap_occupancy.version,excluded.version) ELSE excluded.version END,"
                "intent_pid=0,intent_at=0,deleted=1,tombstone_at=excluded.tombstone_at "
                "WHERE cap_occupancy.generation!=excluded.generation "
                "OR cap_occupancy.version<excluded.version "
                "OR (cap_occupancy.version=excluded.version AND "
                "(cap_occupancy.deleted=0 OR cap_occupancy.active!=0 OR cap_occupancy.intent IS NOT NULL))",
                (project, run_id, generation, ver, ts),
            )
    else:
        ver = int(version) if version is not None else 0
        db.execute(
            "INSERT INTO cap_occupancy(project,run_id,active,generation,intent,version,intent_pid,intent_at,"
            "deleted,tombstone_at) VALUES (?,?,?,?,NULL,?,0,0,0,0) "
            "ON CONFLICT(project,run_id) DO UPDATE SET "
            "active=excluded.active,generation=excluded.generation,intent=NULL,"
            "version=CASE WHEN cap_occupancy.generation=excluded.generation "
            "THEN max(cap_occupancy.version,excluded.version) ELSE excluded.version END,"
            "intent_pid=0,intent_at=0,deleted=0,tombstone_at=0 "
            "WHERE cap_occupancy.generation!=excluded.generation "
            "OR cap_occupancy.version<excluded.version "
            "OR (cap_occupancy.version=excluded.version AND cap_occupancy.intent IS NOT NULL) "
            "OR (?=0 AND cap_occupancy.intent IS NOT NULL)",
            (project, run_id, row[0], generation, ver, int(version is not None)),
        )


def stage_capacity_changes(index, local, changes):
    workspace = index.workspace.resolve()
    if isinstance(index, _CapacityIndex):
        return None
    directory = index.capacity_directory
    if directory is None:
        binding = local.execute(
            "SELECT directory FROM run_owner_capacity_binding WHERE root_key=?",
            (local.root_key,),
        ).fetchone()
        directory = Path(binding[0]) if binding else None
    if directory is None:
        directory = _capacity_for_workspace(workspace)
    if directory is None:
        return None
    project = str(workspace)
    token = uuid.uuid4().hex
    projection = _capacity_index(directory)
    generation = _index_generation(index)
    now = time.time()
    pid = os.getpid()
    stage_versions = _STAGE_VERSIONS.get() or {}
    bound_prune_epoch = _STAGE_PRUNE_EPOCH.get()
    unversioned_rows = [
        (project, run_id, row[0] if row is not None else 0, generation, token, pid, now)
        for run_id, row in changes.items()
        if run_id not in stage_versions
    ]
    versioned_rows = [
        (project, run_id, row[0] if row is not None else 0, generation, token, pid, now, stage_versions[run_id])
        for run_id, row in changes.items()
        if run_id in stage_versions
    ]
    staged_changes: dict[str, tuple[int] | None] = {}
    with projection.connect(write=True) as db:
        _register_project(db, project, generation)
        proj_gen, current_prune_epoch, current_pruned_floor = _project_prune_fences(db, project)
        epoch_mismatch = (
            bound_prune_epoch is not None
            and bound_prune_epoch[0] == project
            and int(bound_prune_epoch[1]) != current_prune_epoch
        )
        if epoch_mismatch:
            unversioned_rows = []
            versioned_rows = []
        elif versioned_rows and proj_gen == generation:
            versioned_rows = [row for row in versioned_rows if int(row[7]) > current_pruned_floor]
        if not unversioned_rows and not versioned_rows:
            return None
        # 新代的本地写入不得消去旧代活跃占用，旧 intent 也只能由其代次结清。
        if unversioned_rows:
            for row in unversioned_rows:
                staged_changes[row[1]] = changes[row[1]]
            db.executemany(
                "INSERT INTO cap_occupancy(project,run_id,active,generation,intent,version,intent_pid,intent_at,"
                "deleted,tombstone_at) VALUES (?,?,?,?,?,0,?,?,0,0) ON CONFLICT(project,run_id) DO UPDATE SET "
                "active=max(cap_occupancy.active,excluded.active),"
                "generation=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.generation ELSE cap_occupancy.generation END,"
                "intent=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.intent ELSE cap_occupancy.intent END,"
                "intent_pid=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.intent_pid ELSE cap_occupancy.intent_pid END,"
                "intent_at=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.intent_at ELSE cap_occupancy.intent_at END,"
                "deleted=CASE WHEN excluded.active=1 AND (cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL)) THEN 0 ELSE cap_occupancy.deleted END,"
                "tombstone_at=CASE WHEN excluded.active=1 AND (cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL)) THEN 0 ELSE cap_occupancy.tombstone_at END",
                unversioned_rows,
            )
        if versioned_rows:
            for row in versioned_rows:
                staged_changes[row[1]] = changes[row[1]]
            db.executemany(
                "INSERT INTO cap_occupancy(project,run_id,active,generation,intent,version,intent_pid,intent_at,"
                "deleted,tombstone_at) VALUES (?,?,?,?,?,0,?,?,0,0) ON CONFLICT(project,run_id) DO UPDATE SET "
                "active=max(cap_occupancy.active,excluded.active),"
                "generation=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.generation ELSE cap_occupancy.generation END,"
                "intent=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.intent ELSE cap_occupancy.intent END,"
                "intent_pid=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.intent_pid ELSE cap_occupancy.intent_pid END,"
                "intent_at=CASE WHEN cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL) THEN excluded.intent_at ELSE cap_occupancy.intent_at END,"
                "deleted=CASE WHEN excluded.active=1 AND (cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL)) THEN 0 ELSE cap_occupancy.deleted END,"
                "tombstone_at=CASE WHEN excluded.active=1 AND (cap_occupancy.generation=excluded.generation OR "
                "(cap_occupancy.active=0 AND cap_occupancy.intent IS NULL)) THEN 0 ELSE cap_occupancy.tombstone_at END "
                "WHERE cap_occupancy.generation!=excluded.generation OR cap_occupancy.version<?",
                versioned_rows,
            )
    intent = (projection, project, generation, token, staged_changes)
    collector = _PRE_STAGE_COLLECTOR.get()
    if collector is not None:
        collector.extend(_register_in_flight_intent(intent))
    return intent


def settle_capacity_changes(intent):
    if intent is None:
        return
    projection, project, generation, token, changes = intent
    needs_discovery = False
    needs_seed = False
    try:
        with projection.connect(write=True) as db:
            for run_id, row in changes.items():
                _settle_run_intent(db, project, generation, run_id, token, row)
            cov_row = db.execute("SELECT complete FROM cap_coverage WHERE only_row=1").fetchone()
            proj_row = db.execute("SELECT capacity_slots FROM cap_projects WHERE path=?", (project,)).fetchone()
            needs_discovery = cov_row is None or cov_row[0] != 1
            needs_seed = proj_row is None or proj_row[0] is None
        if needs_discovery:
            _portable_discovery(projection, first_page_only=True)
        if needs_seed:
            _seed_project_capacity(projection, SubagentRunIndex(Path(project), capacity_directory=projection.workspace))
    except (OSError, sqlite3.Error, SubagentRunIndexUnavailable, OwnerCapacityUnavailable) as error:
        # 本地索引已经提交，保守投影保留同一恢复令牌。
        from ....io.sqlite_pool import sqlite_checkout_may_wait

        logger.warning("subagent capacity settlement deferred: %s", type(error).__name__)
        if sqlite_checkout_may_wait():
            _start_owner_capacity_maintenance(projection.workspace, ensure_followup=True)


def _apply_versioned_occupancy(
    db, project, generation, run_id, row, version, now, *,
    expected_token=None,
):
    proj_gen, _, current_pruned_floor = _project_prune_fences(db, project)
    if proj_gen == generation and version is not None and int(version) <= current_pruned_floor:
        return False
    existing = db.execute(
        "SELECT active,generation,intent,version,intent_pid,intent_at,deleted FROM cap_occupancy "
        "WHERE project=? AND run_id=?",
        (project, run_id),
    ).fetchone()
    if existing is None:
        if row is not None or version is not None:
            _set_run_occupancy(db, project, generation, run_id, row, version=version, now=now)
        return True
    occ_active, occ_gen, occ_intent, occ_ver, occ_pid, occ_at, occ_deleted = existing
    if expected_token is not None and (occ_gen, occ_intent) == (generation, expected_token):
        if occ_ver > version or (occ_ver == version and occ_deleted and row is not None):
            return True
        _set_run_occupancy(db, project, generation, run_id, row, version=version, now=now)
        return True
    if occ_gen != generation:
        if occ_active != 0 or occ_intent is not None:
            return False
        if row is not None or version is not None:
            _set_run_occupancy(db, project, generation, run_id, row, version=version, now=now)
        return True
    if occ_ver >= version and occ_intent is None:
        return True
    if occ_intent is None:
        _set_run_occupancy(db, project, generation, run_id, row, version=version, now=now)
        return True
    if occ_ver >= version:
        return False
    if _is_in_flight_pre_stage(project, run_id, occ_intent, occ_pid, occ_at, now):
        return False
    _set_run_occupancy(db, project, generation, run_id, row, version=version, now=now)
    return True


def _settle_run_intent(db, project, generation, run_id, token, row):
    versions = _SETTLEMENT_VERSIONS.get() or {}
    confirmed = _SETTLEMENT_CONFIRMED.get()
    version = versions.get(run_id)
    if version is not None:
        if _apply_versioned_occupancy(
            db, project, generation, run_id, row, version, time.time(),
            expected_token=token,
        ):
            if confirmed is not None:
                confirmed[run_id] = version
        return
    existing_intent = db.execute("SELECT generation,intent FROM cap_occupancy WHERE project=? AND run_id=?",
                                 (project, run_id)).fetchone()
    if existing_intent is not None and tuple(existing_intent) == (generation, token):
        _set_run_occupancy(db, project, generation, run_id, row)


def _read_capacity_snapshot(directory, reader):
    """Sidecar 换接允许固定短重读，只重读同一个 owner 的已提交 SQLite 快照。"""
    projection = _capacity_index(directory, read_only=True)
    for attempt in range(3):
        try:
            with projection.committed() as db:
                db.execute("BEGIN")
                return reader(db)
        except SubagentRunIndexUnavailable:
            if attempt == 2:
                raise
            time.sleep(0.002)


def _read_reservation_settlement_evidence(directory, local, workspace, generation, run_ids):
    """基于本项目 occupancy + .run-index 核实指定 run_ids 的发布/结清证明；允许 sibling/自身 complete=0。"""
    def _read_occ(db):
        registered = db.execute("SELECT generation,complete FROM cap_projects WHERE path=?", (workspace,)).fetchone()
        actual = _index_generation(local)
        if not registered or actual != generation:
            raise OwnerCapacityUnavailable("本项目的容量索引代次已变化，请等待库存维护核实")
        reg_gen = registered[0]
        if reg_gen != generation and not _legacy_generation_matches_inode(reg_gen, local.path, generation):
            raise OwnerCapacityUnavailable("本项目的容量索引代次已变化，请等待库存维护核实")
        settled = set()
        in_flight = set()
        for run_id in run_ids:
            row = db.execute(
                "SELECT generation,intent FROM cap_occupancy WHERE project=? AND run_id=?",
                (workspace, run_id),
            ).fetchone()
            if row is None:
                continue
            occ_gen, occ_intent = row
            if occ_gen not in (generation, reg_gen):
                continue
            if occ_intent is not None:
                in_flight.add(run_id)
            else:
                settled.add(run_id)
        return settled, in_flight

    settled, in_flight = _read_capacity_snapshot(directory, _read_occ)
    remaining = set(run_ids) - settled - in_flight
    with local.committed() as db:
        db.execute("BEGIN")
        rk = db.root_key
        meta = dict(db.execute("SELECT key,value FROM run_meta WHERE root_key=? AND key IN ('complete','inventory_ready')", (rk,)))
        has_pending_inv = db.execute("SELECT 1 FROM run_inventory WHERE root_key=? AND done=0 LIMIT 1", (rk,)).fetchone() is not None
        local_complete = meta.get("complete") == 1 and not has_pending_inv
        for run_id in remaining:
            run_row = db.execute("SELECT active,pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            pending_row = db.execute("SELECT 1 FROM run_pending_commits WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            if run_row is not None and tuple(run_row) == (0, 0) and pending_row is None:
                settled.add(run_id)
            elif run_row is not None or pending_row is not None:
                in_flight.add(run_id)
    if _index_generation(local) != generation:
        raise OwnerCapacityUnavailable("核实预留发表时项目索引代次已变化")
    return settled, in_flight, local_complete


def _require_owner_coverage(db, required_project=None, *, publication=False):
    if required_project is not None:
        project, generation = required_project
        registered = db.execute("SELECT generation,complete FROM cap_projects WHERE path=?", (project,)).fetchone()
        try:
            actual = _index_generation(SimpleNamespace(path=Path(project) / SubagentRunIndex.filename))
        except (OSError, OwnerCapacityUnavailable):
            actual = None
        gen_matches = bool(
            registered and (
                registered[0] == generation
                or _legacy_generation_matches_inode(registered[0], Path(project) / SubagentRunIndex.filename, generation)
            )
        )
        if not gen_matches or actual != generation:
            raise OwnerCapacityUnavailable("本项目的容量索引代次已变化，请等待库存维护核实")
        if publication and registered[1] != 1:
            raise OwnerCapacityUnavailable("本项目的发表库存未核实，请保留预留并等待维护")
    cov_row = db.execute("SELECT complete FROM cap_coverage").fetchone()
    if cov_row is None or cov_row[0] != 1:
        raise OwnerCapacityUnavailable(
            "owner 子代理项目清单迁移未完成，请等待维护核实项目库存后再试"
        )
    if publication:
        return 0
    # 非请求项目由原有分页代次巡检核对。正常写者在本地提交前先通过 owner 库登记代次。
    fault = db.execute(
        "SELECT path,issue FROM cap_projects INDEXED BY idx_cap_projects_unproven "
        "WHERE complete=0 AND capacity_slots IS NULL ORDER BY path LIMIT 1",
    ).fetchone()
    if fault:
        path, issue = fault
        raise OwnerCapacityUnavailable(
            f"项目 {Path(path).parent.name} 未取得容量上界（{issue or 'inventory_unverified'}），请核查运行索引并等待维护"
        )
    return db.execute("SELECT value FROM cap_residual_total").fetchone()[0]


def _known_ids(db, workspace, run_ids, *, generation=None):
    return {
        run_id for run_id in run_ids
        if db.execute(
            "SELECT 1 FROM cap_occupancy WHERE project=? AND run_id=? AND (intent IS NULL OR active=1) "
            "AND (? IS NULL OR generation=?)",
            (workspace, run_id, generation, generation),
        ).fetchone()
    }


def _owner_occupancy(db, ledger, *, exclude="", required_project=None):
    residual = _require_owner_coverage(db, required_project)
    active = db.execute("SELECT value FROM cap_active_total").fetchone()[0] + residual
    reserved = 0
    for reservation_id, row in ledger["reservations"].items():
        if reservation_id != exclude:
            project = db.execute("SELECT generation FROM cap_projects WHERE path=?", (row["workspace"],)).fetchone()
            known = _known_ids(db, row["workspace"], row["run_ids"], generation=project[0]) if project else ()
            reserved += max(0, row["count"] - len(known))
    return active, reserved


# Owner 枚举和跨库核验只在构造的固定小页或维护车道执行。
_MIGRATION_ACTIVE = set()
_MIGRATION_PENDING = deque()
_MIGRATION_FOLLOWUP = {}
_MIGRATION_LOCK = threading.Condition()
_MIGRATION_THREAD = None
_MIGRATION_CURRENT = None
_MIGRATION_STOP = False
_MIGRATION_GATEWAY_ROOTS = WeakValueDictionary()
_PROJECT_DEFERRALS = OrderedDict()
# RF-W8：本进程开始维护各容量目录的单调时刻。观察满一个陈旧阈值前不判无人监管，重启后待恢复的项目不被误报。
_SUPERVISION_SINCE = OrderedDict()
# RF-W8：各项目上次核查后的源戳与结论；源戳不变时不重读规范记录，自身结清写入也不算有人监管。
_SUPERVISION_CHECKED = OrderedDict()


# 类用途: 一个项目最近一次无人监管核查的结论，以及跨页核查时的续点与已累计的无人监管运行。
@dataclass(frozen=True)
class _SupervisionCheck:
    stamp: tuple
    quiet_since: float
    marked: bool
    recheck_at: float
    after_run: str = ""
    unsupervised_count: int = 0
    unsupervised_ids: tuple = ()
    planning_wait: bool = False


def _inspect_project(path):
    path = Path(path)
    if path.resolve() != path:
        return "untrusted"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return "" if stat.S_ISDIR(info.st_mode) else "untrusted"


def _discovery_state(db):
    return tuple(db.execute("SELECT complete,discovery_generation,discovery_cursor FROM cap_coverage").fetchone())


def _project_source(projection):
    return projection.workspace.parent.parent / "workspaces"


def _inventory_generation(source):
    return json.dumps(directory_generation(source), separators=(",", ":"))


_WriteResult = TypeVar("_WriteResult")


def _capacity_write(commit, operation: Callable[[], _WriteResult]) -> _WriteResult:
    if commit is None:
        return operation()
    return commit(operation)


def _capacity_maintenance_service(directory, path, commit):
    if commit is None:
        return _legacy_project_service(directory, path)
    return commit(lambda: _legacy_project_service(directory, path, prepare_inventory_index=False))


def _advance_native_discovery(projection, *, commit=None):
    return _advance_discovery_page(projection, directory_page, commit)


def _portable_capacity_page(source, cursor, *, limit):
    from ....user_space.directory_paging import directory_page as read_owner_page

    names, following, finished = read_owner_page(
        source, (), json.loads(cursor) if cursor else {}, limit, require_dir_fd=False,
    )
    return names, json.dumps(following, separators=(",", ":")), finished


def _advance_discovery_page(projection, read_page, commit):
    """门外读一页，原游标与目录代次未变时才在原写门发表。"""
    source = _project_source(projection)
    with projection.committed() as db:
        previous = _discovery_state(db)
    if previous[0]:
        return True, False
    generation = _inventory_generation(source)
    cursor = previous[2] if previous[1] == generation else ""
    if generation == "null":
        names, next_cursor, finished = (), "", True
    else:
        names, next_cursor, finished = read_page(source, cursor, limit=_MIGRATION_PAGE)
    published = _publish_discovery_page(projection, source, previous, generation, next_cursor, names, finished, commit=commit)
    return finished and published, published


def _portable_discovery(projection, *, first_page_only=False):
    """无原生续点的平台保持一次打开的扫描器，退出时仍保留已提交项目。"""
    source = _project_source(projection)
    generation = _inventory_generation(source)
    if generation == "null":
        with projection.committed() as db:
            previous = _discovery_state(db)
        return previous[0] or _publish_discovery_page(projection, source, previous, generation, "", (), True)
    limit = 8 if first_page_only else _MIGRATION_PAGE
    observed = 0
    with os.scandir(source) as entries:
        while True:
            with projection.committed() as db:
                previous = _discovery_state(db)
            if previous[0]:
                return True
            deadline = time.monotonic() + _DISCOVERY_TICK_SECONDS
            names = []
            finished = False
            while len(names) < limit and time.monotonic() < deadline:
                entry = next(entries, None)
                if entry is None:
                    finished = True
                    break
                names.append(entry.name)
            observed += len(names)
            # 原生后续页需要保留自己的字节续点；便携扫描记录已发表项目本身。
            if first_page_only and not finished:
                return False
            cursor = "" if finished else json.dumps({"portable_observed": observed}, separators=(",", ":"))
            if not _publish_discovery_page(projection, source, previous, generation, cursor, names, finished):
                return False
            if finished:
                return True


def _publish_discovery_page(projection, source, previous, generation, cursor, names, finished, *, commit=None):
    # 文件核验在写锁外。目录代次或另一扫描者的续点变化时拒绝发布旧页。
    discovered = {}
    for name in names:
        if name in {".", ".."} or Path(name).name != name:
            raise OwnerCapacityUnavailable("项目目录游标包含无效条目")
        project = source / name
        child = str(project / "subagents")
        try:
            info = project.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            discovered[child] = "untrusted"
        elif stat.S_ISDIR(info.st_mode):
            discovered[child] = _inspect_project(child)
    registered = ()
    if finished:
        ledger = _read_ledger(projection.workspace)
        registered = ledger["workspaces"]
        for path in registered:
            discovered[path] = _inspect_project(path)
        for row in ledger["reservations"].values():
            path = row["workspace"]
            inspected = _inspect_project(path)
            discovered[path] = "missing_reservation_project" if inspected is None else inspected

    registered = frozenset(registered)

    def publish(items, last):
        with projection.connect(write=True) as db:
            if _discovery_state(db) != previous or _inventory_generation(source) != generation:
                return False
            for path, observation in items:
                if observation:
                    _register_project(db, path, observation)
                elif observation == "":
                    db.execute("INSERT OR IGNORE INTO cap_projects(path,generation) VALUES (?, '')", (path,))
                if path in registered:
                    db.execute("UPDATE cap_projects SET retirement_registered=1 WHERE path=?", (path,))
            if last:
                db.execute("UPDATE cap_coverage SET complete=?,discovery_generation=?,discovery_cursor=?",
                           (int(finished), generation, "" if finished else cursor))
        return True

    if commit is None or len(discovered) <= _MIGRATION_PAGE:
        return _capacity_write(commit, partial(publish, discovered.items(), True))
    # 旧预留账可能登记多个分页的项目。每次提交都重验原游标，最后一页才能签发覆盖证明。
    items = iter(discovered.items())
    remaining = len(discovered)
    while remaining:
        page = list(islice(items, _MIGRATION_PAGE))
        remaining -= len(page)
        if not _capacity_write(commit, partial(publish, page, not remaining)):
            return False
    return True


def _capacity_inventory_page(local, after):
    # 两个稀疏索引按同一个 seq 上界推进。封闭名单中未知项结项后的占用只会减少。
    rk = local.root_key
    rows = local.execute(
        "SELECT seq,done,error_type FROM ("
        "SELECT seq,done,error_type FROM run_inventory INDEXED BY idx_run_inventory_remaining "
        "WHERE root_key=? AND done=0 AND seq>? ORDER BY seq LIMIT ?) "
        "UNION ALL SELECT seq,done,error_type FROM (SELECT seq,done,error_type FROM run_inventory "
        f"INDEXED BY idx_run_inventory_capacity_contributors WHERE root_key=? AND {CAPACITY_INVENTORY_CONTRIBUTORS} AND seq>? ORDER BY seq LIMIT ?) ORDER BY seq LIMIT ?",
        (rk, after, _MIGRATION_PAGE, rk, after, _MIGRATION_PAGE, _MIGRATION_PAGE),
    ).fetchall()
    slots = 0
    for seq, done, error_type in rows:
        if not done or error_type == "InventoryCanonicalMismatch":
            slots += 1
        elif error_type not in {"FileNotFoundError", "NotADirectoryError", "NoFollowPathError"}:
            return None, 0
    if len(rows) < _MIGRATION_PAGE:
        return -1, slots
    return rows[-1][0], slots


def _owner_rows_for_seed(db, project: str, after_run: str) -> list[tuple[str]]:
    page = _MIGRATION_PAGE
    return db.execute(
        "SELECT run_id FROM (SELECT run_id FROM cap_occupancy INDEXED BY idx_cap_occupancy_active_key "
        "WHERE active=1 AND project=? AND run_id>? ORDER BY run_id LIMIT ?) "
        "UNION SELECT run_id FROM (SELECT run_id FROM cap_occupancy INDEXED BY idx_cap_occupancy_intents "
        "WHERE intent IS NOT NULL AND project=? AND run_id>? ORDER BY run_id LIMIT ?) "
        "ORDER BY run_id LIMIT ?", (project, after_run, page, project, after_run, page, page),
    ).fetchall()


def _read_local_seed_entries(local, owner_rows, after_run: str):
    page = _MIGRATION_PAGE
    rk = local.root_key
    local_rows = local.execute(
        "SELECT run_id FROM (SELECT run_id FROM run_runs INDEXED BY idx_run_runs_active "
        "WHERE root_key=? AND active=1 AND run_id>? ORDER BY run_id LIMIT ?) "
        "UNION SELECT run_id FROM (SELECT run_id FROM run_pending_commits WHERE root_key=? AND run_id>? ORDER BY run_id LIMIT ?) "
        "ORDER BY run_id LIMIT ?", (rk, after_run, page, rk, after_run, page, page),
    ).fetchall()
    run_ids = sorted({row[0] for row in list(local_rows) + list(owner_rows)})[:page]
    entries = []
    for run_id in run_ids:
        row = local.execute("SELECT active FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
        has_pending = (
            row is None and local.execute("SELECT 1 FROM run_pending_commits WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone() is not None
        )
        if row is not None or has_pending:
            entries.append((run_id, row[0] if row is not None else 1, row is not None))
    next_after = run_ids[-1] if run_ids else after_run
    return next_after, len(run_ids) < page, entries


def _apply_seed_entries(db, project, generation, entries):
    for run_id, active, has_run_row in entries:
        current = db.execute(
            "SELECT generation,intent,version FROM cap_occupancy WHERE project=? AND run_id=?",
            (project, run_id),
        ).fetchone()
        if current is None or (current[1] is None and current[2] == 0 and (current[0] == generation or active and has_run_row)):
            # 同一个已提交的活动 ID 可以移交代次。旧代 intent、未证终态或已有 versioned 确认保留原占用。
            _set_run_occupancy(db, project, generation, run_id, (active,))
        elif current[0] != generation and active:
            db.execute(
                "UPDATE cap_occupancy SET active=1,deleted=0,tombstone_at=0 WHERE project=? AND run_id=? AND active=0",
                (project, run_id),
            )


def _classify_disk_task_state(workspace: Path, run_id: str) -> str:
    try:
        validate_opaque_id(run_id, kind="run_id")
        raw = read_bytes_beneath(workspace, (run_id, "task.json"), max_bytes=_OWNER_CAPACITY_MAX_LEDGER_BYTES)
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unknown"
    if raw is None:
        return "absent"
    try:
        payload = json.loads(raw)
    except (UnicodeError, ValueError):
        return "unknown"
    if not isinstance(payload, dict) or str(payload.get("id") or "") != run_id:
        return "unknown"
    status = str(payload.get("status") or "").strip()
    if not status:
        return "unknown"
    return "ended" if task_status_in(status, SUBAGENT_ENDED_STATUSES) else "active"


def _is_prior_intent_possibly_live(
    project: str, run_id: str, occ_intent: str, intent_pid: int, intent_at: float, now: float,
) -> bool:
    if _is_in_flight_pre_stage(project, run_id, occ_intent, intent_pid, intent_at, now):
        return True
    if intent_at <= 0 or (now - intent_at) < _PRE_STAGE_STALE_SECONDS:
        return True
    return False


def _reconcile_prior_generation_occupancy_in_tx(
    db, project: str, generation: str, prior_rows, local_prior_evidence: dict, local_complete: bool, now: float,
    deleted_orphaned_intents: list[str], confirmed_outbox: dict[str, int],
) -> tuple[int, int]:
    reconciled = 0
    preserved = 0
    for run_id, occ_active, occ_gen, occ_intent, _occ_ver, intent_pid, intent_at in prior_rows:
        current = db.execute(
            "SELECT active,generation,intent FROM cap_occupancy WHERE project=? AND run_id=?",
            (project, run_id),
        ).fetchone()
        if current is None or current[1] == generation:
            continue
        if (current[1], current[2]) != (occ_gen, occ_intent):
            continue
        if occ_intent is not None and _is_prior_intent_possibly_live(
            project, run_id, occ_intent, intent_pid, intent_at, now,
        ):
            preserved += 1
            continue
        ev = local_prior_evidence.get(run_id)
        if ev is None:
            continue
        out_entry, run_row, in_pending, disk_state = ev
        if out_entry is not None:
            out_ver, out_active = out_entry
            target_active = int(out_active) if out_active is not None else 0
            db.execute(
                "UPDATE cap_occupancy SET active=?,generation=?,intent=NULL,version=?,intent_pid=0,intent_at=0,"
                "deleted=?,tombstone_at=? WHERE project=? AND run_id=? AND generation=?",
                (target_active, generation, int(out_ver), int(out_active is None),
                 now if out_active is None else 0.0, project, run_id, occ_gen),
            )
            confirmed_outbox[run_id] = max(confirmed_outbox.get(run_id, 0), int(out_ver))
            reconciled += 1
            continue
        if in_pending or (run_row is not None and run_row[0] == 1):
            # 规范仍为活跃（或正在提交）：将代次移交给当前代次，保留 active=1 占位。
            db.execute(
                "UPDATE cap_occupancy SET active=1,generation=?,intent=NULL,version=0,intent_pid=0,intent_at=0,"
                "deleted=0,tombstone_at=0 WHERE project=? AND run_id=? AND generation=?",
                (generation, project, run_id, occ_gen),
            )
            if occ_intent is not None:
                deleted_orphaned_intents.append(run_id)
            reconciled += 1
            continue
        if run_row is not None and tuple(run_row) == (0, 0) and not in_pending:
            # 本代运行索引已证明该 run 结项且非未决提交：结清旧代占位（version 重置为 0，留待正常更新）。
            db.execute(
                "UPDATE cap_occupancy SET active=0,generation=?,intent=NULL,version=0,intent_pid=0,intent_at=0,"
                "deleted=0,tombstone_at=0 WHERE project=? AND run_id=? AND generation=?",
                (generation, project, run_id, occ_gen),
            )
            if occ_intent is not None:
                deleted_orphaned_intents.append(run_id)
            reconciled += 1
            continue
        if run_row is None and not in_pending:
            if disk_state == "ended":
                db.execute(
                    "UPDATE cap_occupancy SET active=0,generation=?,intent=NULL,version=0,intent_pid=0,intent_at=0,"
                    "deleted=0,tombstone_at=0 WHERE project=? AND run_id=? AND generation=?",
                    (generation, project, run_id, occ_gen),
                )
                if occ_intent is not None:
                    deleted_orphaned_intents.append(run_id)
                reconciled += 1
            elif disk_state == "active":
                db.execute(
                    "UPDATE cap_occupancy SET active=1,generation=?,intent=NULL,version=0,intent_pid=0,intent_at=0,"
                    "deleted=0,tombstone_at=0 WHERE project=? AND run_id=? AND generation=?",
                    (generation, project, run_id, occ_gen),
                )
                reconciled += 1
            elif disk_state == "absent" and (local_complete or occ_intent is not None):
                db.execute(
                    "DELETE FROM cap_occupancy WHERE project=? AND run_id=? AND generation=?",
                    (project, run_id, occ_gen),
                )
                if occ_intent is not None:
                    deleted_orphaned_intents.append(run_id)
                reconciled += 1
    if reconciled:
        _bump_health({"reconciled_prior_gen_runs": reconciled})
    return reconciled, preserved


def _seed_project_capacity(projection, index, *, _recheck_depth: int = 0):
    project = _workspace_key(index.workspace)
    if _recheck_depth == 0:
        with _track_capacity_snapshot(project):
            return _seed_project_capacity_impl(projection, index, project=project, _recheck_depth=_recheck_depth)
    return _seed_project_capacity_impl(projection, index, project=project, _recheck_depth=_recheck_depth)


def _seed_project_capacity_impl(projection, index, *, project: str, _recheck_depth: int = 0):
    generation = _index_generation(index)
    tombstone_cutoff = time.time() - _TOMBSTONE_RETENTION_SECONDS

    # 1) 只读快照读取 capacity.sqlite3 中的未决 intent、跨代未决占用、项目进度与跨进程清理代次。
    with projection.committed() as db:
        db.execute("BEGIN")
        try:
            proj_row = db.execute(
                "SELECT generation,complete,after_run,issue,capacity_slots,capacity_seeded,"
                "inventory_after,inventory_slots,inventory_complete_basis,prune_epoch FROM cap_projects WHERE path=?",
                (project,),
            ).fetchone()
        except sqlite3.OperationalError:
            proj_row = db.execute(
                "SELECT generation,complete,after_run,issue,capacity_slots,capacity_seeded,"
                "inventory_after,inventory_slots,inventory_complete_basis FROM cap_projects WHERE path=?",
                (project,),
            ).fetchone()
        step1_prune_epoch = int(proj_row[9] or 0) if proj_row is not None and len(proj_row) > 9 else 0
        migrating_legacy = bool(
            proj_row is not None
            and proj_row[0] != generation
            and _legacy_generation_matches_inode(proj_row[0], index.path, generation)
        )
        effective_gen = proj_row[0] if migrating_legacy else generation
        intents = db.execute(
            "SELECT run_id,intent,version,intent_pid,intent_at FROM cap_occupancy INDEXED BY idx_cap_occupancy_intents "
            "WHERE project=? AND generation=? AND intent IS NOT NULL "
            "ORDER BY run_id LIMIT ?", (project, effective_gen, _MIGRATION_PAGE),
        ).fetchall()
        prior_rows = db.execute(
            "SELECT run_id,active,generation,intent,version,intent_pid,intent_at FROM cap_occupancy "
            "WHERE project=? AND generation!=? AND generation!=? AND (active=1 OR intent IS NOT NULL) "
            "ORDER BY run_id LIMIT ?",
            (project, generation, effective_gen, _MIGRATION_PAGE),
        ).fetchall()
        has_expired_tombstones = db.execute(
            "SELECT 1 FROM cap_occupancy INDEXED BY idx_cap_occupancy_tombstones "
            "WHERE project=? AND deleted=1 AND active=0 AND intent IS NULL "
            "AND tombstone_at>0 AND tombstone_at<=? LIMIT 1",
            (project, tombstone_cutoff),
        ).fetchone() is not None
        if proj_row is not None and (proj_row[0] == generation or migrating_legacy):
            step1_state = proj_row[1:9]
        else:
            step1_state = (0, "", "", None, 0, 0, 0, 0)
        complete, after_run, issue, bound, seeded, cursor, slots, complete_basis = step1_state
        owner_rows_at_after = _owner_rows_for_seed(db, project, after_run) if not seeded else []
        owner_rows_from_start = (
            _owner_rows_for_seed(db, project, "")
            if (complete or complete_basis) and after_run != ""
            else owner_rows_at_after
        )

    # 2) 只读快照读取 .run-index.sqlite3 的 outbox、runs 及 inventory（严格不嵌套写入两库）。
    with index.committed() as local:
        local.execute("BEGIN")
        rk = local.root_key
        seq_row = local.execute("SELECT value FROM run_meta WHERE root_key=? AND key='capacity_version_seq'", (rk,)).fetchone()
        seq_before = seq_row[0] if seq_row is not None else 0
        outbox_rows = [tuple(r) for r in local.execute(
            "SELECT run_id,version,active FROM run_capacity_outbox WHERE root_key=? ORDER BY run_id LIMIT ?",
            (rk, _MIGRATION_PAGE),
        ).fetchall()]
        local_intent_runs = {}
        local_intent_outbox = {}
        for run_id, _token, _occ_ver, _pid, _at in intents:
            r_row = local.execute("SELECT active FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            local_intent_runs[run_id] = tuple(r_row) if r_row is not None else None
            o_row = local.execute("SELECT version,active FROM run_capacity_outbox WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            local_intent_outbox[run_id] = tuple(o_row) if o_row is not None else None
        local_prior_evidence = {}
        for run_id, _occ_active, _occ_gen, _occ_intent, _occ_ver, _pid, _at in prior_rows:
            o_row = local.execute("SELECT version,active FROM run_capacity_outbox WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            out_entry = tuple(o_row) if o_row is not None else None
            r_row = local.execute("SELECT active,pending FROM run_runs WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone()
            run_row = tuple(r_row) if r_row is not None else None
            in_pending = local.execute("SELECT 1 FROM run_pending_commits WHERE root_key=? AND run_id=?", (rk, run_id)).fetchone() is not None
            disk_state = "skipped"
            if out_entry is None and run_row is None and not in_pending:
                disk_state = _classify_disk_task_state(index.workspace, run_id)
            local_prior_evidence[run_id] = (out_entry, run_row, in_pending, disk_state)
        meta = dict(local.execute("SELECT key,value FROM run_meta WHERE root_key=? AND key IN ('complete','inventory_ready')", (rk,)))
        has_pending_inv = local.execute("SELECT 1 FROM run_inventory WHERE root_key=? AND done=0 LIMIT 1", (rk,)).fetchone() is not None
        local_complete = meta.get("complete") == 1 and not has_pending_inv
        seed_needed = meta.get("inventory_ready") == 1 and not (complete and local_complete)
        seed_after = after_run
        seed_cursor = cursor
        seed_slots = slots
        seed_complete_basis = complete_basis
        seed_was_seeded = bool(seeded)
        seed_entries = []
        new_after = after_run
        new_seeded = bool(seeded)
        next_cursor = cursor
        page_slots = 0
        if seed_needed:
            if not local_complete and (complete or complete_basis):
                seed_after, seed_was_seeded, seed_cursor, seed_slots, seed_complete_basis = "", False, 0, 0, 0
            if local_complete and not seed_complete_basis:
                # 部分扫描可能保留已释放责任。完整后从新一轮稀疏索引快照取准确值。
                seed_cursor, seed_slots, seed_complete_basis = 0, 0, 1
            if not seed_was_seeded:
                owner_rows = owner_rows_from_start if seed_after == "" else owner_rows_at_after
                new_after, new_seeded, seed_entries = _read_local_seed_entries(local, owner_rows, seed_after)
            if seed_cursor != -1:
                next_cursor, page_slots = _capacity_inventory_page(local, seed_cursor)
        if _index_generation(index) != generation:
            raise OwnerCapacityUnavailable("核实容量上界时项目索引代次已变化")

    # 3) 独立写事务提交 capacity.sqlite3，严格按版本与清理代次幂等更新并保护创建中预占。
    now = time.time()
    confirmed_outbox: dict[str, int] = {}
    preserved_in_flight = 0
    deleted_orphaned_intents: list[str] = []
    seed_entries_applied = False
    more_intents = False
    more_prior = False
    inventory_more = False
    more_tombstones = False
    seeded_out = bool(seeded)
    stale_prune_epoch = False
    with projection.connect(write=True) as db:
        # 只比较登记前的清理代次：本事务登记新代次的自增不是并发清理，否则首轮种子永远判为过期。
        _proj_gen, current_prune_epoch, _current_pruned_floor = _project_prune_fences(db, project)
        _register_project(db, project, generation)
        if current_prune_epoch != step1_prune_epoch:
            stale_prune_epoch = True
        else:
            for run_id, token, _occ_ver, intent_pid, intent_at in intents:
                out_entry = local_intent_outbox.get(run_id)
                if out_entry is not None:
                    out_ver, out_active = out_entry
                    row_to_set = (out_active,) if out_active is not None else None
                    if _apply_versioned_occupancy(
                        db, project, generation, run_id, row_to_set, out_ver, now, expected_token=token,
                    ):
                        confirmed_outbox[run_id] = out_ver
                    continue
                run_row = local_intent_runs.get(run_id)
                if run_row is not None:
                    occ_row = db.execute(
                        "SELECT generation,intent FROM cap_occupancy WHERE project=? AND run_id=?",
                        (project, run_id),
                    ).fetchone()
                    if occ_row is not None and tuple(occ_row) == (generation, token):
                        _set_run_occupancy(db, project, generation, run_id, run_row, now=now)
                    continue
                if _is_in_flight_pre_stage(project, run_id, token, intent_pid, intent_at, now):
                    preserved_in_flight += 1
                    continue
                occ_row = db.execute(
                    "SELECT generation,intent FROM cap_occupancy WHERE project=? AND run_id=?",
                    (project, run_id),
                ).fetchone()
                if occ_row is not None and tuple(occ_row) == (generation, token):
                    _set_run_occupancy(db, project, generation, run_id, None, now=now)
                    deleted_orphaned_intents.append(run_id)

            for run_id, out_ver, out_active in outbox_rows:
                row_to_set = (out_active,) if out_active is not None else None
                if _apply_versioned_occupancy(db, project, generation, run_id, row_to_set, out_ver, now):
                    confirmed_outbox[run_id] = max(confirmed_outbox.get(run_id, 0), out_ver)

            if prior_rows:
                reconciled_prior, _preserved_prior = _reconcile_prior_generation_occupancy_in_tx(
                    db, project, generation, prior_rows, local_prior_evidence, local_complete, now,
                    deleted_orphaned_intents, confirmed_outbox,
                )
                more_prior = len(prior_rows) == _MIGRATION_PAGE and reconciled_prior > 0

            previous_row = db.execute(
                "SELECT complete,after_run,issue,capacity_slots,capacity_seeded,inventory_after,inventory_slots,"
                "inventory_complete_basis FROM cap_projects WHERE path=?", (project,),
            ).fetchone()
            previous = tuple(previous_row) if previous_row is not None else None
            more_intents = len(intents) == _MIGRATION_PAGE and preserved_in_flight < len(intents)
            if meta.get("inventory_ready") != 1:
                if previous[0] or previous[4] or previous[5] or previous[3] is not None:
                    db.execute("UPDATE cap_projects SET complete=0,after_run='',capacity_slots=NULL,capacity_seeded=0,"
                               "inventory_after=0,inventory_slots=0,inventory_complete_basis=0 WHERE path=?", (project,))
                seeded_out = True
            elif previous == step1_state and not (previous[0] and local_complete):
                cur_complete, cur_after, cur_issue, cur_bound, cur_seeded = (
                    complete, new_after if not seed_was_seeded else seed_after, issue, bound, int(new_seeded),
                )
                if not local_complete and (complete or complete_basis):
                    cur_complete, cur_bound = 0, None
                cur_cursor, cur_slots, cur_complete_basis = seed_cursor, seed_slots, seed_complete_basis
                if not seed_was_seeded:
                    _apply_seed_entries(db, project, generation, seed_entries)
                    seed_entries_applied = bool(seed_entries)
                if cur_cursor != -1:
                    if next_cursor is None:
                        cur_bound = None
                        cur_issue = "project_capacity_bound_unavailable"
                    else:
                        cur_cursor = next_cursor
                        cur_slots += page_slots
                        inventory_more = cur_cursor != -1
                if _index_generation(index) != generation:
                    raise OwnerCapacityUnavailable("核实容量上界时项目索引代次已变化")
                if new_seeded and cur_cursor == -1:
                    # 原写入协议先投影 active，再提交本地 runs。已发表但世代无法衔接的责任保留。
                    uncovered_prior = db.execute(
                        "SELECT 1 FROM cap_occupancy INDEXED BY idx_cap_occupancy_active "
                        "WHERE project=? AND generation!=? AND active=1 UNION ALL "
                        "SELECT 1 FROM cap_occupancy INDEXED BY idx_cap_occupancy_intents "
                        "WHERE project=? AND generation!=? AND intent IS NOT NULL LIMIT 1",
                        (project, generation, project, generation),
                    ).fetchone()
                    cur_bound = cur_slots
                    cur_complete = local_complete and not uncovered_prior
                    if local_complete:
                        cur_issue = "previous_generation_active_unconfirmed" if uncovered_prior else ""
                current = (
                    int(cur_complete), cur_after, cur_issue, cur_bound,
                    cur_seeded, cur_cursor, cur_slots, cur_complete_basis,
                )
                if current != previous:
                    db.execute("UPDATE cap_projects SET complete=?,after_run=?,issue=?,capacity_slots=?,capacity_seeded=?,"
                               "inventory_after=?,inventory_slots=?,inventory_complete_basis=? WHERE path=?",
                               (*current, project))
                seeded_out = bool(cur_seeded)
            elif previous != step1_state:
                seeded_out = False

            if has_expired_tombstones and not outbox_rows and not intents:
                with _ACTIVE_SNAPSHOTS_LOCK:
                    concurrent_snapshot = _ACTIVE_CAPACITY_SNAPSHOTS.get(project, 0) > 1
                if not concurrent_snapshot:
                    prune_targets = db.execute(
                        "SELECT run_id,version FROM cap_occupancy INDEXED BY idx_cap_occupancy_tombstones "
                        "WHERE project=? AND deleted=1 AND active=0 AND intent IS NULL "
                        "AND tombstone_at>0 AND tombstone_at<=? ORDER BY tombstone_at, run_id LIMIT ?",
                        (project, tombstone_cutoff, _MIGRATION_PAGE),
                    ).fetchall()
                    if prune_targets:
                        pruned_max_ver = max(int(ver or 0) for _run_id, ver in prune_targets)
                        db.executemany(
                            "DELETE FROM cap_occupancy WHERE project=? AND run_id=?",
                            [(project, run_id) for run_id, _ver in prune_targets],
                        )
                        db.execute(
                            "UPDATE cap_projects SET prune_epoch=prune_epoch+1,"
                            "pruned_version_floor=max(pruned_version_floor, ?) WHERE path=?",
                            (pruned_max_ver, project),
                        )
                        more_tombstones = db.execute(
                            "SELECT 1 FROM cap_occupancy INDEXED BY idx_cap_occupancy_tombstones "
                            "WHERE project=? AND deleted=1 AND active=0 AND intent IS NULL "
                            "AND tombstone_at>0 AND tombstone_at<=? LIMIT 1",
                            (project, tombstone_cutoff),
                        ).fetchone() is not None

    if stale_prune_epoch:
        return True

    # 4) 独立写事务核销已确认的 outbox 版本；并复核交错边界。
    if confirmed_outbox:
        index._ack_capacity_outbox(confirmed_outbox)
    race_detected = False
    if deleted_orphaned_intents or seed_entries_applied:
        with index.committed() as local:
            local.execute("BEGIN")
            rk_recheck = local.root_key
            if deleted_orphaned_intents:
                marks = ",".join("?" for _ in deleted_orphaned_intents)
                if (
                    local.execute(
                        f"SELECT 1 FROM run_runs WHERE root_key=? AND run_id IN ({marks}) LIMIT 1",
                        [rk_recheck, *deleted_orphaned_intents],
                    ).fetchone() is not None
                    or local.execute(
                        f"SELECT 1 FROM run_capacity_outbox WHERE root_key=? AND run_id IN ({marks}) LIMIT 1",
                        [rk_recheck, *deleted_orphaned_intents],
                    ).fetchone() is not None
                ):
                    race_detected = True
            if not race_detected and seed_entries_applied:
                seq_after_row = local.execute("SELECT value FROM run_meta WHERE root_key=? AND key='capacity_version_seq'", (rk_recheck,)).fetchone()
                seq_after = seq_after_row[0] if seq_after_row is not None else 0
                if seq_after != seq_before:
                    race_detected = True
    if race_detected and _recheck_depth < 2:
        if seed_entries_applied:
            with projection.connect(write=True) as db:
                db.execute(
                    "UPDATE cap_projects SET complete=0,after_run='',capacity_seeded=0 WHERE path=? AND generation=?",
                    (project, generation),
                )
        return _seed_project_capacity(projection, index, _recheck_depth=_recheck_depth + 1)
    more_outbox = len(outbox_rows) == _MIGRATION_PAGE and bool(confirmed_outbox)
    return more_intents or more_outbox or more_prior or not seeded_out or inventory_more or more_tombstones



def _has_expired_reservations(directory: Path, *, now: float | None = None, min_expires_at: float = 0.0) -> bool:
    owner_root = _owner_root_for_capacity_dir(directory)
    has_runtime_cap = owner_root is not None and _is_cap_family_marked(owner_root)
    if not has_runtime_cap and not (directory / _LEDGER_NAME).exists():
        return False
    check_now = time.time() if now is None else float(now)
    ledger = _read_ledger(directory)
    return any(
        min_expires_at <= row["expires_at"] <= check_now
        for row in ledger["reservations"].values()
    )


def _tighten_legacy_capacity_directory(service, directory):
    """只由有明确 owner 绑定的写服务收紧旧容量目录；status 保持只读。"""
    manager = getattr(service, "manager", None)
    home = getattr(manager, "owner_home_dir", None)
    if (os.name != "posix" or not hasattr(os, "fchmod") or not _supports_dir_fd()
            or not getattr(os, "O_NOFOLLOW", 0) or not getattr(os, "O_DIRECTORY", 0)
            or getattr(service, "read_only", True) or not isinstance(directory, Path)
            or not isinstance(home, str | Path) or not Path(home).is_absolute()
            or getattr(manager, "owner_scope_root", None) != home
            or ".." in directory.parts or directory != owner_capacity_directory(Path(home) / "workspace")):
        return
    try:
        before = directory.lstat()
    except FileNotFoundError:
        return  # 新目录仍由原写者按 0700 创建。
    if (not stat.S_ISDIR(before.st_mode) or before.st_uid != os.geteuid()
            or stat.S_IMODE(before.st_mode) != 0o755):
        return

    from ....io.readonly_sqlite import _projection_directory
    from .run_index import _sqlite_family_absent, _sqlite_file_infos, _verify_sqlite_files

    database = directory / OWNER_CAPACITY_DATABASE_NAME
    # 只借只读门的逐级 no-follow 和身份复核，不让它补目录或修复可写祖先。
    with _projection_directory(database, read_only=True, require_private_directory=False) as (fd, verify):
        verify()
        if not os.path.samestat(os.fstat(fd), before):
            raise PermissionError("capacity directory identity changed")
        for ancestor in directory.parents[:4]:  # services、runtime、workspace、owner
            info = ancestor.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise PermissionError("capacity owner directory is not trusted")
        for db_name in (OWNER_CAPACITY_V2_DATABASE_NAME, OWNER_CAPACITY_DATABASE_NAME):
            candidate = directory / db_name
            if not _sqlite_family_absent(candidate):
                files = _verify_sqlite_files(directory, candidate, before, _sqlite_file_infos(candidate))
                if any(stat.S_IMODE(info.st_mode) != 0o600 for info in files.values()):
                    return
        verify()
        current = os.fstat(fd)
        if (current.st_uid != before.st_uid or current.st_mode != before.st_mode
                or current.st_ctime_ns != before.st_ctime_ns):
            return
        os.fchmod(fd, 0o700)
        verify()


def initialize_owner_capacity(service):
    directory = service.run_index.capacity_directory
    if directory is None:
        return
    if service.run_index.is_lazy_empty() and _is_cap_lazy_empty(directory):
        return
    try:
        _tighten_legacy_capacity_directory(service, directory)
    except (OSError, ValueError) as error:
        # 迁移失败仍走原容量核算；status 保留私有门，不把失败当成权限证明。
        logger.warning("CAPACITY_DIRECTORY_PERMISSION_UNCONVERGED error_type=%s", type(error).__name__)
    try:
        projection = _capacity_index(directory)
        with projection.committed() as db:
            cov_row = db.execute("SELECT complete FROM cap_coverage").fetchone()
            discovered = cov_row is not None and cov_row[0] == 1
            registered = db.execute("SELECT generation,complete FROM cap_projects WHERE path=?",
                                    (_workspace_key(service.workspace),)).fetchone()
            incomplete = db.execute("SELECT 1 FROM cap_projects WHERE complete=0 LIMIT 1").fetchone()
            intents = db.execute("SELECT 1 FROM cap_occupancy WHERE intent IS NOT NULL LIMIT 1").fetchone()
        own_lazy_empty = service.run_index.is_lazy_empty()
        has_outbox = False if own_lazy_empty else service.run_index.has_pending_capacity_outbox()
        has_expired = _has_expired_reservations(directory, min_expires_at=1_000_000_000.0)
        own_ready = own_lazy_empty or (
            registered is not None and tuple(registered) == (_index_generation(service.run_index), 1)
        )
        if (
            discovered
            and own_ready
            and not incomplete
            and not intents
            and not has_outbox
            and not has_expired
        ):
            return
        # 新 owner 的空目录可在固定小页内完成首次证明；旧库后台跑原迁移。
        if not discovered:
            _portable_discovery(projection, first_page_only=True)
        if _capacity_for_workspace(service.workspace.resolve()) != directory:
            service.run_index.bind_capacity_directory(directory)
        if not own_lazy_empty:
            _seed_project_capacity(projection, service.run_index)
    except (OSError, sqlite3.Error, SubagentRunIndexUnavailable, OwnerCapacityUnavailable) as error:
        logger.warning("subagent capacity initialization deferred: %s", type(error).__name__)
    _start_owner_capacity_maintenance(directory, ensure_followup=True)


def _legacy_project_service(directory, path, prepare_inventory_index=True):
    from .service import SubAgentPersistenceService

    workspace = Path(path)
    if workspace.resolve() != workspace or not workspace.is_dir():
        raise OwnerCapacityUnavailable("项目运行目录身份未知")
    manager = SimpleNamespace(workspace=workspace, creation_guard=partial(subagent_creation_guard, workspace))
    service = SubAgentPersistenceService(manager, capacity_directory=directory, start_maintenance=False)
    if _capacity_for_workspace(workspace) != directory:
        service.run_index.bind_capacity_directory(directory)
    if prepare_inventory_index:
        service.run_index.prepare_capacity_inventory_index()
    return service


def _verify_project_generations(projection, *, commit=None):
    with projection.committed() as db:
        position = db.execute("SELECT verified_after FROM cap_coverage").fetchone()[0]
        page = db.execute("SELECT path,generation FROM cap_projects WHERE path>? ORDER BY path LIMIT ?",
                          (position, _MIGRATION_PAGE)).fetchall()
    mismatches = []
    migrations = []
    for path, recorded in page:
        if not recorded:
            continue
        index_path = Path(path) / SubagentRunIndex.filename
        try:
            generation = _index_generation(SimpleNamespace(path=index_path))
        except (OSError, OwnerCapacityUnavailable):
            generation = ""
        if generation != recorded:
            if generation and _legacy_generation_matches_inode(recorded, index_path, generation):
                migrations.append((path, recorded, generation))
            else:
                mismatches.append((path, recorded))
    next_position = page[-1][0] if len(page) == _MIGRATION_PAGE else ""
    if not mismatches and not migrations and next_position == position:
        return

    def publish():
        with projection.connect(write=True) as db:
            for path, recorded, new_gen in migrations:
                _migrate_project_generation_in_tx(db, path, recorded, new_gen)
            db.executemany(
                "UPDATE cap_projects SET complete=0,after_run='',capacity_slots=NULL,capacity_seeded=0,"
                "inventory_after=0,inventory_slots=0,inventory_complete_basis=0 WHERE path=? AND generation=? "
                "AND (complete!=0 OR after_run!='' OR capacity_slots IS NOT NULL OR capacity_seeded!=0 "
                "OR inventory_after!=0 OR inventory_slots!=0 OR inventory_complete_basis!=0)", mismatches,
            )
            db.execute("UPDATE cap_coverage SET verified_after=? WHERE verified_after=? AND verified_after!=?",
                       (next_position, position, next_position))

    _capacity_write(commit, publish)


def _project_source_stamp(path):
    extracted = extract_user_owner_root(Path(os.path.abspath(path)).parts)
    index = (
        kept_files.db_path_for_root(extracted[0], "user")
        if extracted is not None and not (Path(path) / SubagentRunIndex.filename).exists()
        else Path(path) / SubagentRunIndex.filename
    )
    try:
        result = []
        for surface in (Path(path), index, index.with_name(index.name + "-wal")):
            try:
                info = surface.lstat()
            except FileNotFoundError:
                result.append(None)
            else:
                result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return tuple(result)
    except OSError:
        return None


def _settle_vanished_project(projection, path: str, *, commit=None) -> bool:
    """清理已从磁盘消失的临时/已删工作区登记，避免 capacity_slots=NULL 毒害全 owner；存在未决预留时保留代次仅解除 NULL 阻塞。"""
    if _inspect_project(path) is not None:
        return False

    def _apply() -> tuple[bool, bool]:
        with _owner_transaction(projection.workspace, nonblocking=commit is not None):
            ledger = _read_ledger(projection.workspace)
            if _inspect_project(path) is not None:
                return False, False
            has_reservation = any(row["workspace"] == path for row in ledger["reservations"].values())
            now = time.time()
            with projection.connect(write=True) as db:
                if db.execute("SELECT 1 FROM cap_projects WHERE path=?", (path,)).fetchone() is None and not db.execute(
                    "SELECT 1 FROM cap_occupancy WHERE project=? LIMIT 1", (path,),
                ).fetchone():
                    return False, False
                if has_reservation:
                    db.execute(
                        "UPDATE cap_projects SET capacity_slots=coalesce(capacity_slots, 0),"
                        "issue=CASE WHEN issue IN ('', 'OwnerCapacityUnavailable') THEN 'workspace_missing' ELSE issue END "
                        "WHERE path=? AND (capacity_slots IS NULL OR issue IN ('', 'OwnerCapacityUnavailable'))",
                        (path,),
                    )
                    return False, False
                intent_rows = db.execute(
                    "SELECT run_id,intent,intent_pid,intent_at FROM cap_occupancy "
                    "WHERE project=? AND intent IS NOT NULL LIMIT ?",
                    (path, _MIGRATION_PAGE),
                ).fetchall()
                fresh_intent = 0
                stale_intent_ids: list[str] = []
                for run_id, token, intent_pid, intent_at in intent_rows:
                    if _is_in_flight_pre_stage(path, run_id, token, intent_pid, intent_at, now) or (
                        intent_at == 0 or (now - intent_at) < _PRE_STAGE_STALE_SECONDS
                    ):
                        fresh_intent += 1
                    else:
                        stale_intent_ids.append(run_id)
                if stale_intent_ids:
                    db.executemany(
                        "DELETE FROM cap_occupancy WHERE project=? AND run_id=? AND intent IS NOT NULL",
                        [(path, run_id) for run_id in stale_intent_ids],
                    )
                if fresh_intent or len(intent_rows) == _MIGRATION_PAGE:
                    db.execute(
                        "UPDATE cap_projects SET capacity_slots=coalesce(capacity_slots, 0),"
                        "issue=CASE WHEN issue IN ('', 'OwnerCapacityUnavailable') THEN 'workspace_missing' ELSE issue END "
                        "WHERE path=? AND (capacity_slots IS NULL OR issue IN ('', 'OwnerCapacityUnavailable'))",
                        (path,),
                    )
                    return False, True
                db.execute("DELETE FROM cap_occupancy WHERE project=?", (path,))
                retired = bool(db.execute("DELETE FROM cap_projects WHERE path=?", (path,)).rowcount)
                return retired, False

    retired, pending = _capacity_write(commit, _apply)
    if retired:
        _bump_health({"settled_vanished_projects": 1})
        logger.info("OWNER_CAPACITY_VANISHED_PROJECT_RETIRED project=%s", Path(path).parent.name)
    return pending


def _maintenance_pass(projection, after_project, *, commit=None, on_progress=None):
    with projection.committed() as db:
        # RF-W8：库存已完成、仍有活跃占用的项目也进页，只做无人监管核查；子查询自带上限，页成本不随活跃行数增长。
        projects = db.execute(
            "SELECT q.path,coalesce(p.issue,''),"
            "EXISTS(SELECT 1 FROM cap_occupancy o WHERE o.project=q.path AND o.intent IS NOT NULL),"
            "coalesce(p.complete,0),"
            "EXISTS(SELECT 1 FROM cap_occupancy o INDEXED BY idx_cap_occupancy_active_key "
            "WHERE o.project=q.path AND o.active=1) "
            "FROM (SELECT path FROM cap_projects WHERE complete=0 AND path>? "
            "UNION SELECT project FROM cap_occupancy WHERE intent IS NOT NULL AND project>? "
            "UNION SELECT project FROM (SELECT DISTINCT project FROM cap_occupancy INDEXED BY idx_cap_occupancy_active "
            "WHERE active=1 AND project>? ORDER BY project LIMIT ?) ORDER BY 1 LIMIT ?) q "
            "LEFT JOIN cap_projects p ON p.path=q.path ORDER BY q.path",
            (after_project, after_project, after_project, _MIGRATION_PAGE + 1, _MIGRATION_PAGE + 1),
        ).fetchall()
    page = projects[:_MIGRATION_PAGE]
    pending = False
    owner_generation = _capacity_generation(projection.workspace)
    window = None
    for path, old_issue, has_intent, complete, has_active in page:
        observation = _inspect_project(path)
        if observation is None:
            try:
                pending |= _settle_vanished_project(projection, path, commit=commit)
            except (OSError, sqlite3.Error, OwnerCapacityUnavailable, SubagentRunIndexUnavailable) as error:
                logger.debug("vanished project retirement deferred: %s", type(error).__name__)
            continue
        if complete and not has_intent:
            window = window or _supervision_window(projection)
            pending |= _supervise_project(projection, path, old_issue, window, commit=commit)
            continue
        key = projection.workspace, path
        now = time.monotonic()
        stamp = _project_source_stamp(path) if old_issue and not has_intent else None
        with _MIGRATION_LOCK:
            prior = _PROJECT_DEFERRALS.pop(key, None)
            if (stamp is not None and prior and prior[:3] == (owner_generation, old_issue, stamp)
                    and now < prior[3]):
                _PROJECT_DEFERRALS[key] = prior
                continue
        issue = ""
        seed_more = False
        service = None
        try:
            service = _capacity_maintenance_service(projection.workspace, path, commit)
            if service.run_index._owner_root is not None and service.run_index.is_lazy_empty():
                service.run_index.ensure_initialized()
            state = service.run_index.readiness()
            if not state["complete"] or state["pending"]:
                with service.run_index.committed() as local:
                    before = local.execute("SELECT value FROM run_meta WHERE root_key=? AND key='offset'", (local.root_key,)).fetchone()
                report = (service.backfill_run_index(batch_size=_MIGRATION_PAGE) if commit is None else
                          service.backfill_run_index(batch_size=_MIGRATION_PAGE, commit=commit))
                if on_progress and (report["loaded"] or report["recovered"] or report["discarded"]
                                    or report.get("inventory_progressed") or (before and report["offset"] > before[0])):
                    on_progress()
                if report["errors"]:
                    issue = report["errors"][0]["error_type"]
                elif not report["complete"] or report["pending"]:
                    pending |= bool(report["loaded"] or report["recovered"] or report["discarded"]
                                    or report.get("inventory_progressed")
                                    or (before and report["offset"] > before[0]))
            seed_more = _capacity_write(commit, partial(_seed_project_capacity, projection, service.run_index))
            if on_progress and seed_more:
                on_progress()
            pending |= seed_more
        except (OSError, ValueError, sqlite3.Error, OwnerCapacityUnavailable,
                SubagentRunIndexUnavailable) as error:
            issue = issue or type(error).__name__
        if issue:
            if _capacity_write(commit, partial(_set_project_issue, projection, path, issue)):
                logger.warning("subagent owner inventory deferred: %s", issue)
            stamp = _project_source_stamp(path)
            if stamp is not None and not seed_more:
                # 有限重试也覆盖索引之外修复的规范文件。只有实际变化才再次写日志和 WAL。
                with _MIGRATION_LOCK:
                    _PROJECT_DEFERRALS[key] = (owner_generation, issue, stamp,
                                               time.monotonic() + _PROJECT_DEFERRAL_RECHECK_SECONDS)
                    _PROJECT_DEFERRALS.move_to_end(key)
                    if len(_PROJECT_DEFERRALS) > _MIGRATION_PAGE:
                        _PROJECT_DEFERRALS.popitem(last=False)
        if not complete and has_active and service is not None:
            window = window or _supervision_window(projection)
            pending |= _supervise_project(
                projection, path, old_issue, window, commit=commit, allow_incomplete=True, service=service,
            )
    return (page[-1][0] if len(projects) > len(page) else ""), pending


def _set_project_issue(projection, path, issue):
    with projection.connect(write=True) as db:
        return bool(db.execute("UPDATE cap_projects SET issue=? WHERE path=? AND complete=0 AND issue!=?",
                               (issue, path, issue)).rowcount)


# LLM: 阈值复用部署键 lease_stale_without_heartbeat_seconds：Gateway 宿主恢复维护时带入部署值，无宿主的进程用缺省值。
#   观察时长从本进程首次维护该容量目录起算，进程刚启动时一律不判无人监管。
# 函数用途: 返回本页无人监管核查用的（陈旧阈值秒，本进程已观察秒）。
def _supervision_window(projection):
    directory = projection.workspace
    now = time.monotonic()
    with _MIGRATION_LOCK:
        host = next((owner for owner in tuple(_MIGRATION_GATEWAY_ROOTS.values())
                     if not owner.closed and directory.is_relative_to(owner.root)), None)
        since = _SUPERVISION_SINCE.setdefault(directory, now)
        _SUPERVISION_SINCE.move_to_end(directory)
        if len(_SUPERVISION_SINCE) > _MIGRATION_PAGE:
            _SUPERVISION_SINCE.popitem(last=False)
    configured = getattr(host, "stale_after_seconds", None)
    if type(configured) not in (int, float) or not configured > 0:
        from ....settings.defaults import default_config_int

        configured = default_config_int("lease_stale_without_heartbeat_seconds")
    return float(configured), now - since


class _PlanningDeferred(Exception):
    """原证据已变或暂不可证，保留活跃义务。"""


def _unchanged_first_state(workspace, home, task):
    from ..agent_run_state import (
        build_agent_run_state,
        build_agent_state_locator,
        build_owner_agent_projection,
    )
    from .locator_hygiene import _pending_obligation, read_projection_object
    from .projections import MAX_PROJECTION_STATE_CHECK_BYTES, _read_canonical_snapshot

    root = Path(task.task_workspace_dir)
    directory = root / "work" / "agents" / task.id
    if (not (root.is_relative_to(home / "runs") or root.is_relative_to(workspace / "tasks"))
            or ".." in root.parts
            or str(directory) != task.agent_run_workspace_dir or str(directory) != task.task_dir
            or directory.resolve(strict=True) != directory
            or task.attributes.get("canonical_state_ref") != str(directory / "canonical_state.json")):
        return False
    state = build_agent_run_state(task)
    expected = build_agent_state_locator(task, state)
    owner = read_projection_object(home / "agents" / task.id / "state.json", max_bytes=MAX_PROJECTION_STATE_CHECK_BYTES)
    if owner != build_owner_agent_projection(task, state):
        return False
    for location in (workspace / task.id, directory):
        for name in ("task.json", "run.json"):
            found = read_projection_object(location / name, max_bytes=MAX_PROJECTION_STATE_CHECK_BYTES)
            if found != expected:
                return False
    snapshot = _read_canonical_snapshot(workspace, task.id)
    if not snapshot or snapshot.path != directory / "canonical_state.json" or snapshot.revision != 1:
        return False
    data = snapshot.payload
    if (data.get("status") != "PLANNING" or data.get("heartbeat_at") != task.created_at
            or data.get("updated_at") != task.created_at or _pending_obligation(data)):
        return False
    # 心跳可不升版本；缺字段与空字段不同。首版的统计和执行事实都必须是创建初值。
    empty = {"runner_attempts": 0, "runner_active_attempt_id": "", "runner_abandoned_attempt_ids": [],
             "runner_last_attempt_at": 0.0, "runner_last_error": "", "ended_at": 0.0, "progress": 0.0,
             "last_progress_at": 0.0, "result": "", "current_tool": "", "failure_type": "", "child_ids": [],
             "used_tools": [], "used_skills": [], "artifact_refs": [], "evidence_refs": [], "evidence": [],
             "evidence_packets": [], "capability_gaps": [], "last_progress_summary": "", "paused_at": 0.0,
             "takeover_records": [], "capability_requests": [], "capability_grants": [], "budget_used": {}}
    if any(type(data.get(k)) is not type(v) or data[k] != v for k, v in empty.items()):
        return False
    return not any(key in task.attributes for key in (
        "runner_session", "runner_session_history", "runner_pid", "background_start", "cancel_subagents",
        "orphan_stop_pending", "pending_inputs", "task_control", "guidance_recovery", "runtime_closeout_pending",
    ))


def _active_planning_version(service, key, home):
    directory = _capacity_for_workspace(service.workspace)
    if directory != service.run_index.capacity_directory or directory != home / "workspace/runtime/services/subagent_capacity":
        return None
    generation = _index_generation(service.run_index)
    with _capacity_index(directory).committed() as db:
        row = db.execute(
            "SELECT o.generation,o.version FROM cap_occupancy o JOIN cap_projects p ON p.path=o.project "
            "WHERE o.project=? AND o.run_id=? AND o.active=1 AND o.deleted=0 AND o.intent IS NULL "
            "AND p.complete=1 AND p.generation=o.generation AND o.generation=? AND o.version>0",
            (str(service.workspace), key, generation),
        ).fetchone()
    return row


def _planning_binding(repo, workspace, task):
    from ....tooling.process_registry import observed_process_identity_gone
    from ..lifecycle_runner_attempts import _quiet_child_binding
    from ..run_authority import planning_identity

    binding = _quiet_child_binding(task, task.owner)
    row = repo.get_attempt(binding.attempt_id)
    if not row:
        return None
    metadata = row["metadata_json"]
    origin = json.loads(metadata).get("planning_origin")
    if not isinstance(origin, dict):
        return None
    pid, birth = origin.get("pid"), origin.get("birth")
    domain = planning_host_domain()
    if (not domain or not origin.get("parent_attempt_id") or type(pid) is not int or pid <= 0
            or not isinstance(birth, str) or not birth
            or origin != dict(planning_identity(workspace, task), pid=pid, birth=birth, domain=domain,
                              parent_attempt_id=origin["parent_attempt_id"])):
        return None
    if not observed_process_identity_gone(pid, birth):
        raise _PlanningDeferred
    return replace(binding, require_closed_parent=True, planning_metadata=metadata)


def _planning_parent_ended(store, binding):
    from ....conversation.models import THREAD_TASK_LINK_INACTIVE_STATUSES

    # 对齐 dispatch/conversation_lifecycle_gate：未绑定仍可派发，completed/done 可能仍有后台执行权。
    # 此处不扫描线程历史；限定为不可接续且不需要额外检查后台执行态的明确关闭。
    origin = json.loads(binding.planning_metadata)["planning_origin"]
    link = store.tasks.load(binding.task_id)
    thread = store.threads.load(origin["thread"])
    if (not thread or thread.thread_id != origin["thread"] or thread.owner_id != binding.owner_id
            or thread.owner_home != str(store.storage.root.parents[4])):
        return False
    return bool(link and link.task_id == binding.task_id == origin["task"]
                and link.thread_id == origin["thread"] and link.thread_id
                and link.status in THREAD_TASK_LINK_INACTIVE_STATUSES - {"completed", "done"}
                and not link.work_kind and not link.pending_prompt and not link.cutoff_continuation
                and not link.input_dependency_refs and not link.run_epoch)


def _settle_never_started(service, task, now):
    """先在门外取候选，原创建门→规范守卫→唤醒发表门→权威事务内复核。失败保留原名额。"""
    from ....conversation.store import ConversationStore
    from ....conversation.store_wake_publication import _task_index_guard, root_wake_pending
    from ....runtime_db.current_obligations import NEVER_STARTED
    from ....runtime_db.repository import RuntimeRepository
    from ....runtime_db.schema import runtime_db_path, runtime_evidence_paths
    from ..run_authority import planning_owner_home
    from .projections import repair_terminal_projection
    from .service import mutate_existing_subagent_metadata

    workspace = service.workspace
    home = planning_owner_home(workspace, task)
    if home is None or tuple(runtime_evidence_paths(home)) != (runtime_db_path(home),):
        return "unsupervised"
    if not _unchanged_first_state(workspace, home, task):
        return "unsupervised"
    repo = RuntimeRepository(runtime_db_path(home), existing_only=True)
    binding = _planning_binding(repo, workspace, task)
    if binding is None:
        return "unsupervised"
    version = _active_planning_version(service, task.id, home)
    if version is None:
        raise _PlanningDeferred
    store = ConversationStore(workspace.parent / "conversations", initialize=False)
    storage = store.storage
    from ....user_space import kept_files

    wake_dir_ready = (
        storage.wake_queue_dir.is_dir()
        or kept_files.will_use_kept(storage.wake_queue_dir / "urgent" / "probe.json")
        or kept_files.active_dir(storage.wake_queue_dir / "urgent") is not None
    )
    if not storage.tasks_dir.is_dir() or not wake_dir_ready or not _planning_parent_ended(store, binding):
        raise _PlanningDeferred
    prior = repo.quiet_child_status(binding)
    if prior not in {"created", "cancelled"}:
        raise _PlanningDeferred

    def close(current):
        if (current != task or _planning_binding(repo, workspace, current) != binding
                or not _unchanged_first_state(workspace, home, current)
                or _active_planning_version(service, task.id, home) != version
                or not service.run_index.has_published_projection(service.run_index._prepare_projection(current))
                or tuple(runtime_evidence_paths(home)) != (repo.db_path,)):
            raise _PlanningDeferred
        with (_task_index_guard(storage, exclusive=True, blocking=False),
              locked_json_path(storage.task_path(binding.task_id), blocking=False)):
            if not _planning_parent_ended(store, binding) or root_wake_pending(storage, binding.wake_ids(), "", 64):
                raise _PlanningDeferred
            if prior == "created":
                result = repo.settle_agent_run(
                    agent_run_id=binding.agent_run_id, attempt_id=binding.attempt_id, status="cancelled",
                    expected_attempt_status="pending", require_no_tool_operations=True, quiet_child=binding,
                    payload={"status": "cancelled", "runtime_reason": NEVER_STARTED, "run_id": task.id,
                             "parent_run_id": task.parent_id, "effect_outcome": "not_started"},
                )
                if not result["settled"]:
                    raise _PlanningDeferred
            elif repo.quiet_child_status(binding) != prior:
                raise _PlanningDeferred
        current.attributes["cancel_subagents"] = {
            "cancel_status": "CANCELLED", "source": "owner_capacity", "reason": NEVER_STARTED,
            "cancelled_at": now, "previous_status": current.status, "abandoned_attempt_id": binding.attempt_id,
            "effect_outcome": "not_started",
        }
        current.status = "CANCELLED"
        current.failure_type = "cancelled"
        current.updated_at = current.ended_at = now

    with try_subagent_creation_guard(workspace) as acquired:
        if not acquired:
            raise _PlanningDeferred
        saved = mutate_existing_subagent_metadata(workspace, task.id, close, blocking=False)

        # 冷项目可能没有常驻 Manager 接收投影重放。先补当前 owner 镜像，忙时仍由原耐久登记重放。
        def confirm(current):
            if current != saved:
                raise _PlanningDeferred

        context = SimpleNamespace(workspace=workspace, persistence=service, owner_home_dir=str(home))
        try:
            repair_terminal_projection(context, saved, confirm)
        except (OSError, _PlanningDeferred, sqlite3.Error, SubagentRunIndexUnavailable):
            logger.debug("planning projection pending run_id=%s", task.id)
    return "settled"


# LLM: 只在本项目自身规范守卫内读权威记录；终态经本地索引提交、退出事务时由原 stage/settle 结清投影占用，
#   与正常保存同一锁序（规范守卫→本地索引→owner 投影）。规范记录缺失或不可读时不能证明终态，占用保留。
# 函数用途: 结清一个已终态的活跃占用，或判定它是否仍有存活 runner；返回 settled/supervised/unsupervised。
def _settle_or_classify_run(service, run_id, now, blocking=True):
    from .service import _canonical_state_guard_path

    if not (service.workspace / run_id / "task.json").is_file():
        with service.run_index.committed() as local:
            local.execute("BEGIN")
            row = local.execute("SELECT active,pending FROM run_runs WHERE root_key=? AND run_id=?", (local.root_key, run_id)).fetchone()
            pending = local.execute("SELECT 1 FROM run_pending_commits WHERE root_key=? AND run_id=?", (local.root_key, run_id)).fetchone()
        if row is not None and tuple(row) == (0, 0) and pending is None:
            return "settled_local_closed"
        return "unsupervised"
    with locked_json_path(_canonical_state_guard_path(service.workspace, SimpleNamespace(id=run_id)), blocking=blocking):
        try:
            task = service.load(run_id)
        except (OSError, ValueError, TypeError, LookupError, sqlite3.Error, RecoverableRuntimeError):  # keep: 坏/缺规范记录不能证明终态，按无人监管保留并列出
            return "unsupervised"
        if task.id != run_id:
            return "unsupervised"
        if task_status_in(task.status, SUBAGENT_ENDED_STATUSES):
            with service.run_index.upserting(task) as local:
                # 本地索引早已是终态时 upsert 不记容量变化；按同一已提交行补记，交给事务出口的正常 settle。
                if run_id not in local.owner_capacity_changes:
                    service.run_index._record_capacity_change(local, run_id)
            return "settled"
        if has_fresh_runner_session(task, now=now):
            return "supervised"
        if task.status != "PLANNING" or task.state_revision != 1 or not task.owner:
            return "unsupervised"
    # 不能持规范守卫反取创建锁。外层只筛候选，所有可变事实在原写门内复核。
    from ....runtime_db.current_obligations import NEVER_STARTED
    from ..lifecycle_runner_attempts import _NotQuiet

    try:
        result = _settle_never_started(service, task, now)
    except _NotQuiet:
        return "unsupervised"
    except _PlanningDeferred:
        return "planning_wait"
    except Exception as exc:  # noqa: BLE001 一条冷记录异常不能挡住同页其它运行，也不能作为退出证明
        logger.debug("planning settlement deferred run_id=%s error=%s", run_id, type(exc).__name__)
        return "planning_wait"
    if result == "settled":
        logger.info("CAPACITY_NEVER_STARTED run_id=%s parent_id=%s reason=%s effect=not_started",
                    run_id, task.parent_id, NEVER_STARTED)
    return result


# LLM: 只处理无未结 intent 的项目；complete=1 做完整无人监管核查与告警，complete=0 只做部分终态结清而不标告警。
#   未标记项目须本进程已观察满阈值且运行索引静默满阈值才读规范记录；
#   已标记项目在源戳变化（有人写过索引）时复核，全部转为有人监管或已结清才清除标记。
#   自身结清会改动源戳，记下写后源戳并沿用原静默起点，自己的写入不冒充监管心跳。
# 函数用途: 对一个项目做一页无人监管核查，终态结清、非终态陈旧只标记告警；返回本项目是否还有下一页。
def _supervise_project(projection, path, old_issue, window, *, commit=None, allow_incomplete=False, service=None):
    stale_after, observed_for = window
    key = projection.workspace, path
    marked = old_issue == UNSUPERVISED_ACTIVE_RUNS_ISSUE
    stamp = _project_source_stamp(path)
    if stamp is None or stamp[1] is None:
        # 运行索引缺失或不可读：由代次核验与原库存维护处理，这里不下结论。
        return False
    with _MIGRATION_LOCK:
        prior = _SUPERVISION_CHECKED.get(key)
    unchanged = prior is not None and prior.stamp == stamp
    quiet_since = prior.quiet_since if unchanged else max(
        info[3] for info in stamp[1:] if info is not None) / 1e9
    resume = unchanged and bool(prior.after_run)
    if not resume:
        # 父回合终结和创建者退出都不一定改变项目索引，只让有首版证明的候选复用原节流复核。
        if unchanged and ((prior.marked and not prior.planning_wait) or time.monotonic() < prior.recheck_at):
            return False
        if not allow_incomplete and not marked and (
            time.time() - quiet_since < stale_after or observed_for < stale_after
        ):
            return False
    after_run = prior.after_run if resume else ""
    count = prior.unsupervised_count if resume else 0
    listed = list(prior.unsupervised_ids) if resume else []
    planning_wait = prior.planning_wait if resume else False
    settled = 0
    changed = False
    local_closed_ids: list[str] = []
    try:
        if service is None:
            service = _capacity_maintenance_service(projection.workspace, path, commit)
        with projection.committed() as db:
            run_ids = [run_id for (run_id,) in db.execute(
                "SELECT run_id FROM cap_occupancy INDEXED BY idx_cap_occupancy_active_key "
                "WHERE active=1 AND project=? AND run_id>? AND intent IS NULL ORDER BY run_id LIMIT ?",
                (path, after_run, _MIGRATION_PAGE),
            )]
        now = time.time()
        for run_id in run_ids:
            verdict = _capacity_write(commit, partial(_settle_or_classify_run, service, run_id, now, commit is None))
            if verdict == "settled":
                settled += 1
            elif verdict == "settled_local_closed":
                local_closed_ids.append(run_id)
            elif verdict in {"unsupervised", "planning_wait"} and not allow_incomplete:
                planning_wait |= verdict == "planning_wait"
                count += 1
                if len(listed) < UNSUPERVISED_LISTED_IDS:
                    listed.append(run_id)
        if local_closed_ids:
            def _clear_local_closed():
                with projection.connect(write=True) as db:
                    cleared = 0
                    for rid in local_closed_ids:
                        cleared += db.execute(
                            "UPDATE cap_occupancy SET active=0,deleted=0,tombstone_at=0 "
                            "WHERE project=? AND run_id=? AND active=1 AND intent IS NULL",
                            (path, rid),
                        ).rowcount
                    return cleared
            settled += _capacity_write(commit, _clear_local_closed)
        more = len(run_ids) == _MIGRATION_PAGE
        if not allow_incomplete and not more and bool(count) != marked:
            changed = _capacity_write(commit, partial(_set_unsupervised_issue, projection, path, bool(count)))
    except (OSError, ValueError, sqlite3.Error, OwnerCapacityUnavailable, SubagentRunIndexUnavailable) as error:
        logger.warning("subagent capacity supervision deferred: %s", type(error).__name__)
        return False
    if settled:
        logger.info("CAPACITY_RESIDUAL_SETTLED project=%s settled=%d effect=occupancy_released_terminal_runs",
                    Path(path).parent.name, settled)
    if not allow_incomplete and not more and changed and count:
        logger.warning(
            "CAPACITY_RESIDUAL_UNSUPERVISED reason_code=capacity_residual_unsupervised project=%s "
            "unsupervised=%d run_ids=%s effect=occupancy_kept_not_released next_action=%s",
            Path(path).parent.name, count, ",".join(listed) + (f",+{count - len(listed)}" if count > len(listed) else ""),
            "retained_insufficient_evidence",
        )
    after = _project_source_stamp(path) or stamp
    check = _SupervisionCheck(after, quiet_since, bool(count) and not more and not allow_incomplete,
                              time.monotonic() + _PROJECT_DEFERRAL_RECHECK_SECONDS,
                              run_ids[-1] if more else "", count if more else 0, tuple(listed) if more else (),
                              planning_wait)
    with _MIGRATION_LOCK:
        _SUPERVISION_CHECKED[key] = check
        _SUPERVISION_CHECKED.move_to_end(key)
        if len(_SUPERVISION_CHECKED) > _MIGRATION_PAGE:
            _SUPERVISION_CHECKED.popitem(last=False)
    return more


def _set_unsupervised_issue(projection, path, unsupervised):
    with projection.connect(write=True) as db:
        if unsupervised:
            # 只占用空问题位；库存维护写下的其它问题码优先保留。
            return bool(db.execute("UPDATE cap_projects SET issue=? WHERE path=? AND complete=1 AND issue=''",
                                   (UNSUPERVISED_ACTIVE_RUNS_ISSUE, path)).rowcount)
        return bool(db.execute("UPDATE cap_projects SET issue='' WHERE path=? AND issue=?",
                               (path, UNSUPERVISED_ACTIVE_RUNS_ISSUE)).rowcount)


def owner_capacity_source_page(home, cursor):
    """没有容量目录时，只读一页项目名；普通工作区别触发建库，旧运行盘仍由原库存维护接手。"""
    from ....user_space.directory_paging import directory_page as read_owner_page

    directory = owner_capacity_dir(home)
    if directory is None:
        return False, {}
    generation = directory_generation(directory)
    if generation is not None:
        return (directory, generation[:2], _file_identity(directory.parent)), {}
    workspace = directory.parent.parent.parent
    parts = ("runtime", "workspaces")
    names, next_cursor, complete = read_owner_page(
        workspace, parts, cursor, _MIGRATION_PAGE, require_dir_fd=False,
    )
    for name in names:
        project = workspace.joinpath(*parts, name)
        try:
            info = project.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400:
            try:
                child = project / "subagents"
                child_info = child.lstat()
            except FileNotFoundError:
                continue
            return (child, (child_info.st_dev, child_info.st_ino), (info.st_dev, info.st_ino)), {}
        elif stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            # 原发现器把不可信项目登记为未知，不能因未跟随链接把范围当空。
            return (project, (info.st_dev, info.st_ino), _file_identity(project.parent)), {}
    return False, {} if complete else next_cursor


def maintain_owner_capacity(home, *, commit_transition=None, source=None, on_progress=None):
    """返回 False 表示队列满，owner 维护保留下一片唤回责任。"""
    directory = owner_capacity_dir(home)
    if directory is not None and commit_transition is not None:
        from ....io.sqlite_pool import nonblocking_sqlite_checkout

        def publish(operation):
            def nonblocking_write():
                with nonblocking_sqlite_checkout():
                    return operation()
            return commit_transition(nonblocking_write)

        def open_source():
            if not source:
                return None
            path, identity, parent_identity = source
            if _file_identity(path.parent) != parent_identity or _file_identity(path) != identity:
                return None
            return _capacity_index(directory)

        try:
            projection = publish(open_source)
            if projection is None:
                return False
            more = _maintain_capacity_slice(projection, page_limit=1, commit=publish, on_progress=on_progress)
            publish(projection.checkpoint_oversized_wal)
            if more:
                return False
            # 未就绪的原库存、跨库意图仍由原索引承载；下拍保留真实维护责任。
            with projection.committed() as db:
                unresolved = db.execute(
                    "SELECT 1 FROM cap_projects WHERE complete=0 UNION ALL "
                    "SELECT 1 FROM cap_occupancy WHERE intent IS NOT NULL LIMIT 1"
                ).fetchone()
            return unresolved is None
        except (BlockingIOError, sqlite3.OperationalError, SubagentRunIndexUnavailable) as error:
            logger.warning("subagent owner capacity maintenance deferred: %s", type(error).__name__)
            return False
    if directory is not None and (directory.exists() or (directory.parent.parent / "workspaces").exists()):
        return _start_owner_capacity_maintenance(directory)
    return True


@dataclass
class _GatewayCapacityHost:
    root: Path
    closed: bool = False
    # RF-W8：部署键 lease_stale_without_heartbeat_seconds 的取值；None 时无人监管核查用缺省值。
    stale_after_seconds: float | None = None


def resume_owner_capacity_maintenance(root, *, stale_after_seconds=None):
    root = Path(os.path.abspath(root))
    with _MIGRATION_LOCK:
        host = _MIGRATION_GATEWAY_ROOTS.get(root)
        if host is None or host.closed:
            host = _GatewayCapacityHost(root)
            _MIGRATION_GATEWAY_ROOTS[root] = host
        if stale_after_seconds is not None:
            host.stale_after_seconds = stale_after_seconds
        return host


def _start_owner_capacity_maintenance(directory, *, ensure_followup=False):
    global _MIGRATION_THREAD
    directory = Path(os.path.abspath(directory))
    workspace_identity = _file_identity(directory.parent.parent.parent)
    with _MIGRATION_LOCK:
        hosts = tuple(_MIGRATION_GATEWAY_ROOTS.values())
        host = next((owner for owner in hosts if directory.is_relative_to(owner.root)), None)
        if host is not None and host.closed:
            return True
        if _MIGRATION_STOP:
            return False
        if directory in _MIGRATION_ACTIVE:
            if ensure_followup:
                _MIGRATION_FOLLOWUP[directory] = workspace_identity
            return True
        if directory == _MIGRATION_CURRENT:
            return False
        if len(_MIGRATION_ACTIVE) >= _MIGRATION_PAGE:
            return False
        _MIGRATION_ACTIVE.add(directory)
        _MIGRATION_PENDING.append((directory, workspace_identity, host, ensure_followup))
        if _MIGRATION_THREAD is None:
            worker = threading.Thread(target=_maintain_owner_capacities, name="subagent-owner-capacity", daemon=True)
            _MIGRATION_THREAD = worker
            try:
                worker.start()
            except BaseException:
                _MIGRATION_THREAD = None
                _MIGRATION_PENDING.pop()
                _MIGRATION_ACTIVE.remove(directory)
                raise
        _MIGRATION_LOCK.notify()
    return True


def _maintain_owner_capacities():
    global _MIGRATION_THREAD, _MIGRATION_CURRENT, _MIGRATION_STOP
    while True:
        with _MIGRATION_LOCK:
            _MIGRATION_LOCK.wait_for(lambda: _MIGRATION_PENDING or _MIGRATION_STOP)
            if _MIGRATION_STOP:
                _MIGRATION_THREAD = None
                _MIGRATION_STOP = False
                _MIGRATION_LOCK.notify_all()
                return
            directory, workspace_identity, host, ensure_followup = _MIGRATION_PENDING.popleft()
            _MIGRATION_CURRENT = directory
        more = False
        try:
            if (host is None or not host.closed) and _file_identity(directory.parent.parent.parent) == workspace_identity:
                if ensure_followup:
                    # 提交失败/末页并发到达的显式续作优先于静置证明。
                    with _CAPACITY_INDEX_LOCK:
                        cached = _CAPACITY_INDEXES.get((directory, False))
                        if cached is not None:
                            cached[1]._maintenance_idle = None
                more = _run_owner_capacity_maintenance(directory, page_limit=1)
        except Exception as error:  # noqa: BLE001 单 owner 失败不能让共享工人失去其他队列项目
            logger.warning("subagent owner capacity maintenance deferred: %s", type(error).__name__)
        finally:
            with _MIGRATION_LOCK:
                followup = directory in _MIGRATION_FOLLOWUP
                workspace_identity = _MIGRATION_FOLLOWUP.pop(directory, workspace_identity)
                if (more or followup) and directory in _MIGRATION_ACTIVE and not _MIGRATION_STOP:
                    _MIGRATION_PENDING.append((directory, workspace_identity, host, followup))
                else:
                    _MIGRATION_ACTIVE.discard(directory)
                _MIGRATION_CURRENT = None
                host = None
                _MIGRATION_LOCK.notify_all()


def shutdown_owner_capacity_maintenance(root=None, *, timeout=_OWNER_CAPACITY_LOCK_WAIT_SECONDS,
                                        host=None, fence=False):
    """取消本宿主尚未开始的维护片，等待正在提交的片，保留其他宿主的队列。"""
    global _MIGRATION_STOP
    root = Path(os.path.abspath(root)) if root is not None else None

    def selected(directory):
        return directory is not None and (root is None or directory.is_relative_to(root))

    with _MIGRATION_LOCK:
        if fence:
            current = _MIGRATION_GATEWAY_ROOTS.get(root)
            if host is not None and host is not current:
                return True
            if current is not None:
                current.closed = True
        for directory in tuple(_MIGRATION_ACTIVE):
            if selected(directory):
                _MIGRATION_ACTIVE.discard(directory)
                _MIGRATION_FOLLOWUP.pop(directory, None)
        for task in tuple(_MIGRATION_PENDING):
            if selected(task[0]):
                _MIGRATION_PENDING.remove(task)
        for key in tuple(_PROJECT_DEFERRALS):
            if selected(key[0]):
                del _PROJECT_DEFERRALS[key]
        for key in tuple(_SUPERVISION_CHECKED):
            if selected(key[0]):
                del _SUPERVISION_CHECKED[key]
        for directory in tuple(_SUPERVISION_SINCE):
            if selected(directory):
                del _SUPERVISION_SINCE[directory]
        worker = _MIGRATION_THREAD
        stop_worker = worker is not None and not _MIGRATION_ACTIVE
        if stop_worker:
            _MIGRATION_STOP = True
            _MIGRATION_LOCK.notify()
        elif worker is not None:
            if not _MIGRATION_LOCK.wait_for(lambda: not selected(_MIGRATION_CURRENT), timeout=timeout):
                return False
    if stop_worker:
        worker.join(timeout=timeout)
        if worker.is_alive():
            return False
    with _CAPACITY_INDEX_LOCK:
        directories = {directory for directory, _ in _CAPACITY_INDEXES if selected(directory)}
        for key in tuple(_CAPACITY_INDEXES):
            if key[0] in directories:
                del _CAPACITY_INDEXES[key]
    with _INDEX_GENERATION_LOCK:
        if root is None:
            _INDEX_GENERATION_CACHE.clear()
        else:
            for key in tuple(_INDEX_GENERATION_CACHE):
                if Path(key[0]).is_relative_to(root):
                    del _INDEX_GENERATION_CACHE[key]
    if directories:
        from ....io.sqlite_pool import invalidate

        for directory in directories:
            invalidate(directory / _CapacityIndex.filename)
    with _RECLAIM_SWEEP_LOCK:
        for key in tuple(_RECLAIM_SWEEP_STATE):
            if selected(key):
                _RECLAIM_SWEEP_STATE.pop(key, None)
    if root is None:
        _CAP_ENABLED_ROOTS.clear()
    else:
        for item in tuple(_CAP_ENABLED_ROOTS):
            if Path(item).is_relative_to(root):
                _CAP_ENABLED_ROOTS.discard(item)
    return True


class _ReservationHostDomain:
    def __init__(self, startup_hostname: str) -> None:
        try:
            self._namespace = (os.readlink("/proc/self/ns/pid") or None) if sys.platform == "linux" else ""
        except OSError:
            self._namespace = None
        self.startup_domain = self.digest(startup_hostname)
        self._stable: str | None = None
        self.machine_domain = ""
        self._lock = threading.Lock()

    def digest(self, source: str) -> str:
        if not source or self._namespace is None:
            return ""
        return hashlib.sha256(os.fsencode(f"{source}\0{self._namespace}")).hexdigest()

    def primary(self) -> str:
        # 首次观察只取一次，避免自由线程并发起步时各自选中不同来源。
        with self._lock:
            if self._stable is None:
                try:
                    source = host_identity.stable_host_source(
                        read_macos_uuid=partial(host_identity.macos_platform_uuid, _OWNER_CAPACITY_LOCK_WAIT_SECONDS),
                    )
                except UnicodeError:
                    source = ""
                self.machine_domain = self.digest(source)
                self._stable = self.machine_domain or self.startup_domain or self.digest(host_identity.current_hostname())
            return self._stable


_reservation_host = _ReservationHostDomain(host_identity.process_start_hostname)


def planning_host_domain() -> str:
    """未派发结清必须核对稳定机器与 PID 域；不接受旧预留兼容的主机名兜底。"""
    _reservation_host.primary()
    return _reservation_host.machine_domain


def _reservation_creator_domain() -> str:
    return _reservation_host.primary()


@lru_cache(maxsize=1)
def _reservation_creator_identity(pid):
    return _reservation_creator_domain(), process_start_time(pid)


def _reset_capacity_after_fork():
    global _CAPACITY_INDEX_LOCK, _CAPACITY_INDEXES
    global _MIGRATION_LOCK, _MIGRATION_PENDING, _MIGRATION_ACTIVE, _MIGRATION_FOLLOWUP, _MIGRATION_THREAD
    global _MIGRATION_STOP, _MIGRATION_CURRENT, _MIGRATION_GATEWAY_ROOTS, _PROJECT_DEFERRALS
    global _SUPERVISION_SINCE, _SUPERVISION_CHECKED
    global _IN_FLIGHT_INTENTS_LOCK, _IN_FLIGHT_INTENTS
    global _ACTIVE_SNAPSHOTS_LOCK, _ACTIVE_CAPACITY_SNAPSHOTS
    global _RECLAIM_SWEEP_LOCK, _RECLAIM_SWEEP_STATE
    global _INDEX_GENERATION_LOCK, _INDEX_GENERATION_CACHE
    global _HEALTH_LOCK, _HEALTH_STATE
    global _reservation_host
    # 子进程可能进入新的 PID namespace，也不能继承父线程正在初始化的锁。
    _reservation_host = _ReservationHostDomain(host_identity.process_start_hostname)
    _reservation_creator_identity.cache_clear()
    _CAPACITY_INDEX_LOCK = threading.Lock()
    _CAPACITY_INDEXES = OrderedDict()
    _INDEX_GENERATION_LOCK = threading.Lock()
    _INDEX_GENERATION_CACHE = OrderedDict()
    _HEALTH_LOCK = threading.Lock()
    _HEALTH_STATE = _initial_health_state()
    health_metrics.register_health_provider("execution", "subagent_owner_capacity", owner_capacity_health_snapshot)
    _MIGRATION_LOCK = threading.Condition()
    _MIGRATION_PENDING = deque()
    _MIGRATION_FOLLOWUP = {}
    _MIGRATION_ACTIVE = set()
    _MIGRATION_THREAD = _MIGRATION_CURRENT = None
    _MIGRATION_STOP = False
    _MIGRATION_GATEWAY_ROOTS = WeakValueDictionary()
    _PROJECT_DEFERRALS = OrderedDict()
    _SUPERVISION_SINCE = OrderedDict()
    _SUPERVISION_CHECKED = OrderedDict()
    _IN_FLIGHT_INTENTS_LOCK = threading.Lock()
    _IN_FLIGHT_INTENTS = {}
    _ACTIVE_SNAPSHOTS_LOCK = threading.Lock()
    _ACTIVE_CAPACITY_SNAPSHOTS = {}
    _RECLAIM_SWEEP_LOCK = threading.Lock()
    _RECLAIM_SWEEP_STATE = OrderedDict()
    _CAP_ENABLED_ROOTS.clear()


atexit.register(shutdown_owner_capacity_maintenance, timeout=0)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_capacity_after_fork)


def _capacity_source_stamp(directory, project):
    # 只证明一次只读核查可省，不证明准入；最多观察一个已完成项目，不跨项目扫描。
    owner_root = _owner_root_for_capacity_dir(Path(directory))
    use_runtime_db = owner_root is not None and _is_cap_family_marked(owner_root)
    db = kept_files.db_path_for_root(owner_root, "user") if use_runtime_db else directory / _CapacityIndex.filename
    anchor = owner_root if use_runtime_db else directory
    result = []
    try:
        for path in (anchor, db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-journal"),
                     directory / _LEDGER_NAME, directory.parent.parent / "workspaces"):
            try:
                info = path.lstat()
            except FileNotFoundError:
                result.append(None)
            else:
                if stat.S_ISLNK(info.st_mode):
                    return None
                result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    except OSError:
        return None
    if not result[0] or not result[1] or result[3] is not None:
        return None
    if result[2] is not None and result[2][2] >= _OWNER_CAPACITY_JOURNAL_SIZE_LIMIT_BYTES:
        return None
    if project:
        stamp = _project_source_stamp(project)
        if not stamp or not stamp[0] or not stamp[1]:
            return None
        result.extend(stamp)
    return tuple(result)


def _capacity_idle_proof(projection):
    directory = projection.workspace
    try:
        start = _capacity_source_stamp(directory, None)
        if start is None:
            return None
        with projection.committed() as db:
            covered = db.execute("SELECT complete,verified_after FROM cap_coverage").fetchone()
            progress = db.execute(
                "SELECT after_project,retry_pass FROM cap_maintenance_progress WHERE only_row=1",
            ).fetchone()
            if (not covered or not covered[0] or covered[1] or not progress or progress[0] or progress[1]
                    or db.execute("SELECT 1 FROM cap_occupancy WHERE active=1 LIMIT 1").fetchone()
                    or db.execute("SELECT 1 FROM cap_occupancy WHERE intent IS NOT NULL LIMIT 1").fetchone()):
                return None
            rows = db.execute("SELECT path,generation,complete,issue FROM cap_projects LIMIT 2").fetchall()
        if len(rows) > 1:
            return None
        project = None
        if rows:
            path, generation, complete, issue = rows[0]
            project = Path(path)
            if (not complete or issue or not project.is_relative_to(_project_source(projection)) or
                    _inspect_project(path) != "" or
                    _index_generation(SimpleNamespace(path=project / SubagentRunIndex.filename)) != generation):
                return None
        # 到这里已排除活跃占用、多项目和欠账；勿给忙碌 owner 再解码一遍预留账本。
        if start[4] is not None:
            ledger = _read_ledger(directory)
            if ledger["reservations"] or (ledger["workspaces"] and ledger["workspaces"] != [str(project)]):
                return None
        stamp = _capacity_source_stamp(directory, project)
        if stamp is not None and stamp[:len(start)] == start:
            return project, stamp, time.monotonic() + _PROJECT_DEFERRAL_RECHECK_SECONDS
    except (OSError, ValueError, TypeError, sqlite3.Error, OwnerCapacityUnavailable, SubagentRunIndexUnavailable):
        return None


def _run_owner_capacity_maintenance(directory, *, page_limit=_MIGRATION_PAGE):
    workspace = directory.parent.parent.parent
    if directory_generation(workspace) is None:
        # 已删除 owner 由下一次真实请求初始化，过期维护线程不冒充该请求重建。
        return False
    projection = _capacity_index(directory)
    proof = getattr(projection, "_maintenance_idle", None)
    if proof is not None and time.monotonic() < proof[2] and _capacity_source_stamp(directory, proof[0]) == proof[1]:
        return False
    projection._maintenance_idle = None
    more = _maintain_capacity_slice(projection, page_limit=page_limit)
    projection.checkpoint_oversized_wal()
    if not more:
        projection._maintenance_idle = _capacity_idle_proof(projection)
    return more


def _read_capacity_discovery(projection):
    try:
        with projection.committed() as db:
            return bool(_discovery_state(db)[0])
    except SubagentRunIndexUnavailable as error:
        cause = error.__cause__
        if not isinstance(cause, sqlite3.OperationalError) or getattr(cause, "sqlite_errorname", None) != "SQLITE_BUSY_RECOVERY":
            raise
    # 只有维护写侧可借用已验证的可写连接接手原生 WAL 恢复。读快照复核仍走原只读门。
    with projection.connect() as writer:
        _discovery_state(writer)
    with projection.committed() as db:
        return bool(_discovery_state(db)[0])


def _advance_reclaim_sweep_cycle(
    directory: Path,
    cursor_before: str,
    cursor_after: str,
    freed: int,
    *,
    still_expired: bool,
) -> bool:
    """推进并判定过期预留清扫是否仍有未巡检游标；零回收完成整圈后返回 False。"""
    key = Path(os.path.abspath(directory))
    with _RECLAIM_SWEEP_LOCK:
        if not still_expired:
            _RECLAIM_SWEEP_STATE.pop(key, None)
            return False
        if freed > 0:
            _RECLAIM_SWEEP_STATE[key] = (cursor_after, False)
            _RECLAIM_SWEEP_STATE.move_to_end(key)
            while len(_RECLAIM_SWEEP_STATE) > _RECLAIM_SWEEP_STATE_MAX_ENTRIES:
                _RECLAIM_SWEEP_STATE.popitem(last=False)
            return True
        if cursor_after == cursor_before:
            _RECLAIM_SWEEP_STATE.pop(key, None)
            return False
        state = _RECLAIM_SWEEP_STATE.get(key)
        anchor, wrapped = (cursor_before, False) if state is None else state
        step_wrapped = cursor_after <= cursor_before
        if not anchor:
            if step_wrapped:
                _RECLAIM_SWEEP_STATE.pop(key, None)
                return False
            next_state = (anchor, False)
        elif not wrapped:
            if step_wrapped and cursor_after >= anchor:
                _RECLAIM_SWEEP_STATE.pop(key, None)
                return False
            next_state = (anchor, step_wrapped)
        else:
            if step_wrapped or cursor_after >= anchor:
                _RECLAIM_SWEEP_STATE.pop(key, None)
                return False
            next_state = (anchor, True)
        _RECLAIM_SWEEP_STATE[key] = next_state
        _RECLAIM_SWEEP_STATE.move_to_end(key)
        while len(_RECLAIM_SWEEP_STATE) > _RECLAIM_SWEEP_STATE_MAX_ENTRIES:
            _RECLAIM_SWEEP_STATE.popitem(last=False)
        return True


def _maintain_capacity_slice(projection, *, page_limit=_MIGRATION_PAGE, commit=None, on_progress=None):
    discovered = (_read_capacity_discovery(projection) if commit is None else
                  _capacity_write(commit, partial(_read_capacity_discovery, projection)))
    if not discovered:
        native = native_directory_cursor_supported()
        if native or commit is not None:
            deadline = time.monotonic() + _DISCOVERY_TICK_SECONDS
            progressed = False
            for _ in range(_DISCOVERY_TICK_PAGES):
                if native:
                    discovered, published = _advance_native_discovery(projection, commit=commit)
                else:
                    discovered, published = _advance_discovery_page(projection, _portable_capacity_page, commit)
                progressed |= published
                if on_progress and published:
                    on_progress()
                if discovered or time.monotonic() >= deadline:
                    break
            if not discovered:
                # 连续源变化没有有效进度时等维护时钟，避免回队后空转。
                return progressed
        elif not _portable_discovery(projection):
            return False
    _verify_project_generations(projection, commit=commit)

    reclaim_more = False
    if commit is None:
        try:
            wall_now = time.time()
            if _has_expired_reservations(projection.workspace, now=wall_now, min_expires_at=1_000_000_000.0):
                for _ in range(_DISCOVERY_TICK_PAGES):
                    ledger_now = _read_ledger(projection.workspace)
                    cursor_before = ledger_now.get("reclaim_after", "")
                    freed = _reclaim_expired(
                        projection.workspace, ledger_now, wall_now, min_expires_at=1_000_000_000.0,
                    )
                    ledger_after = _read_ledger(projection.workspace)
                    cursor_after = ledger_after.get("reclaim_after", "")
                    if on_progress and freed:
                        on_progress()
                    still_expired = any(
                        1_000_000_000.0 <= row["expires_at"] <= wall_now
                        for row in ledger_after["reservations"].values()
                    )
                    reclaim_more = _advance_reclaim_sweep_cycle(
                        projection.workspace,
                        cursor_before,
                        cursor_after,
                        freed,
                        still_expired=still_expired,
                    )
                    if not reclaim_more:
                        break
                _set_health({"last_maintenance_at": time.time()})
        except (OwnerCapacityUnavailable, SubagentRunIndexUnavailable, OSError, sqlite3.Error) as error:
            logger.debug("proactive owner reservation reclaim deferred: %s", type(error).__name__)

    with projection.committed() as db:
        progress = db.execute(
            "SELECT after_project,retry_pass FROM cap_maintenance_progress WHERE only_row=1",
        ).fetchone()
        incomplete_count = db.execute("SELECT count(*) FROM cap_projects WHERE complete=0").fetchone()[0]
    _set_health({"stuck_incomplete_projects": int(incomplete_count or 0), "last_maintenance_at": time.time()})
    if progress is None:
        raise OwnerCapacityUnavailable("owner 容量维护游标缺失；请核查容量库存 schema")
    write_options = {"commit": commit, "on_progress": on_progress} if commit is not None else {}
    for _ in range(page_limit):
        after_project, pending = _maintenance_pass(projection, progress[0], **write_options)
        retry = bool(progress[1] or pending)
        following = after_project, int(bool(after_project) and retry)
        if following != progress:
            def publish_cursor(following, progress):
                with projection.connect(write=True) as db:
                    return db.execute(
                        "UPDATE cap_maintenance_progress SET after_project=?,retry_pass=? "
                        "WHERE only_row=1 AND after_project=? AND retry_pass=?",
                        (*following, *progress),
                    ).rowcount
            updated = _capacity_write(commit, partial(publish_cursor, following, progress))
            if on_progress and updated:
                on_progress()
            if not updated:
                # 另一宿主已推进该代的游标，下一片重读后续位置。
                return True
        if not after_project and not retry:
            with projection.committed() as db:
                incomplete_final = db.execute("SELECT count(*) FROM cap_projects WHERE complete=0").fetchone()[0]
            _set_health({"stuck_incomplete_projects": int(incomplete_final or 0), "last_maintenance_at": time.time()})
            return reclaim_more
        progress = following
    return True


def _unindexed_locators(workspace, run_ids, known):
    unresolved = []
    for run_id in run_ids:
        if run_id in known:
            continue
        try:
            os.lstat(workspace / run_id / "task.json")
        except FileNotFoundError:
            continue
        unresolved.append(run_id)
    return unresolved


def _expired_reservation_page(ledger, now, *, min_expires_at: float = 0.0):
    cursor = ledger.get("reclaim_after", "")
    expired = (
        (key, row) for key, row in ledger["reservations"].items()
        if min_expires_at <= row["expires_at"] <= now
    )
    return heapq.nsmallest(_RECLAIM_BATCH + 1, expired, key=lambda item: (item[0] <= cursor, item[0]))


def _claim_expired_reservation_page(directory, ledger, now, *, min_expires_at: float = 0.0):
    page = _expired_reservation_page(ledger, now, min_expires_at=min_expires_at)
    if len(page) <= _RECLAIM_BATCH:
        if ledger.get("reclaim_after"):
            with _owner_transaction(directory):
                latest = _read_ledger(directory)
                latest_page = _expired_reservation_page(latest, now, min_expires_at=min_expires_at)
                if len(latest_page) <= _RECLAIM_BATCH:
                    if latest.pop("reclaim_after", None) is not None:
                        _write_ledger(directory, latest)
                    return latest_page
                page = latest_page
        else:
            return page
    # 多宿主从同一个账本续点取页。先推进续点，再释放 owner 锁做项目和进程核验。
    with _owner_transaction(directory):
        ledger = _read_ledger(directory)
        page = _expired_reservation_page(ledger, now, min_expires_at=min_expires_at)
        if len(page) <= _RECLAIM_BATCH:
            if ledger.pop("reclaim_after", None) is not None:
                _write_ledger(directory, ledger)
            return page
        page.pop()
        ledger["reclaim_after"] = page[-1][0]
        _write_ledger(directory, ledger)
    return page


def _reservation_creator_gone(row):
    pid = row.get("pid")
    domain = row.get("creator_domain")
    if type(pid) is not int or pid <= 0 or not isinstance(domain, str) or not domain:
        return False
    if (domain != _reservation_creator_domain() and domain != _reservation_host.startup_domain
            and domain != _reservation_host.digest(host_identity.current_hostname())):
        return False
    if os.name == "nt":
        return windows_process_alive(pid) is False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return False
    else:
        if linux_process_exited(pid):
            return True
    recorded_start = row.get("creator_start_time")
    return isinstance(recorded_start, str) and start_time_relation(recorded_start, process_start_time(pid)) == "different"


def _missing_reservation_evidence(db, workspace, generation, run_ids):
    _require_owner_coverage(db, publication=True)
    gen_row = db.execute("SELECT generation FROM cap_projects WHERE path=?", (workspace,)).fetchone()
    if gen_row is None or gen_row[0] != generation:
        return None
    known, unresolved = set(), set()
    for run_id in run_ids:
        publication = db.execute(
            "SELECT generation,intent FROM cap_occupancy WHERE project=? AND run_id=?",
            (workspace, run_id),
        ).fetchone()
        if publication is not None and tuple(publication) == (generation, None):
            known.add(run_id)
        elif publication is not None:
            # 暂存发表或其他代次仍有精确 run 记录，保留相应预留。
            unresolved.add(run_id)
    return known, unresolved


def _write_reclaimed_reservation(directory, ledger, reservation_id, row, known, unresolved, *, allow_pruned=False):
    if row.get("published_pending_index") and not allow_pruned and len(known) != len(row["run_ids"]):
        return 0
    del ledger["reservations"][reservation_id]
    if unresolved:
        ledger["reservations"][uuid.uuid4().hex] = {
            **row, "count": len(unresolved), "run_ids": sorted(unresolved), "published_pending_index": True,
        }
    _write_ledger(directory, ledger)
    return row["count"] - len(known) - len(unresolved)


def _reclaim_missing_reservation(directory, reservation_id, workspace, row):
    generation = row.get("project_generation")
    basis = row.get("publication_basis")
    if not generation or not basis or _capacity_for_workspace(workspace) != directory.resolve():
        return 0
    if not _reservation_creator_gone(row):
        return 0

    # 缺失路径上的创建锁会重建目录。用同代投影与创建者退出证明核销，
    # 在账本 CAS 时复核目录，并用 SQLite 写事务隔开并发发表。
    with _owner_transaction(directory):
        ledger = _read_ledger(directory)
        if ledger["reservations"].get(reservation_id) != row or _inspect_project(workspace) is not None:
            return 0
        projection = _capacity_index(directory)
        with nonblocking_sqlite_checkout(), projection.connect(write=True) as db:
            if isinstance(basis, str):
                if basis != projection.capacity_generation_id(db):
                    return 0
            elif basis != list(projection._bound_generation[1]):
                return 0
            evidence = _missing_reservation_evidence(db, row["workspace"], generation, row["run_ids"])
            if evidence is None:
                return 0
            delta = _write_reclaimed_reservation(directory, ledger, reservation_id, row, *evidence)
            if delta > 0 or reservation_id not in ledger["reservations"]:
                _bump_health({"reclaimed_expired_reservations": 1, "reclaimed_expired_slots": max(0, delta)})
            return delta


def _reclaim_expired(directory, ledger, now, *, min_expires_at: float = 0.0):
    freed = 0
    for reservation_id, row in _claim_expired_reservation_page(directory, ledger, now, min_expires_at=min_expires_at):
        run_ids = row["run_ids"]
        unique_ids = list(dict.fromkeys(run_ids))
        if len(unique_ids) > row["count"]:
            continue
        partial_ids = len(unique_ids) < row["count"]
        workspace = Path(row["workspace"])
        try:
            observation = _inspect_project(workspace)
            if observation is None:
                freed += _reclaim_missing_reservation(directory, reservation_id, workspace, row)
            elif observation == "":
                if partial_ids and not _reservation_creator_gone(row):
                    _bump_health({"reclaim_skipped_partial_ids": 1})
                    continue
                with try_subagent_creation_guard(workspace) as acquired:
                    if not acquired:
                        _bump_health({"reclaim_skipped_busy": 1})
                        logger.debug("subagent capacity expiry deferred: creation guard is busy")
                        continue
                    local = SubagentRunIndex(workspace, read_only=True)
                    generation = _index_generation(local)
                    recorded_gen = row.get("project_generation", generation)
                    stale_generation = recorded_gen != generation and not _legacy_generation_matches_inode(
                        recorded_gen, local.path, generation,
                    )
                    # 新代索引不能证明旧代的发表状态，须确认创建者已退出。
                    if stale_generation and not _reservation_creator_gone(row):
                        continue
                    if stale_generation or not unique_ids:
                        with _owner_transaction(directory):
                            current = _read_ledger(directory)
                            if current["reservations"].get(reservation_id) == row:
                                del current["reservations"][reservation_id]
                                _write_ledger(directory, current)
                                freed += row["count"]
                                _bump_health(
                                    {
                                        "reclaimed_expired_reservations": 1,
                                        "reclaimed_expired_slots": row["count"],
                                    }
                                )
                        continue
                    known, in_flight, local_complete = _read_reservation_settlement_evidence(
                        directory, local, row["workspace"], generation, unique_ids,
                    )
                    unindexed = set(_unindexed_locators(workspace, unique_ids, known))
                    unresolved = unindexed | in_flight
                    pruned_gone = bool(
                        row.get("published_pending_index")
                        and local_complete
                        and not in_flight
                        and not unindexed
                        and _reservation_creator_gone(row)
                    )
                    if row.get("published_pending_index") and len(known) != len(unique_ids) and not pruned_gone:
                        continue
                    with _owner_transaction(directory):
                        current = _read_ledger(directory)
                        if current["reservations"].get(reservation_id) == row:
                            delta = _write_reclaimed_reservation(
                                directory, current, reservation_id, row, known, unresolved,
                                allow_pruned=pruned_gone,
                            )
                            freed += delta
                            if delta > 0 or reservation_id not in current["reservations"]:
                                _bump_health(
                                    {
                                        "reclaimed_expired_reservations": 1,
                                        "reclaimed_expired_slots": max(0, delta),
                                    }
                                )
        except (OwnerCapacityUnavailable, SubagentRunIndexUnavailable, OSError, sqlite3.Error) as error:
            logger.debug("subagent capacity expiry deferred: %s", error)
    return freed


def reserve_owner_batch(manager: object, *, count: int, run_ids: list[str], caps: dict[str, int],
                        now: float | None = None) -> OwnerCapacityDecision | None:
    directory = owner_capacity_dir(manager)
    if directory is None or count <= 0 or not caps:
        return None
    run_ids = list(dict.fromkeys(validate_opaque_id(run_id, kind="run_id") for run_id in run_ids))
    if len(run_ids) > count:
        raise ValueError("reservation run IDs exceed the requested slot count")
    clock = time.time() if now is None else float(now)
    own = _workspace_key(manager.workspace)
    was_lazy_empty = manager.persistence.run_index.is_lazy_empty()
    if was_lazy_empty:
        manager.persistence.run_index.ensure_initialized()
    owner_root = _owner_root_for_capacity_dir(directory)
    if _is_cap_lazy_empty(directory) or (owner_root is not None and not _is_cap_family_marked(owner_root)):
        initialize_owner_capacity(manager.persistence)
    elif was_lazy_empty:
        _seed_project_capacity(_capacity_index(directory), manager.persistence.run_index)
    project_generation = _index_generation(manager.persistence.run_index)
    required_project = (own, project_generation)
    creator_pid = os.getpid()
    creator_domain, creator_start_time = _reservation_creator_identity(creator_pid)
    reclaimed = _reclaim_expired(directory, _read_ledger(directory), clock)
    with _owner_transaction(directory):
        ledger = _read_ledger(directory)
        projection = _capacity_index(directory)
        with projection.connect(write=True) as db:
            existing_own = db.execute("SELECT generation FROM cap_projects WHERE path=?", (own,)).fetchone()
            if existing_own is not None and existing_own[0] != project_generation:
                _migrate_project_generation_in_tx(db, own, existing_own[0], project_generation)
            active, reserved = _owner_occupancy(db, ledger, required_project=required_project)
            db.execute("UPDATE cap_projects SET retirement_registered=1 WHERE path=? AND retirement_registered=0", (own,))
            owner_active = active + reserved
            available = max(0, min(cap - owner_active for cap in caps.values()))
            reservation = None
            if count <= available:
                reservation = OwnerCapacityReservation(uuid.uuid4().hex, directory, own, count,
                                                       clock + _OWNER_RESERVATION_LEASE_SECONDS)
                ledger["reservations"][reservation.reservation_id] = {
                    "workspace": own, "run_ids": run_ids, "count": count,
                    "reserved_at": clock, "expires_at": reservation.expires_at, "pid": creator_pid,
                    "project_generation": project_generation,
                    "creator_domain": creator_domain, "creator_start_time": creator_start_time,
                }
                own_complete = db.execute("SELECT complete FROM cap_projects WHERE path=?", (own,)).fetchone()
                if own_complete is not None and own_complete[0] == 1:
                    # 项目消失后巡检会撤销当下覆盖。此前完整的同代投影仍能证明本批 ID 的发表状态。
                    ledger["reservations"][reservation.reservation_id]["publication_basis"] = (
                        projection.capacity_generation_id(db)
                    )
                _write_ledger(directory, ledger)
        return OwnerCapacityDecision(reservation is not None, reservation, owner_active, reserved, reclaimed, available)


# LLM: 创建者持根创建锁、发表前调用：账本里预留仍在就继续；已被回收（过期、当时无人持锁、核实未发表）则本批不得发表。
#   回收方同样须持这把根创建锁，所以从核验到发表结束预留不会被拿走。只读，不取 owner 锁（锁序）。
# 函数用途: 核验一条 owner 预留在当前根创建锁事务内仍然有效。
def owner_reservation_held(reservation: OwnerCapacityReservation) -> bool:
    try:
        ledger = _read_ledger(reservation.directory)
    except OwnerCapacityUnavailable:
        return False
    row = ledger["reservations"].get(reservation.reservation_id)
    return bool(row and row["workspace"] == reservation.workspace and row["count"] == reservation.count
                and row["expires_at"] == reservation.expires_at and not row.get("published_pending_index"))


# LLM: 发表结束或放弃后、已退出根创建锁时调用，幂等删除；已发表孩子由各项目索引继续计数。owner 锁忙或账本不可读时
#   保留原预留，租期过后由回收在根创建锁内核实（已发表的 id 不会释放），期间只是多占名额。
# 函数用途: 结清一条 owner 级整批预留，返回是否删除了账本条目。
def release_owner_reservation(reservation: object, *, manager=None) -> bool:
    if not isinstance(reservation, OwnerCapacityReservation):
        return False
    try:
        expected = _read_ledger(reservation.directory)["reservations"].get(reservation.reservation_id)
        if expected is None:
            return False
        path = Path(reservation.workspace)
        local = (manager.persistence.run_index if manager is not None and _workspace_key(manager.workspace) == str(path)
                 else SubagentRunIndex(path, read_only=True))
        generation = _index_generation(local)
        known, in_flight, _local_complete = _read_reservation_settlement_evidence(
            reservation.directory, local, reservation.workspace, generation, expected["run_ids"],
        )
        if in_flight or _unindexed_locators(path, expected["run_ids"], known):
            return False
        # token 持有者已离开创建门，核验在 owner 短锁外，与过期方靠原 row CAS 竞争。
        with _owner_transaction(reservation.directory):
            ledger = _read_ledger(reservation.directory)
            if ledger["reservations"].get(reservation.reservation_id) != expected:
                return False
            del ledger["reservations"][reservation.reservation_id]
            _write_ledger(reservation.directory, ledger)
        return True
    except (OwnerCapacityUnavailable, SubagentRunIndexUnavailable, OSError) as error:
        logger.debug("subagent capacity release deferred: %s", error)
        return False


# LLM: 绑定只在本次提交（锁内重新准备）期间有效，容量快照据此不重复计入自己的预留。
# 函数用途: 把当前整批预留绑定到本线程上下文。
@contextmanager
def bind_owner_reservation(reservation: object):
    rid = reservation.reservation_id if isinstance(reservation, OwnerCapacityReservation) else ""
    token = _BOUND_RESERVATION.set(rid)
    try:
        yield
    finally:
        _BOUND_RESERVATION.reset(token)


def owner_active_count(manager: object) -> int | None:
    directory = owner_capacity_dir(manager)
    if directory is None:
        return None
    if manager.persistence.run_index.is_lazy_empty() and _is_cap_lazy_empty(directory):
        return 0
    ledger = _read_ledger(directory)
    required_project = (
        None
        if manager.persistence.run_index.is_lazy_empty()
        else (_workspace_key(manager.workspace), _index_generation(manager.persistence.run_index))
    )
    active, reserved = _read_capacity_snapshot(
        directory, lambda db: _owner_occupancy(
            db, ledger, exclude=_BOUND_RESERVATION.get(), required_project=required_project,
        ),
    )
    return active + reserved


__all__ = [
    "OwnerCapacityDecision",
    "OwnerCapacityReservation",
    "OwnerCapacityUnavailable",
    "bind_owner_reservation",
    "owner_active_count",
    "owner_capacity_dir",
    "owner_capacity_health_snapshot",
    "owner_reservation_held",
    "release_owner_reservation",
    "reserve_owner_batch",
]
