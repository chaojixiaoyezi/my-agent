"""按行能力登记及协作待回应读投影；case/请求/证据原文件仍是权威。"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import stat
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from sqlite3 import OperationalError

from ..common import cache_freshness, nofollow_fs
from ..common.json_io import check_io_deadline, locked_json_path
from ..common.nofollow_fs import (
    ensure_private_dir,
    open_directory_beneath,
    open_readonly_file_beneath,
    tighten_private_dir,
)
from ..io.readonly_sqlite import (
    ProjectionPermissionRepairRequired,
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from ..io.sqlite_connection import sqlite_error_details
from ..io.sqlite_scope import ensure_private_sqlite_birth, rebuild_damaged_projection
from ..user_space import kept_file_families, kept_files
from .identity import agent_identity_keys
from .models import AGENT_CAPABILITY_STATUS_AVAILABLE, AgentCapability
from .request_status import is_blocked_request_status, is_declined_request_status

logger = logging.getLogger(__name__)

_LEGACY_LOCK_FILES = (
    ".history-init.lock",
    ".history-access.lock",
    ".history-roster-migration.lock",
    ".history-inventory.lock",
)


_COL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS col_agents (
    root_key TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'legacy',
    PRIMARY KEY(root_key, agent_id)
);
CREATE TABLE IF NOT EXISTS col_active_agents (
    root_key TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    load REAL NOT NULL,
    PRIMARY KEY(root_key, agent_id)
);
CREATE INDEX IF NOT EXISTS idx_col_active_agents_order ON col_active_agents(root_key, load, agent_id);
CREATE TABLE IF NOT EXISTS col_agent_features (
    root_key TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    feature TEXT NOT NULL,
    PRIMARY KEY(root_key, agent_id, feature)
);
CREATE INDEX IF NOT EXISTS idx_col_agent_features_feature ON col_agent_features(root_key, feature, agent_id);
CREATE TABLE IF NOT EXISTS col_cases (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY(root_key, case_id)
);
CREATE INDEX IF NOT EXISTS idx_col_cases_status ON col_cases(root_key, status, case_id);
CREATE INDEX IF NOT EXISTS idx_col_cases_open_order ON col_cases(root_key, created, case_id) WHERE status='open';
CREATE TABLE IF NOT EXISTS col_case_tick_checks (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    next_due REAL,
    urgent_min INTEGER NOT NULL,
    normal_min INTEGER NOT NULL,
    PRIMARY KEY(root_key, case_id)
);
CREATE TABLE IF NOT EXISTS col_requests (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    eligible INTEGER NOT NULL,
    priority TEXT NOT NULL,
    created REAL NOT NULL,
    UNIQUE(root_key, case_id, request_id)
);
CREATE TABLE IF NOT EXISTS col_targets (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    PRIMARY KEY(root_key, case_id, request_id, identity)
);
CREATE TABLE IF NOT EXISTS col_responses (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    PRIMARY KEY(root_key, case_id, request_id, identity)
);
CREATE TABLE IF NOT EXISTS col_pending (
    root_key TEXT NOT NULL,
    identity TEXT NOT NULL,
    case_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    priority TEXT NOT NULL,
    created REAL NOT NULL,
    case_created REAL NOT NULL,
    request_seq INTEGER NOT NULL,
    PRIMARY KEY(root_key, identity, case_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_col_pending_order ON col_pending(root_key, identity, priority, created, case_created, case_id, request_seq);
CREATE INDEX IF NOT EXISTS idx_col_pending_case ON col_pending(root_key, case_id, request_id);
CREATE TABLE IF NOT EXISTS col_dirty (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    published INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(root_key, case_id)
);
CREATE TABLE IF NOT EXISTS col_case_files (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    PRIMARY KEY(root_key, case_id)
);
CREATE TABLE IF NOT EXISTS col_case_errors (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(root_key, case_id)
);
CREATE TABLE IF NOT EXISTS col_inventory (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    UNIQUE(root_key, case_id)
);
CREATE INDEX IF NOT EXISTS idx_col_inventory_open ON col_inventory(root_key, done, seq);
CREATE TABLE IF NOT EXISTS col_meta (
    root_key TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY(root_key, key)
);
CREATE TABLE IF NOT EXISTS col_roster_seen (
    root_key TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    PRIMARY KEY(root_key, agent_id)
);
CREATE TABLE IF NOT EXISTS col_handoff_rows (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    state TEXT NOT NULL,
    actor TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE(root_key, case_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_col_handoff_rows_case ON col_handoff_rows(root_key, case_id, seq);
CREATE TABLE IF NOT EXISTS col_handoff_routes (
    root_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    case_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(root_key, scope, case_id, seq)
);
CREATE TABLE IF NOT EXISTS col_handoff_counts (
    root_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    n INTEGER NOT NULL,
    PRIMARY KEY(root_key, scope)
);
CREATE TABLE IF NOT EXISTS col_handoff_sources (
    root_key TEXT NOT NULL,
    case_id TEXT NOT NULL,
    signature TEXT,
    PRIMARY KEY(root_key, case_id)
);
CREATE INDEX IF NOT EXISTS idx_col_handoff_sources_pending ON col_handoff_sources(root_key, case_id) WHERE signature IS NULL;
"""


def install_legacy_history_schema(db: sqlite3.Connection) -> None:
    """仅供 1208 回退导出创建旧版未加前缀的 .history-index.sqlite3 表结构。"""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            agent_id TEXT PRIMARY KEY, payload TEXT NOT NULL, source TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS active_agents (
            agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
            load REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS active_agent_order ON active_agents(load,agent_id);
        CREATE TABLE IF NOT EXISTS agent_features (
            agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
            feature TEXT NOT NULL, PRIMARY KEY(agent_id,feature)
        );
        CREATE INDEX IF NOT EXISTS agent_feature_lookup ON agent_features(feature,agent_id);
        CREATE TABLE IF NOT EXISTS cases (
            case_id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS cases_status ON cases(status,case_id);
        CREATE INDEX IF NOT EXISTS cases_tick_order ON cases(created,case_id) WHERE status='open';
        CREATE TABLE IF NOT EXISTS case_tick_checks (
            case_id TEXT PRIMARY KEY, next_due REAL,
            urgent_min INTEGER NOT NULL, normal_min INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, request_id TEXT NOT NULL,
            payload TEXT NOT NULL, eligible INTEGER NOT NULL, priority TEXT NOT NULL, created REAL NOT NULL,
            UNIQUE(case_id,request_id)
        );
        CREATE TABLE IF NOT EXISTS targets (
            case_id TEXT NOT NULL, request_id TEXT NOT NULL, identity TEXT NOT NULL,
            PRIMARY KEY(case_id,request_id,identity)
        );
        CREATE TABLE IF NOT EXISTS responses (
            case_id TEXT NOT NULL, request_id TEXT NOT NULL, identity TEXT NOT NULL,
            PRIMARY KEY(case_id,request_id,identity)
        );
        CREATE TABLE IF NOT EXISTS pending (
            identity TEXT NOT NULL, case_id TEXT NOT NULL, request_id TEXT NOT NULL,
            priority TEXT NOT NULL, created REAL NOT NULL, case_created REAL NOT NULL,
            request_seq INTEGER NOT NULL, PRIMARY KEY(identity,case_id,request_id)
        );
        CREATE INDEX IF NOT EXISTS pending_target_order
            ON pending(identity,priority,created,case_created,case_id,request_seq);
        CREATE INDEX IF NOT EXISTS pending_case_request ON pending(case_id,request_id);
        CREATE TABLE IF NOT EXISTS dirty (case_id TEXT PRIMARY KEY, published INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS case_files (case_id TEXT PRIMARY KEY, signature TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS case_errors (case_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS inventory (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT UNIQUE NOT NULL, done INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS inventory_pending ON inventory(done,seq);
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS roster_seen (agent_id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS handoff_rows (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, item_id TEXT NOT NULL,
            state TEXT NOT NULL, actor TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(case_id,item_id)
        );
        CREATE INDEX IF NOT EXISTS handoff_rows_case ON handoff_rows(case_id,seq);
        CREATE TABLE IF NOT EXISTS handoff_routes (
            scope TEXT NOT NULL, case_id TEXT NOT NULL, seq INTEGER NOT NULL,
            PRIMARY KEY(scope,case_id,seq)
        );
        CREATE TABLE IF NOT EXISTS handoff_counts (scope TEXT PRIMARY KEY, n INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS handoff_sources (case_id TEXT PRIMARY KEY, signature TEXT);
        CREATE INDEX IF NOT EXISTS handoff_sources_dirty ON handoff_sources(case_id) WHERE signature IS NULL;
    """)


class _ScopedHistoryConnection:
    """统一封装 runtime.db 与独立投影库的连接，必带 root_key 字段。"""

    __slots__ = ("_conn", "root_key")

    def __init__(self, conn: sqlite3.Connection, root_key: str) -> None:
        self._conn = conn
        self.root_key = root_key

    def execute(self, sql: str, parameters=()):
        return self._conn.execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters):
        return self._conn.executemany(sql, seq_of_parameters)

    def executescript(self, sql_script: str):
        return self._conn.executescript(sql_script)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction


class HandoffCoverageError(RuntimeError):
    def __init__(self, reason):
        super().__init__(f"HANDOFF_COVERAGE_UNAVAILABLE: {reason}。本次未修改账本（not_started）。"
                         "请等待协作维护核验账本并重新提交索引后重试。")


def _file_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:  # absent: 旧库不存在或已被前一次迁移移除。
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _sqlite_family_stat_stamp(db_path: Path) -> tuple[tuple[int, int, int, int, int] | None, ...] | None:
    parent = db_path.parent
    base = db_path.name
    entries: list[tuple[int, int, int, int, int] | None] = []
    for suffix in ("", "-wal", "-journal"):
        target = db_path if not suffix else parent / f"{base}{suffix}"
        try:
            st = target.lstat()
        except FileNotFoundError:  # absent: 侧车尚未建立或已清扫时记空；主库缺失则整组失效。
            if not suffix:
                return None
            entries.append(None)
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        if suffix and st.st_size == 0:
            entries.append(None)
            continue
        entries.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(entries)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:  # absent: 旧锁文件或旧库侧车不存在时无需删除。
        pass


def _cleanup_legacy_history_files(root: Path, legacy_path: Path, expected_identity: tuple[int, int, int, int] | None) -> None:
    if expected_identity is not None and _file_identity(legacy_path) == expected_identity:
        for suffix in ("", "-wal", "-shm", "-journal"):
            _unlink_quiet(Path(f"{legacy_path}{suffix}") if suffix else legacy_path)
    for name in _LEGACY_LOCK_FILES:
        _unlink_quiet(root / name)


def _legacy_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,),
    ).fetchone() is not None


def _read_legacy_history_snapshot(legacy_path: Path) -> dict[str, list[tuple]]:
    """在写事务外用单一只读快照读出旧 .history-index.sqlite3 全部表行。"""
    snapshot: dict[str, list[tuple]] = {}
    with closing(sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True)) as src:
        src.execute("BEGIN")
        specs = (
            ("agents", "SELECT agent_id, payload, source FROM agents ORDER BY rowid"),
            ("active_agents", "SELECT agent_id, load FROM active_agents"),
            ("agent_features", "SELECT agent_id, feature FROM agent_features"),
            ("cases", "SELECT case_id, payload, status, created FROM cases"),
            ("case_tick_checks", "SELECT case_id, next_due, urgent_min, normal_min FROM case_tick_checks"),
            ("requests", "SELECT seq, case_id, request_id, payload, eligible, priority, created FROM requests ORDER BY seq"),
            ("targets", "SELECT case_id, request_id, identity FROM targets"),
            ("responses", "SELECT case_id, request_id, identity FROM responses"),
            ("pending", "SELECT identity, case_id, request_id, priority, created, case_created, request_seq FROM pending"),
            ("dirty", "SELECT case_id, published FROM dirty"),
            ("case_files", "SELECT case_id, signature FROM case_files"),
            ("case_errors", "SELECT case_id, payload FROM case_errors"),
            ("inventory", "SELECT case_id, done FROM inventory ORDER BY seq"),
            ("meta", "SELECT key, value FROM meta"),
            ("roster_seen", "SELECT agent_id FROM roster_seen"),
            ("handoff_rows", "SELECT seq, case_id, item_id, state, actor, payload FROM handoff_rows ORDER BY seq"),
            ("handoff_routes", "SELECT scope, case_id, seq FROM handoff_routes"),
            ("handoff_counts", "SELECT scope, n FROM handoff_counts"),
            ("handoff_sources", "SELECT case_id, signature FROM handoff_sources"),
        )
        for table, sql in specs:
            if _legacy_table_exists(src, table):
                snapshot[table] = [tuple(r) for r in src.execute(sql).fetchall()]
    return snapshot


def _write_legacy_snapshot_to_col_tables(
    rt_db: sqlite3.Connection,
    root_key: str,
    snapshot: dict[str, list[tuple]],
    *,
    req_seq_map: dict[int, int] | None = None,
    handoff_seq_map: dict[int, int] | None = None,
    tables: tuple[str, ...] | None = None,
) -> tuple[dict[int, int], dict[int, int]]:
    """将已读取的旧库快照写入统一 col_* 表（可按表或分批调用）。"""
    req_map = req_seq_map if req_seq_map is not None else {}
    hof_map = handoff_seq_map if handoff_seq_map is not None else {}
    selected = set(tables) if tables is not None else set(snapshot.keys())

    if "agents" in selected and "agents" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_agents(root_key, agent_id, payload, source) VALUES (?,?,?,?)",
            [(root_key, r[0], r[1], r[2]) for r in snapshot["agents"]],
        )
    if "active_agents" in selected and "active_agents" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_active_agents(root_key, agent_id, load) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["active_agents"]],
        )
    if "agent_features" in selected and "agent_features" in snapshot:
        rt_db.executemany(
            "INSERT OR IGNORE INTO col_agent_features(root_key, agent_id, feature) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["agent_features"]],
        )
    if "cases" in selected and "cases" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_cases(root_key, case_id, payload, status, created) VALUES (?,?,?,?,?)",
            [(root_key, r[0], r[1], r[2], r[3]) for r in snapshot["cases"]],
        )
    if "case_tick_checks" in selected and "case_tick_checks" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_case_tick_checks(root_key, case_id, next_due, urgent_min, normal_min) "
            "VALUES (?,?,?,?,?)",
            [(root_key, r[0], r[1], r[2], r[3]) for r in snapshot["case_tick_checks"]],
        )
    if "requests" in selected and "requests" in snapshot:
        for old_seq, case_id, request_id, payload, eligible, priority, created in snapshot["requests"]:
            new_seq = rt_db.execute(
                "INSERT INTO col_requests(root_key, case_id, request_id, payload, eligible, priority, created) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(root_key, case_id, request_id) DO UPDATE SET "
                "payload=excluded.payload, eligible=excluded.eligible, priority=excluded.priority, created=excluded.created "
                "RETURNING seq",
                (root_key, case_id, request_id, payload, eligible, priority, created),
            ).fetchone()[0]
            req_map[int(old_seq)] = int(new_seq)
    if "targets" in selected and "targets" in snapshot:
        rt_db.executemany(
            "INSERT OR IGNORE INTO col_targets(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
            [(root_key, r[0], r[1], r[2]) for r in snapshot["targets"]],
        )
    if "responses" in selected and "responses" in snapshot:
        rt_db.executemany(
            "INSERT OR IGNORE INTO col_responses(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
            [(root_key, r[0], r[1], r[2]) for r in snapshot["responses"]],
        )
    if "pending" in selected and "pending" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_pending(root_key, identity, case_id, request_id, priority, created, case_created, request_seq) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(root_key, r[0], r[1], r[2], r[3], r[4], r[5], req_map.get(int(r[6]), int(r[6]))) for r in snapshot["pending"]],
        )
    if "dirty" in selected and "dirty" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_dirty(root_key, case_id, published) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["dirty"]],
        )
    if "case_files" in selected and "case_files" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_case_files(root_key, case_id, signature) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["case_files"]],
        )
    if "case_errors" in selected and "case_errors" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_case_errors(root_key, case_id, payload) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["case_errors"]],
        )
    if "inventory" in selected and "inventory" in snapshot:
        rt_db.executemany(
            "INSERT OR IGNORE INTO col_inventory(root_key, case_id, done) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["inventory"]],
        )
    if "meta" in selected and "meta" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_meta(root_key, key, value) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["meta"]],
        )
    if "roster_seen" in selected and "roster_seen" in snapshot:
        rt_db.executemany(
            "INSERT OR IGNORE INTO col_roster_seen(root_key, agent_id) VALUES (?,?)",
            [(root_key, r[0]) for r in snapshot["roster_seen"]],
        )
    if "handoff_rows" in selected and "handoff_rows" in snapshot:
        for old_seq, case_id, item_id, state, actor, payload in snapshot["handoff_rows"]:
            new_seq = rt_db.execute(
                "INSERT INTO col_handoff_rows(root_key, case_id, item_id, state, actor, payload) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(root_key, case_id, item_id) DO UPDATE SET "
                "state=excluded.state, actor=excluded.actor, payload=excluded.payload RETURNING seq",
                (root_key, case_id, item_id, state, actor, payload),
            ).fetchone()[0]
            hof_map[int(old_seq)] = int(new_seq)
    if "handoff_routes" in selected and "handoff_routes" in snapshot:
        rt_db.executemany(
            "INSERT OR IGNORE INTO col_handoff_routes(root_key, scope, case_id, seq) VALUES (?,?,?,?)",
            [(root_key, r[0], r[1], hof_map[int(r[2])]) for r in snapshot["handoff_routes"] if int(r[2]) in hof_map],
        )
    if "handoff_counts" in selected and "handoff_counts" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_handoff_counts(root_key, scope, n) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["handoff_counts"]],
        )
    if "handoff_sources" in selected and "handoff_sources" in snapshot:
        rt_db.executemany(
            "INSERT OR REPLACE INTO col_handoff_sources(root_key, case_id, signature) VALUES (?,?,?)",
            [(root_key, r[0], r[1]) for r in snapshot["handoff_sources"]],
        )
    return req_map, hof_map


def _chunked(rows: list[tuple], size: int):
    for idx in range(0, len(rows), size):
        yield rows[idx : idx + size]


# LLM: 新能力登记只在此按 agent_id 原子 upsert；历史身份永久保留，活跃投影及 pending 路由独立维护。
# 类用途: 提供私有 SQLite 行存储、稳定迁移和单连接按目标分页查询。
class CollaborationHistoryIndex:
    PAGE_SIZE = 64
    MAX_LEGACY_ITEM_CHARS = 1024 * 1024

    # LLM: 构造不读整份旧名册或 case；旧 case 只做常数采样，库存由生产后台接线处理。
    # 函数用途: 建立私有库及显式覆盖元数据，不改变旧账本原件。
    def __init__(self, root):
        self.root = Path(root)
        self._legacy_path = self.root / ".history-index.sqlite3"
        self._write_revision = 0
        self._coordinator_idle_state: tuple | None = None
        self._last_tick_min_due: float | None = None
        self._lazy_empty_stamp: tuple | None = None
        self._cold_legacy_readonly: bool = False
        extracted = kept_file_families.extract_user_owner_root(Path(os.path.abspath(self.root)).parts)
        if extracted is not None:
            owner_root, remainder = extracted
            self._owner_root: Path | None = owner_root
            self._root_key: str = "/".join(remainder)
            self._family_name: str = f"col_history_index:{self._root_key}"
            self.path = kept_files.db_path_for_root(owner_root, "user")
            self._materialized: bool = False
            if self._legacy_path.exists() or self._has_legacy_sources():
                if kept_files.is_writable_process():
                    self._ensure_materialized()
                elif self._family_enabled_in_runtime_db():
                    self._materialized = True
                elif self._legacy_path.exists():
                    self._cold_legacy_readonly = True
                    self.path = self._legacy_path
                    self._materialized = True
            elif self._family_enabled_in_runtime_db():
                self._materialized = True
            if not self._materialized:
                self._lazy_empty_stamp = _sqlite_family_stat_stamp(self.path)
            return

        self._owner_root = None
        self._root_key = ""
        self._family_name = ""
        self._materialized = True
        ensure_private_dir(self.root)
        self.path = self.root / ".history-index.v2.sqlite3"
        with locked_json_path(self.root / ".history-init"):
            try:
                self._open()
            except sqlite3.DatabaseError as error:
                if sqlite_error_details(error).get("category") != "structural":
                    raise
                # 主身份的 Agent 构造时就打开本索引，它写坏了不能让整个网关起不来；case、请求、证据和交接账本都是原件，由后台回填。
                rebuild_damaged_projection(self.path, error, lambda: {"source": "collaboration_ledgers"})
                logger.warning("COLLABORATION_INDEX_REBUILT path=%s reason=%s", self.path, error)
                self._open()
        if self._legacy_path.exists():
            legacy_id = _file_identity(self._legacy_path)
            snapshot = _read_legacy_history_snapshot(self._legacy_path)
            with self.connect() as db:
                _write_legacy_snapshot_to_col_tables(db._conn, db.root_key, snapshot)
            _cleanup_legacy_history_files(self.root, self._legacy_path, legacy_id)

    def is_lazy_empty(self) -> bool:
        """空视图绑定 runtime.db 版本：另一进程写入后下次读即失效。"""
        if self._owner_root is None or self._materialized:
            return False
        current_stamp = _sqlite_family_stat_stamp(self.path)
        if current_stamp is None:
            self._lazy_empty_stamp = None
            return True
        if current_stamp != self._lazy_empty_stamp:
            self._lazy_empty_stamp = current_stamp
            if self._family_enabled_in_runtime_db():
                self._materialized = True
                return False
        return True

    def _has_legacy_sources(self) -> bool:
        if (self.root / "agent_capabilities.json").exists():
            return True
        if (self.root / "handoff_items").exists():
            return True
        try:
            with os.scandir(self.root / "cases") as entries:
                if next(entries, None) is not None:
                    return True
        except FileNotFoundError:  # absent: 新项目尚无 cases 目录，表示没有旧 case 来源。
            pass
        return False

    def _family_enabled_in_runtime_db(self) -> bool:
        if self._owner_root is None:
            return False
        if not self.path.exists():
            return False
        with kept_files._borrow_read_connection(self._owner_root, "user", writable_hint=False) as conn:
            if conn is None:
                return False
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1",
            ).fetchone() is None:
                return False
            row = conn.execute(
                "SELECT enabled FROM kept_families WHERE family=?", (self._family_name,),
            ).fetchone()
            return row is not None and int(row[0]) == 1

    def _seed_meta(self, db: _ScopedHistoryConnection) -> None:
        rk = db.root_key
        if not db.execute("SELECT 1 FROM col_meta WHERE root_key=? AND key='handoffs_complete'", (rk,)).fetchone():
            complete = "0" if (self.root / "handoff_items").exists() else "1"
            db.execute("INSERT INTO col_meta(root_key, key, value) VALUES (?, 'handoffs_complete', ?)", (rk, complete))
        if not db.execute("SELECT 1 FROM col_meta WHERE root_key=? AND key='cases_complete'", (rk,)).fetchone():
            try:
                with os.scandir(self.root / "cases") as entries:
                    legacy = next(entries, None) is not None
            except FileNotFoundError:  # absent: 新项目尚无 cases 目录，按空目录初始化完成标记。
                legacy = False
            db.executemany(
                "INSERT OR IGNORE INTO col_meta(root_key, key, value) VALUES (?, ?, ?)",
                [
                    (rk, "cases_complete", str(int(not legacy))),
                    (rk, "inventory_ready", str(int(not legacy))),
                ],
            )

    def _finalize_legacy_history_migration(
        self,
        *,
        imported_legacy_identity: tuple[int, int, int, int] | None,
    ) -> None:
        """最外层事务提交后才发布已启用并清理本次确实导入且身份核对一致的旧库。"""
        if imported_legacy_identity is not None:
            _cleanup_legacy_history_files(self.root, self._legacy_path, imported_legacy_identity)
        self._materialized = True

    def _ensure_materialized(self) -> None:
        if self._owner_root is None or self._materialized:
            return
        db_key = str(self.path)
        nested_in_outer_tx = kept_files._LOCAL.txn_depth.get(db_key, 0) > 0
        legacy_identity = _file_identity(self._legacy_path)
        snapshot: dict[str, list[tuple]] | None = None
        if legacy_identity is not None and not self._family_enabled_in_runtime_db():
            # 在写事务外读取旧库的一致快照，避免持整库写锁读旧库。
            snapshot = _read_legacy_history_snapshot(self._legacy_path)

        imported_identity: tuple[int, int, int, int] | None = None
        if snapshot is not None and not nested_in_outer_tx:
            req_map: dict[int, int] = {}
            hof_map: dict[int, int] = {}
            ordered_tables = (
                "agents", "active_agents", "agent_features", "cases", "case_tick_checks",
                "requests", "targets", "responses", "pending", "dirty", "case_files",
                "case_errors", "inventory", "meta", "roster_seen",
                "handoff_rows", "handoff_routes", "handoff_counts", "handoff_sources",
            )
            for table in ordered_tables:
                rows = snapshot.get(table)
                if not rows:
                    continue
                for batch in _chunked(rows, 500):
                    with kept_files.transaction(self._owner_root, scope="user", durable=False) as db:
                        row = db.execute(
                            "SELECT enabled FROM kept_families WHERE family=?", (self._family_name,),
                        ).fetchone()
                        if row is not None and int(row[0]) == 1:
                            snapshot = None
                            break
                        req_map, hof_map = _write_legacy_snapshot_to_col_tables(
                            db, self._root_key, {table: batch},
                            req_seq_map=req_map, handoff_seq_map=hof_map, tables=(table,),
                        )
                if snapshot is None:
                    break

        with kept_files.transaction(self._owner_root, scope="user", durable=True) as db:
            row = db.execute(
                "SELECT enabled FROM kept_families WHERE family=?", (self._family_name,),
            ).fetchone()
            already = row is not None and int(row[0]) == 1
            if not already:
                if snapshot is not None and nested_in_outer_tx:
                    _write_legacy_snapshot_to_col_tables(db, self._root_key, snapshot)
                if legacy_identity is not None and snapshot is not None:
                    imported_identity = legacy_identity
                self._seed_meta(_ScopedHistoryConnection(db, self._root_key))
                db.execute(
                    "INSERT INTO kept_families(family, enabled, changes) VALUES (?, 1, 0) "
                    "ON CONFLICT(family) DO UPDATE SET enabled=1",
                    (self._family_name,),
                )
            elif legacy_identity is not None:
                logger.warning(
                    "COLLABORATION_LEGACY_DB_REAPPEARED path=%s preserved=1 reason=already_migrated",
                    self._legacy_path,
                )
        # HOOK: kept_files.after_commits 合入主线后，在 nested_in_outer_tx 为真时把
        # self._finalize_legacy_history_migration 注册到外层事务的 after_commits 回调。
        if not nested_in_outer_tx:
            self._finalize_legacy_history_migration(imported_legacy_identity=imported_identity)

    @contextmanager
    def _read_connection(self, *, blocking=True, deadline=None):
        if self._cold_legacy_readonly:
            snapshot = _read_legacy_history_snapshot(self._legacy_path)
            mem = sqlite3.connect(":memory:")
            try:
                mem.executescript(_COL_SCHEMA_SQL)
                _write_legacy_snapshot_to_col_tables(mem, "", snapshot)
                yield _ScopedHistoryConnection(mem, "")
            finally:
                mem.close()
            return
        if self._owner_root is not None:
            with kept_files._borrow_read_connection(self._owner_root, "user", writable_hint=False) as conn:
                if conn is None:
                    raise FileNotFoundError(self.path)
                yield _ScopedHistoryConnection(conn, self._root_key)
            return
        self._sqlite_files()
        # 预算限制等待；本页 SQL 已完成时仍核验快照，调用方按同一截止决定是否处理该页。
        timeout = 5 if deadline is None else max(0, deadline - time.monotonic())
        with readonly_sqlite_connection(self.path, blocking=blocking, timeout=timeout) as db:
            db.execute("BEGIN")
            yield _ScopedHistoryConnection(db, self._root_key)
            self._sqlite_files()

    def _note_case_write(self) -> None:
        self.__dict__["_write_revision"] = self.__dict__.get("_write_revision", 0) + 1
        self._coordinator_idle_state = None
        self._last_tick_min_due = None

    def coordinator_can_skip_tick(self, *, now: float, limits: tuple[int, int]) -> bool:
        if self.is_lazy_empty():
            return True
        state = self.__dict__.get("_coordinator_idle_state")
        if state is None:
            return False
        revision, saved_limits, next_due_at, saved_stamp = state
        if (revision != self.__dict__.get("_write_revision", 0)
                or saved_limits != limits
                or now >= next_due_at):
            self._coordinator_idle_state = None
            return False
        if _sqlite_family_stat_stamp(self.path) != saved_stamp:
            self._coordinator_idle_state = None
            return False
        return True

    def record_coordinator_idle_state(
        self, write_revision: int, limits: tuple[int, int], next_due_at: float,
    ) -> None:
        if self.is_lazy_empty():
            return
        if self.__dict__.get("_write_revision", 0) != write_revision:
            return
        stamp = _sqlite_family_stat_stamp(self.path)
        if stamp is None or not all(
            entry is None or cache_freshness.cache_entry_trustworthy(entry[3]) for entry in stamp
        ):
            self._coordinator_idle_state = None
            return
        self._coordinator_idle_state = (write_revision, limits, next_due_at, stamp)

    def _open(self):
        with self.connect() as db:
            self._install(db)

    # LLM: 原case和名册不动，缺cases目录视为无旧case；尚有来源时保持partial并沿原后台回填。
    # 函数用途: 在当前连接安装统一 col_* 投影表和覆盖标记。
    def _install(self, db: _ScopedHistoryConnection):
        self._note_case_write()
        db.executescript("BEGIN;\n" + _COL_SCHEMA_SQL)
        self._seed_meta(db)

    # LLM: 每连接只点查覆盖header；缺表或种子未完成时重用原安装器，其他SQLite错误原样拒绝。
    # 函数用途: 修复未初始化的schema，供调用者复核身份并在交给业务前提交。
    def _ensure_schema(self, db: _ScopedHistoryConnection):
        try:
            if db.execute(
                "SELECT 1 FROM col_meta WHERE root_key=? AND key='cases_complete'", (db.root_key,),
            ).fetchone():
                return False
        except OperationalError as exc:
            if str(exc) != "no such table: col_meta":
                raise
        self._install(db)
        return True

    @contextmanager
    def _read_handoffs(self):
        try:
            with self._read_connection(blocking=False) as db:
                yield db
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HandoffCoverageError(f"索引读取失败（{type(exc).__name__}）") from exc

    def mark_handoff_dirty(self, case_id):
        with self.connect() as db:
            rk = db.root_key
            previous = db.execute(
                "SELECT signature FROM col_handoff_sources WHERE root_key=? AND case_id=?",
                (rk, case_id),
            ).fetchone()
            db.execute(
                "INSERT INTO col_handoff_sources(root_key, case_id, signature) VALUES (?,?,NULL) "
                "ON CONFLICT(root_key, case_id) DO UPDATE SET signature=NULL",
                (rk, case_id),
            )
            return previous[0] if previous else None

    @staticmethod
    def _handoff_scopes(case_id, state, actor):
        return [_encode([c, s, a]) for c in (None, case_id)
                for s in (None, state) for a in (None, actor)]

    def publish_handoffs(self, case_id, signature, items, *, replace_case):
        with self.connect() as db:
            rk = db.root_key
            if replace_case:
                previous = db.execute(
                    "SELECT seq,state,actor FROM col_handoff_rows WHERE root_key=? AND case_id=?",
                    (rk, case_id),
                )
                for seq, state, actor in previous.fetchall():
                    self._remove_handoff_routes(db, case_id, seq, state, actor)
                db.execute("DELETE FROM col_handoff_rows WHERE root_key=? AND case_id=?", (rk, case_id))
            for item in items:
                old = db.execute(
                    "SELECT seq,state,actor FROM col_handoff_rows WHERE root_key=? AND case_id=? AND item_id=?",
                    (rk, case_id, item.item_id),
                ).fetchone()
                if old is not None:
                    self._remove_handoff_routes(db, case_id, old[0], old[1], old[2])
                seq = db.execute(
                    "INSERT INTO col_handoff_rows(root_key,case_id,item_id,state,actor,payload) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(root_key,case_id,item_id) DO UPDATE SET "
                    "state=excluded.state,actor=excluded.actor,payload=excluded.payload RETURNING seq",
                    (rk, case_id, item.item_id, item.state, item.responsible_actor, _encode(item.to_dict())),
                ).fetchone()[0]
                scopes = self._handoff_scopes(case_id, item.state, item.responsible_actor)
                db.executemany(
                    "INSERT INTO col_handoff_routes(root_key,scope,case_id,seq) VALUES (?,?,?,?)",
                    ((rk, scope, case_id, seq) for scope in scopes),
                )
                db.executemany(
                    "INSERT INTO col_handoff_counts(root_key,scope,n) VALUES (?,?,1) "
                    "ON CONFLICT(root_key,scope) DO UPDATE SET n=n+1",
                    ((rk, scope) for scope in scopes),
                )
            db.execute(
                "UPDATE col_handoff_sources SET signature=? WHERE root_key=? AND case_id=?",
                (signature, rk, case_id),
            )

    def _remove_handoff_routes(self, db: _ScopedHistoryConnection, case_id, seq, state, actor):
        rk = db.root_key
        scopes = self._handoff_scopes(case_id, state, actor)
        db.executemany(
            "DELETE FROM col_handoff_routes WHERE root_key=? AND scope=? AND case_id=? AND seq=?",
            ((rk, scope, case_id, seq) for scope in scopes),
        )
        db.executemany(
            "UPDATE col_handoff_counts SET n=n-1 WHERE root_key=? AND scope=?",
            ((rk, scope) for scope in scopes),
        )
        db.executemany(
            "DELETE FROM col_handoff_counts WHERE root_key=? AND scope=? AND n<=0",
            ((rk, scope) for scope in scopes),
        )

    def handoff_coverage(self):
        if self.is_lazy_empty():
            return True, []
        with self._read_connection() as db:
            rk = db.root_key
            complete = db.execute(
                "SELECT value FROM col_meta WHERE root_key=? AND key='handoffs_complete'", (rk,),
            ).fetchone()
            dirty = db.execute(
                "SELECT case_id FROM col_handoff_sources WHERE root_key=? AND signature IS NULL "
                "ORDER BY case_id LIMIT ?",
                (rk, self.PAGE_SIZE),
            ).fetchall()
        return (complete is not None and complete[0] == "1"), [row[0] for row in dirty]

    def complete_handoffs(self):
        with self.connect() as db:
            db.execute(
                "UPDATE col_meta SET value='1' WHERE root_key=? AND key='handoffs_complete'",
                (db.root_key,),
            )

    def handoff_page(self, *, case_id, state, actor, after, limit):
        if self.is_lazy_empty():
            if case_id is not None:
                parts = ("handoff_items", case_id + ".jsonl")
                current = file_signature(self.root.joinpath(*parts))
                if current:
                    raise HandoffCoverageError("该 case 的账本版本尚未提交")
            return [], 0, None
        scope = _encode([case_id, state, actor])
        with self._read_handoffs() as db:
            rk = db.root_key
            if case_id is None:
                complete = db.execute(
                    "SELECT value FROM col_meta WHERE root_key=? AND key='handoffs_complete'", (rk,),
                ).fetchone()
                dirty = db.execute(
                    "SELECT 1 FROM col_handoff_sources WHERE root_key=? AND signature IS NULL LIMIT 1", (rk,),
                ).fetchone()
                if complete is None or complete[0] != "1" or dirty:
                    raise HandoffCoverageError("全局覆盖尚未提交")
            else:
                parts = ("handoff_items", case_id + ".jsonl")
                current = file_signature(self.root.joinpath(*parts))
                indexed = db.execute(
                    "SELECT signature FROM col_handoff_sources WHERE root_key=? AND case_id=?",
                    (rk, case_id),
                ).fetchone()
                if not _persisted_signature_matches(self.root, parts, indexed[0] if indexed else "", current):
                    raise HandoffCoverageError("该 case 的账本版本尚未提交")
            count = db.execute(
                "SELECT n FROM col_handoff_counts WHERE root_key=? AND scope=?", (rk, scope),
            ).fetchone()
            rows = [
                (row[0], row[1], row[2])
                for row in db.execute(
                    "SELECT route.case_id,route.seq,item.payload FROM col_handoff_routes route "
                    "CROSS JOIN col_handoff_rows item ON item.seq=route.seq AND item.root_key=route.root_key "
                    "WHERE route.root_key=? AND route.scope=? AND (route.case_id,route.seq)>(?,?) "
                    "ORDER BY route.case_id,route.seq LIMIT ?",
                    (rk, scope, *after, limit + 1),
                ).fetchall()
            ]
            if case_id is None:
                for candidate in {row[0] for row in rows}:
                    signature = db.execute(
                        "SELECT signature FROM col_handoff_sources WHERE root_key=? AND case_id=?",
                        (rk, candidate),
                    ).fetchone()
                    parts = ("handoff_items", candidate + ".jsonl")
                    current = file_signature(self.root.joinpath(*parts))
                    if signature is None or not _persisted_signature_matches(self.root, parts, signature[0], current):
                        raise HandoffCoverageError("分页中的账本版本尚未提交")
            payloads = [json.loads(row[2]) for row in rows[:limit]]
        next_key = rows[limit - 1][:2] if len(rows) > limit else None
        return payloads, count[0] if count else 0, next_key

    @contextmanager
    def connect(self, *, deadline=None, blocking=True):
        """写者沿原独占门，SQLite 文件只由 SQLite 持有句柄。"""
        if self._owner_root is not None:
            self._ensure_materialized()
            with kept_files.transaction(self._owner_root, scope="user", durable=True) as db:
                yield _ScopedHistoryConnection(db, self._root_key)
            return

        from ..io.sqlite_pool import open_budgeted_sqlite
        with locked_json_path(self.root / ".history-access", blocking=blocking, deadline_s=deadline), ExitStack() as resources:
            root_fd = None
            if nofollow_fs._supports_dir_fd():
                root_fd = open_directory_beneath(self.root, (), require_dir_fd=True)
                resources.callback(os.close, root_fd)
                root_info = os.fstat(root_fd)
            else:
                root_info = nofollow_fs._portable_directory(self.root, (), create=False).lstat()
            if os.name != "nt":
                if root_info.st_uid != os.geteuid():
                    raise PermissionError("collaboration projection directory belongs to another identity")
                if root_info.st_mode & 0o077:
                    if root_fd is not None:
                        os.fchmod(root_fd, stat.S_IMODE(root_info.st_mode) & ~0o077)
                    else:
                        tighten_private_dir(self.root, canonical_root=self.root)
            ensure_private_sqlite_birth(self.path, parent_fd=root_fd)
            pinned = self._sqlite_files(root_fd=root_fd, tighten=True)

            def verify():
                current_root = (self.root.lstat() if root_fd is not None else
                                nofollow_fs._portable_directory(self.root, (), create=False).lstat())
                if not stat.S_ISDIR(current_root.st_mode) or not os.path.samestat(root_info, current_root):
                    raise OSError("collaboration SQLite directory identity changed")
                current = self._sqlite_files()
                if any(not os.path.samestat(info, current[name]) for name, info in pinned.items() if name in current):
                    raise OSError("collaboration SQLite file identity changed")

            verify()
            check_io_deadline(deadline)
            timeout = 5 if blocking else 0
            if deadline is not None:
                timeout = min(timeout, max(0, deadline - time.monotonic()))
            db = open_budgeted_sqlite(self.path, self.path.absolute().as_uri() + "?mode=rw", uri=True, timeout=timeout)
            resources.callback(db.close)
            db.execute("PRAGMA foreign_keys=ON")
            verify()
            scoped = _ScopedHistoryConnection(db, self._root_key)
            with db:
                if self._ensure_schema(scoped):
                    verify()
                    db.commit()
                    logger.warning("SQLITE_SCHEMA_REINSTALLED store=collaboration_history path=%s", self.path)
                yield scoped
                verify()

    # LLM: 主库及 WAL/SHM/journal 逐个经父目录校验，避免 SQLite 之外额外打开数据库文件触发 POSIX 锁释放。
    # 函数用途: 确认协作 SQLite 文件群未替换为符号链接或硬链接，并仅在显式写门下收紧权限。
    def _sqlite_files(self, *, root_fd=None, tighten=False):
        # POSIX 上另开再关闭主库或侧车可能释放进程内 SQLite 记录锁，权限修复也只走元数据。
        files = {}
        for suffix in ("", "-journal", "-wal", "-shm"):
            leaf = self.path.name + suffix
            path = self.root / leaf if root_fd is None else leaf
            options = {} if root_fd is None else {"dir_fd": root_fd}
            try:
                info = os.stat(path, follow_symlinks=False, **options)
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            if suffix == "-journal" and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise OSError("collaboration SQLite must be a regular single-link file")
            if os.name != "nt":
                if info.st_uid != os.geteuid():
                    raise PermissionError("collaboration SQLite file belongs to another identity")
                if info.st_mode & 0o077:
                    if not tighten:
                        raise ProjectionPermissionRepairRequired("collaboration SQLite file requires mode 0600")
                    os.chmod(path, stat.S_IMODE(info.st_mode) & ~0o077, follow_symlinks=False, **options)
                    private = os.stat(path, follow_symlinks=False, **options)
                    if not os.path.samestat(info, private) or private.st_mode & 0o077:
                        raise PermissionError("collaboration SQLite file changed during permission repair")
            files[leaf] = info
        return files

    # LLM: native 永远高于 legacy；status!=available 时只清活跃投影，不删历史身份行。
    # 函数用途: 原子写入一条能力登记及其活跃/技能路由。
    def upsert_agent(self, capability, *, source="native", connection=None):
        if connection is None:
            with self.connect() as db:
                self.upsert_agent(capability, source=source, connection=db)
            return
        db = connection
        rk = db.root_key
        if source == "legacy":
            existing = db.execute(
                "SELECT source FROM col_agents WHERE root_key=? AND agent_id=?",
                (rk, capability.agent_id),
            ).fetchone()
            if existing and existing[0] not in {"legacy", "retired"}:
                return
        db.execute(
            "INSERT INTO col_agents(root_key, agent_id, payload, source) VALUES (?,?,?,?) "
            "ON CONFLICT(root_key, agent_id) DO UPDATE SET payload=excluded.payload,source=excluded.source",
            (rk, capability.agent_id, _encode(capability.to_dict()), source),
        )
        db.execute("DELETE FROM col_active_agents WHERE root_key=? AND agent_id=?", (rk, capability.agent_id))
        db.execute("DELETE FROM col_agent_features WHERE root_key=? AND agent_id=?", (rk, capability.agent_id))
        if capability.status == AGENT_CAPABILITY_STATUS_AVAILABLE:
            db.execute(
                "INSERT INTO col_active_agents(root_key, agent_id, load) VALUES (?,?,?)",
                (rk, capability.agent_id, capability.load),
            )
            db.executemany(
                "INSERT OR IGNORE INTO col_agent_features(root_key, agent_id, feature) VALUES (?,?,?)",
                [(rk, capability.agent_id, item) for item in capability.capabilities],
            )

    # LLM: 固定页迁移旧来源；已知来源整文件消失也完成一次 retire，空签名作耐久完成标记，保留身份和 open 责任。
    # 函数用途: 可重启迁移任意大小旧名册，原件不改，重复身份遵守最后旧行及 native 优先规则。
    def migrate_roster(self):
        parts = ("agent_capabilities.json",)
        path = self.root.joinpath(*parts)
        signature = file_signature(path)
        if self.is_lazy_empty() and not signature:
            return
        with ExitStack() as stack:
            if self._owner_root is None:
                stack.enter_context(locked_json_path(self.root / ".history-roster-migration"))
                signature = file_signature(path)
            with self.connect() as db:
                rk = db.root_key
                meta = dict(db.execute(
                    "SELECT key,value FROM col_meta WHERE root_key=? AND key LIKE 'roster_%'", (rk,),
                ))
                if _persisted_signature_matches(self.root, parts, meta.get("roster_complete"), signature):
                    if meta["roster_complete"] != signature:
                        db.execute(
                            "UPDATE col_meta SET value=? WHERE root_key=? AND key='roster_complete'",
                            (signature, rk),
                        )
                    return
                if not signature and "roster_complete" not in meta and not meta.get("roster_work"):
                    return
                same_work = _persisted_signature_matches(self.root, parts, meta.get("roster_work"), signature)
                offset = int(meta.get("roster_offset", "0")) if same_work else 0
                if not same_work:
                    db.execute("DELETE FROM col_roster_seen WHERE root_key=?", (rk,))
                    db.executemany(
                        "INSERT OR REPLACE INTO col_meta(root_key, key, value) VALUES (?,?,?)",
                        [(rk, "roster_work", signature), (rk, "roster_offset", "0")],
                    )
                elif meta["roster_work"] != signature:
                    db.execute(
                        "UPDATE col_meta SET value=? WHERE root_key=? AND key='roster_work'",
                        (signature, rk),
                    )
            if signature:
                descriptor = open_readonly_file_beneath(self.root, (path.name,))
                page, count = [], 0
                with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                    for count, item in enumerate(_legacy_values(stream, self.MAX_LEGACY_ITEM_CHARS), 1):
                        if count <= offset:
                            continue
                        page.append(item)
                        if len(page) == self.PAGE_SIZE:
                            self._roster_page(page, count)
                            page.clear()
                    if page:
                        self._roster_page(page, count)
            if file_signature(path) != signature:
                raise ValueError("legacy capability roster changed during migration")
            with self.connect() as db:
                rk = db.root_key
                retired = (
                    "SELECT agent_id FROM col_agents WHERE root_key=? AND source='legacy' "
                    "AND agent_id NOT IN (SELECT agent_id FROM col_roster_seen WHERE root_key=?)"
                )
                db.execute(f"DELETE FROM col_active_agents WHERE root_key=? AND agent_id IN ({retired})", (rk, rk, rk))
                db.execute(f"DELETE FROM col_agent_features WHERE root_key=? AND agent_id IN ({retired})", (rk, rk, rk))
                db.execute(
                    "UPDATE col_agents SET source='retired' WHERE root_key=? AND source='legacy' "
                    "AND agent_id NOT IN (SELECT agent_id FROM col_roster_seen WHERE root_key=?)",
                    (rk, rk),
                )
                db.execute(
                    "INSERT OR REPLACE INTO col_meta(root_key, key, value) VALUES (?,'roster_complete',?)",
                    (rk, signature),
                )

    # LLM: checkpoint 与本页能力行在同一事务，失败回滚整页；非对象旧值按原读取语义忽略但仍推进源序号。
    # 函数用途: 提交最多一页旧身份及耐久偏移。
    def _roster_page(self, page, offset):
        with self.connect() as db:
            rk = db.root_key
            for item in page:
                if not isinstance(item, dict):
                    continue
                capability = AgentCapability.from_dict(item)
                self.upsert_agent(capability, source="legacy", connection=db)
                db.execute(
                    "INSERT OR IGNORE INTO col_roster_seen(root_key, agent_id) VALUES (?,?)",
                    (rk, capability.agent_id),
                )
            db.execute(
                "INSERT OR REPLACE INTO col_meta(root_key, key, value) VALUES (?,'roster_offset',?)",
                (rk, str(offset)),
            )

    # LLM: 全集读取保留公开报告语义，不能让历史身份丢失。
    # 函数用途: 返回所有已登记身份的独立能力模型。
    def agents(self):
        if self.is_lazy_empty():
            return []
        if not self._cold_legacy_readonly:
            self.migrate_roster()
        with self._read_connection() as db:
            return [
                AgentCapability.from_dict(json.loads(row[0]))
                for row in db.execute(
                    "SELECT payload FROM col_agents WHERE root_key=? ORDER BY rowid",
                    (db.root_key,),
                )
            ]

    # LLM: 精确指纹读不遍历历史；写者在原 case 锁内以此核验自己将要改写的规范版本。
    # 函数用途: 读取一个已发表 case 的来源指纹。
    def case_signature(self, case_id):
        if self.is_lazy_empty():
            return None
        with self._read_connection() as db:
            row = db.execute(
                "SELECT signature FROM col_case_files WHERE root_key=? AND case_id=?",
                (db.root_key, case_id),
            ).fetchone()
            return row[0] if row else None

    def tick_page(self, *, now, limits, limit, deadline):
        """在同一 SQLite 只读事务中扫描固定页，未安装索引时保持覆盖未完成。"""
        if self.is_lazy_empty():
            self._last_tick_min_due = math.inf
            return None, [], False, False
        if self._owner_root is not None:
            try:
                return self._read_tick_page(now=now, limits=limits, limit=limit, deadline=deadline)
            except FileNotFoundError:  # absent: runtime.db 尚未创建时保持覆盖未完成。
                return None, (), True, False
        try:
            try:
                return self._read_tick_page(now=now, limits=limits, limit=limit, deadline=deadline)
            except (ProjectionPermissionRepairRequired, ProjectionReadUnavailableError) as exc:
                if exc.reason != ProjectionPermissionRepairRequired.reason:
                    raise
            # 读门仍是纯只读。仅维护拍通过原有写门收紧自己的投影，然后重新读。
            check_io_deadline(deadline)
            with self.connect(deadline=deadline, blocking=False):
                pass
            return self._read_tick_page(now=now, limits=limits, limit=limit, deadline=deadline)
        except FileNotFoundError:  # absent: 独立投影库尚未创建时保持覆盖未完成。
            return None, (), True, False
        except ProjectionReadUnavailableError as exc:
            if exc.reason == "projection_file_missing":
                return None, (), True, False
            raise

    def _read_tick_page(self, *, now, limits, limit, deadline):
        from ..io.verified_read_cache import read_verified_projection_keys

        cache_key = ("tick_page_raw", int(limit))

        def _load_raw(_key):
            with self._read_connection(deadline=deadline) as db:
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='col_meta'").fetchone():
                    return (False, None, (), True, False)
                return (True, *self._tick_page_raw_from_snapshot(db, limit=limit))

        has_meta, cursor, raw_rows, partial, dirty = read_verified_projection_keys(
            self.path, (cache_key,), _load_raw, scope=str(self.root),
        )[cache_key]
        if not has_meta:
            self._last_tick_min_due = None
            return None, (), True, False
        urgent_min, normal_min = limits
        rows = []
        min_due = math.inf
        all_checked = not partial and not dirty
        for created, case_id, signature, case_dirty, t_missing, t_urgent, t_normal, t_next_due in raw_rows:
            due_flag = int(
                bool(t_missing)
                or t_urgent != urgent_min
                or t_normal != normal_min
                or (t_next_due is not None and t_next_due <= now)
            )
            rows.append((created, case_id, signature, case_dirty, due_flag))
            if case_dirty or due_flag:
                all_checked = False
            elif t_next_due is not None and t_next_due < min_due:
                min_due = float(t_next_due)
        self._last_tick_min_due = min_due if all_checked else None
        return cursor, rows, partial, dirty

    def _tick_page_raw_from_snapshot(self, db: _ScopedHistoryConnection, *, limit):
        rk = db.root_key
        cursor_row = db.execute(
            "SELECT value FROM col_meta WHERE root_key=? AND key='case_tick_cursor'", (rk,),
        ).fetchone()
        cursor = (cursor_row[0],) if cursor_row is not None else None
        after = tuple(json.loads(cursor[0])) if cursor and cursor[0] != "null" else None
        boundary = "AND (c.created,c.case_id)>(?,?)" if after is not None else ""
        raw_rows = tuple(
            tuple(r) for r in db.execute(
                "SELECT c.created,c.case_id,f.signature,d.case_id IS NOT NULL,"
                "t.case_id IS NULL,t.urgent_min,t.normal_min,t.next_due "
                "FROM col_cases c INDEXED BY idx_col_cases_open_order "
                "LEFT JOIN col_case_files f ON f.root_key=c.root_key AND f.case_id=c.case_id "
                "LEFT JOIN col_dirty d ON d.root_key=c.root_key AND d.case_id=c.case_id "
                "LEFT JOIN col_case_tick_checks t ON t.root_key=c.root_key AND t.case_id=c.case_id "
                f"WHERE c.root_key=? AND c.status='open' {boundary} ORDER BY c.created,c.case_id LIMIT ?",
                (rk, *(after or ()), limit),
            ).fetchall()
        )
        comp_row = db.execute(
            "SELECT value FROM col_meta WHERE root_key=? AND key='cases_complete'", (rk,),
        ).fetchone()
        partial = comp_row is None or comp_row[0] != "1"
        dirty = db.execute("SELECT 1 FROM col_dirty WHERE root_key=? LIMIT 1", (rk,)).fetchone() is not None
        return cursor, raw_rows, partial, dirty

    def save_tick_progress(self, *, previous, cursor, checks, limits):
        """仅对未变化的规范版本登记判断结果，游标更新只接受原快照。"""
        self._note_case_write()
        # 到期后仍可无等待地提交已完成页；锁忙时保留旧游标，下一轮重读。
        with self.connect(blocking=False) as db:
            rk = db.root_key
            encoded = json.dumps(cursor)
            db.executemany(
                "INSERT OR REPLACE INTO col_case_tick_checks(root_key, case_id, next_due, urgent_min, normal_min) "
                "SELECT f.root_key,f.case_id,?,?,? FROM col_case_files f "
                "JOIN col_cases c ON c.root_key=f.root_key AND c.case_id=f.case_id "
                "WHERE f.root_key=? AND f.case_id=? AND f.signature=? AND c.status='open' "
                "AND NOT EXISTS(SELECT 1 FROM col_dirty d WHERE d.root_key=f.root_key AND d.case_id=f.case_id)",
                [(next_due, *limits, rk, case_id, signature) for case_id, signature, next_due in checks],
            )
            if previous is None:
                db.execute(
                    "INSERT OR IGNORE INTO col_meta(root_key, key, value) VALUES (?,'case_tick_cursor',?)",
                    (rk, encoded),
                )
            else:
                db.execute(
                    "UPDATE col_meta SET value=? WHERE root_key=? AND key='case_tick_cursor' AND value=?",
                    (encoded, rk, previous[0]),
                )

    # LLM: 索引未结标记先于 canonical 写；旧已发表事实只能增强，首次写失败不可释放已知旧 case。
    # 函数用途: 耐久标记一个 case 的投影正在更新。
    def mark_dirty(self, case_id, *, published):
        self._note_case_write()
        with self.connect() as db:
            rk = db.root_key
            published = published or bool(db.execute(
                "SELECT 1 FROM col_cases WHERE root_key=? AND case_id=?", (rk, case_id),
            ).fetchone())
            db.execute(
                "INSERT INTO col_dirty(root_key, case_id, published) VALUES (?,?,?) "
                "ON CONFLICT(root_key, case_id) DO UPDATE SET published=max(published,excluded.published)",
                (rk, case_id, int(published)),
            )

    # LLM: 物理账本 ID 是 SQL 写入边界，混入其它 case 的模型必须在任何事务修改前拒绝。
    # 函数用途: 防御性核对一个事件或恢复批次的归属。
    @staticmethod
    def _assert_case_rows(case_id, rows):
        for row in rows:
            if row is not None and row.case_id != case_id:
                raise ValueError("collaboration case identity mismatch")

    # LLM: 原 case 锁内写入；先核归属，事件/路由/指纹/清 dirty 在同一事务提交，不接受跨 case 事件。
    # 函数用途: 在原账本成功写入后增量发表对应投影，不重读其它 case 或历史事件。
    def commit_event(self, case_id, signature, *, case=None, request=None, evidence=None):
        self._assert_case_rows(case_id, (case, request, evidence))
        self._note_case_write()
        with self.connect() as db:
            if case is not None:
                self._put_case(db, case)
            if request is not None:
                self._put_request(db, request)
            if evidence is not None:
                self._put_evidence(db, evidence)
            rk = db.root_key
            db.execute("INSERT OR REPLACE INTO col_case_files(root_key, case_id, signature) VALUES (?,?,?)", (rk, case_id, signature))
            db.execute("DELETE FROM col_case_tick_checks WHERE root_key=? AND case_id=?", (rk, case_id))
            db.execute("DELETE FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case_id))

    # LLM: case 原状态仍按字面 open 匹配；关闭时清热路由，重开时按保留的请求/回应恢复，不删除历史身份。
    # 函数用途: 更新一个 case 的规范投影及其路由状态。
    def _put_case(self, db: _ScopedHistoryConnection, case):
        db.execute(
            "INSERT INTO col_cases(root_key, case_id, payload, status, created) VALUES (?,?,?,?,?) "
            "ON CONFLICT(root_key, case_id) DO UPDATE SET "
            "payload=excluded.payload,status=excluded.status,created=excluded.created",
            (db.root_key, case.case_id, _encode(case.to_dict()), case.status, case.created_at),
        )
        self._refresh_routes(db, case.case_id)

    # LLM: completed 没有证据时仍按原 pending 语义等待；只有 declined/blocked 排除，精确目标不扩名/角色。
    # 函数用途: 保存一条请求的最后快照、目标集合和独立热路由。
    def _put_request(self, db: _ScopedHistoryConnection, request):
        eligible = int(not (is_declined_request_status(request.status) or is_blocked_request_status(request.status)))
        rk = db.root_key
        db.execute(
            "INSERT INTO col_requests(root_key,case_id,request_id,payload,eligible,priority,created) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(root_key,case_id,request_id) DO UPDATE SET payload=excluded.payload,"
            "eligible=excluded.eligible,priority=excluded.priority,created=excluded.created",
            (rk, request.case_id, request.request_id, _encode(request.to_dict()), eligible, request.priority, request.created_at),
        )
        db.execute(
            "DELETE FROM col_targets WHERE root_key=? AND case_id=? AND request_id=?",
            (rk, request.case_id, request.request_id),
        )
        db.executemany(
            "INSERT INTO col_targets(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
            [(rk, request.case_id, request.request_id, identity) for identity in agent_identity_keys(request.target_agent_ids)],
        )
        self._refresh_routes(db, request.case_id, request.request_id)

    # LLM: 任意有效回应都停止同一 source 的等待，matched 不改变该合同；回应历史永久保留供改派/重开复核。
    # 函数用途: 登记请求的精确回应身份，移除已回答的热路由。
    def _put_evidence(self, db: _ScopedHistoryConnection, evidence):
        if evidence.request_id and evidence.source_agent_id:
            rk = db.root_key
            db.executemany(
                "INSERT OR IGNORE INTO col_responses(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
                [(rk, evidence.case_id, evidence.request_id, identity) for identity in agent_identity_keys(evidence.source_agent_id)],
            )
            self._refresh_routes(db, evidence.case_id, evidence.request_id)

    # LLM: 所有删除和重建均带 case/request 索引键；热表不包含关闭 case、拒绝/阻塞及已回应的目标。
    # 函数用途: 只重算被修改的 case 或请求的派发候选。
    def _refresh_routes(self, db: _ScopedHistoryConnection, case_id, request_id=None):
        rk = db.root_key
        where, values = "root_key=? AND case_id=?", [rk, case_id]
        selected = "t.root_key=? AND t.case_id=?"
        if request_id is not None:
            where += " AND request_id=?"
            selected += " AND t.request_id=?"
            values.append(request_id)
        db.execute("DELETE FROM col_pending WHERE " + where, values)
        db.execute(
            "INSERT OR IGNORE INTO col_pending"
            "(root_key,identity,case_id,request_id,priority,created,case_created,request_seq) "
            "SELECT t.root_key,t.identity,t.case_id,t.request_id,r.priority,r.created,c.created,r.seq "
            "FROM col_targets t "
            "JOIN col_requests r ON r.root_key=t.root_key AND r.case_id=t.case_id AND r.request_id=t.request_id "
            "JOIN col_cases c ON c.root_key=t.root_key AND c.case_id=t.case_id "
            "WHERE " + selected + " AND c.status='open' AND r.eligible=1 "
            "AND NOT EXISTS(SELECT 1 FROM col_responses e WHERE e.root_key=t.root_key AND e.case_id=t.case_id "
            "AND e.request_id=t.request_id AND e.identity=t.identity)",
            values,
        )

    # LLM: 仅迁移或精确 dirty 恢复走全 case 重建；规范文件错误保留在独立错误表，不冒充空账。
    # 函数用途: 在原 case 锁内原子替换一个 case 的读投影并清理耐久 pending。
    def sync_case(self, case, requests, evidence, errors, signature):
        self._assert_case_rows(case.case_id, requests)
        self._assert_case_rows(case.case_id, evidence)
        self._note_case_write()
        with self.connect() as db:
            rk = db.root_key
            for table in ("col_pending", "col_targets", "col_responses", "col_requests"):
                db.execute(f"DELETE FROM {table} WHERE root_key=? AND case_id=?", (rk, case.case_id))
            self._put_case(db, case)
            for request in requests:
                self._put_request(db, request)
            for item in evidence:
                self._put_evidence(db, item)
            db.execute("DELETE FROM col_case_errors WHERE root_key=? AND case_id=?", (rk, case.case_id))
            if errors:
                db.execute("INSERT INTO col_case_errors(root_key, case_id, payload) VALUES (?,?,?)", (rk, case.case_id, _encode(errors)))
            db.execute("INSERT OR REPLACE INTO col_case_files(root_key, case_id, signature) VALUES (?,?,?)", (rk, case.case_id, signature))
            db.execute("DELETE FROM col_case_tick_checks WHERE root_key=? AND case_id=?", (rk, case.case_id))
            db.execute("DELETE FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case.case_id))

    # LLM: 首写尚未发表需耐久 published=0 且 canonical 缺失共同证明；旧已发表缺失一直保持未知。
    # 函数用途: 精确清除没有产生任何 case 的失败首写占位。
    def discard_unpublished(self, case_id):
        self._note_case_write()
        with self.connect() as db:
            rk = db.root_key
            row = db.execute("SELECT published FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case_id)).fetchone()
            if row is not None and row[0] == 0 and not db.execute("SELECT 1 FROM col_cases WHERE root_key=? AND case_id=?", (rk, case_id)).fetchone():
                db.execute("DELETE FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case_id))
                return True
            return False

    # LLM: 只选固定一页已知 ID；调用方在原 case 锁内重读，不用目录发现恢复 pending。
    # 函数用途: 为生产恢复返回一页未结 case。
    def dirty_cases(self):
        if self.is_lazy_empty():
            return []
        with self._read_connection() as db:
            return [
                row[0] for row in db.execute(
                    "SELECT case_id FROM col_dirty WHERE root_key=? ORDER BY case_id LIMIT ?",
                    (db.root_key, self.PAGE_SIZE),
                )
            ]

    # LLM: 覆盖观察不枚举目录；耐久 dirty 也是未收敛工作，不能因旧迁移完成而忽略精确恢复通知。
    # 函数用途: 返回迁移/精确修复是否完成及剩余维护工作量。
    def coverage(self):
        if self.is_lazy_empty():
            return {"complete": True, "remaining": 0}
        with self._read_connection() as db:
            rk = db.root_key
            comp = db.execute("SELECT value FROM col_meta WHERE root_key=? AND key='cases_complete'", (rk,)).fetchone()
            complete = comp is not None and comp[0] == "1"
            remaining = db.execute("SELECT count(*) FROM col_inventory WHERE root_key=? AND done=0", (rk,)).fetchone()[0]
            remaining += db.execute("SELECT count(*) FROM col_dirty WHERE root_key=?", (rk,)).fetchone()[0]
            return {"complete": complete and remaining == 0, "remaining": remaining}

    # LLM: 后台一次发现后使用稳定 SQL seq；包括已知 SQL case，防止缺 canonical 的旧身份被静默丢弃。
    # 函数用途: 建立可重启的 case 库存，每次内存及 SQL 参数为固定页。
    def inventory_batch(self):
        if self.is_lazy_empty():
            return []
        self._note_case_write()
        with ExitStack() as stack:
            if self._owner_root is None:
                stack.enter_context(locked_json_path(self.root / ".history-inventory"))
            with self.connect() as db:
                rk = db.root_key
                ready_row = db.execute("SELECT value FROM col_meta WHERE root_key=? AND key='inventory_ready'", (rk,)).fetchone()
                ready = ready_row is not None and ready_row[0] == "1"
                if not ready:
                    cursor = db.execute("SELECT case_id FROM col_cases WHERE root_key=? ORDER BY case_id", (rk,))
                    for page in iter(lambda: cursor.fetchmany(self.PAGE_SIZE), []):
                        db.executemany(
                            "INSERT OR IGNORE INTO col_inventory(root_key, case_id) VALUES (?,?)",
                            [(rk, r[0]) for r in page],
                        )
            if not ready:
                page = []
                try:
                    with os.scandir(self.root / "cases") as entries:
                        for entry in entries:
                            if entry.name.endswith(".json"):
                                page.append((self._root_key, entry.name[:-5]))
                            if len(page) == self.PAGE_SIZE:
                                with self.connect() as db:
                                    db.executemany("INSERT OR IGNORE INTO col_inventory(root_key, case_id) VALUES (?,?)", page)
                                page.clear()
                except FileNotFoundError:  # absent: 新项目尚无 cases 目录，直接标记库存就绪。
                    pass
                with self.connect() as db:
                    db.executemany("INSERT OR IGNORE INTO col_inventory(root_key, case_id) VALUES (?,?)", page)
                    db.execute("UPDATE col_meta SET value='1' WHERE root_key=? AND key='inventory_ready'", (db.root_key,))
            with self._read_connection() as db:
                return [
                    (row[0], row[1]) for row in db.execute(
                        "SELECT seq,case_id FROM col_inventory WHERE root_key=? AND done=0 ORDER BY seq LIMIT ?",
                        (db.root_key, self.PAGE_SIZE),
                    )
                ]

    # LLM: 只有原文件复核成功的精确 case 才完成；失败库存不跳过，后续维护可在原 seq 重试。
    # 函数用途: 标记一条迁移库存完成，并在全部库存清空后提交完整覆盖。
    def complete_inventory(self, seq):
        if self.is_lazy_empty() and seq is None:
            return
        self._note_case_write()
        with self.connect() as db:
            rk = db.root_key
            if seq is not None:
                db.execute("UPDATE col_inventory SET done=1 WHERE root_key=? AND seq=?", (rk, seq))
            remaining = db.execute("SELECT 1 FROM col_inventory WHERE root_key=? AND done=0 LIMIT 1", (rk,)).fetchone()
            ready_row = db.execute("SELECT value FROM col_meta WHERE root_key=? AND key='inventory_ready'", (rk,)).fetchone()
            ready = ready_row is not None and ready_row[0] == "1"
            db.execute(
                "UPDATE col_meta SET value=? WHERE root_key=? AND key='cases_complete'",
                (str(int(ready and not remaining)), rk),
            )

    # LLM: 一个读事务按精确身份点查；错误查询固定稀疏错误表为外层，不让优化器反向遍历所有 open case。
    # 函数用途: 获取有限目标的待回应请求及覆盖/坏账事实，关闭及已回应历史不进入候选。
    def pending_rows(self, identities, limit):
        if self.is_lazy_empty():
            return [], []
        identities = sorted(identities)
        selected, errors = {}, []
        slots = ",".join("?" for _ in identities)
        with self._read_connection() as db:
            rk = db.root_key
            for identity in identities:
                sql = (
                    "SELECT p.case_id,p.request_id,c.payload,r.payload,f.signature,p.priority,p.created,p.case_created,p.request_seq "
                    "FROM col_pending p INDEXED BY idx_col_pending_order "
                    "JOIN col_cases c ON c.root_key=p.root_key AND c.case_id=p.case_id "
                    "JOIN col_requests r ON r.root_key=p.root_key AND r.case_id=p.case_id AND r.request_id=p.request_id "
                    "LEFT JOIN col_case_files f ON f.root_key=p.root_key AND f.case_id=p.case_id "
                    "WHERE p.root_key=? AND p.identity=? "
                    "AND NOT EXISTS(SELECT 1 FROM col_dirty d WHERE d.root_key=p.root_key AND d.case_id=p.case_id) "
                    "AND NOT EXISTS(SELECT 1 FROM col_responses e WHERE e.root_key=p.root_key AND e.case_id=p.case_id "
                    f"AND e.request_id=p.request_id AND e.identity IN ({slots})) "
                    "ORDER BY p.priority,p.created,p.case_created,p.case_id,p.request_seq"
                )
                values = [rk, identity, *identities]
                if limit > 0:
                    sql += " LIMIT ?"
                    values.append(limit)
                cursor = db.execute(sql, values)
                for page in iter(lambda: cursor.fetchmany(self.PAGE_SIZE), []):
                    for row in page:
                        row_tuple = tuple(row)
                        selected[(row_tuple[0], row_tuple[1])] = row_tuple
            comp = db.execute("SELECT value FROM col_meta WHERE root_key=? AND key='cases_complete'", (rk,)).fetchone()
            if comp is None or comp[0] != "1":
                errors.append({"context": "collaboration.pending.index", "error_type": "PartialCoverage", "message": "legacy case migration is partial"})
            dirty = list(db.execute(
                "SELECT case_id FROM col_dirty WHERE root_key=? ORDER BY case_id LIMIT ?",
                (rk, self.PAGE_SIZE + 1),
            ))
            errors.extend({"context": "collaboration.pending.index", "error_type": "PendingCanonicalCommit", "case_id": item[0]} for item in dirty)
            for row in db.execute(
                "SELECT e.payload FROM col_case_errors e CROSS JOIN col_cases c ON c.root_key=e.root_key AND c.case_id=e.case_id "
                "WHERE e.root_key=? AND c.status='open' LIMIT ?",
                (rk, self.PAGE_SIZE + 1),
            ):
                errors.extend(json.loads(row[0]))
        rows = sorted(selected.values(), key=lambda row: (row[5], row[6], row[7], row[0], row[8]))
        return (rows if limit <= 0 else rows[:limit]), errors


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# LLM: 签名包含 dev/ino/size/mtime/ctime；只用 stat 检测外部替换，不读文件全文。
# 函数用途: 返回一个来源文件的身份指纹，文件缺失返回空串。
def file_signature(path):
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 来源文件尚不存在时返回空签名。
        return ""
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"collaboration source is not a regular file: {path}")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _source_version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _persisted_signature_matches(root: Path, parts: tuple[str, ...], saved: str | None, current: str) -> bool:
    """原精确指纹一致继续快放；升级后仅因旧 4 段签名缺 ctime 时，与现行 stat 核对前四项并校验文件非符号链接。"""
    if saved is None:
        return False
    if saved == current:
        return True
    if not saved or not current or saved.count(":") != 3:
        return False
    return current.startswith(saved + ":")


class _LegacyStream:
    """固定小块流式读取旧 JSON 顶层成员，防止单次载入大名册。"""

    def __init__(self, stream, max_chars):
        self.stream = stream
        self.max_chars = max_chars
        self.buffer = ""
        self.pos = 0
        self.eof = False
        self.decoder = json.JSONDecoder()

    def _read(self):
        chunk = self.stream.read(65536)
        if not chunk:
            self.eof = True
            return False
        self.buffer = self.buffer[self.pos:] + chunk
        self.pos = 0
        return True

    def peek(self):
        while True:
            while self.pos < len(self.buffer) and self.buffer[self.pos].isspace():
                self.pos += 1
            if self.pos < len(self.buffer):
                return self.buffer[self.pos]
            if self.eof or not self._read():
                return ""

    def expect(self, symbol):
        if self.peek() != symbol:
            raise ValueError(f"expected {symbol!r} in legacy capability roster")
        self.pos += 1

    def value(self):
        while True:
            self.peek()
            try:
                item, self.pos = self.decoder.raw_decode(self.buffer, self.pos)
                return item
            except json.JSONDecodeError as error:
                if self.eof or len(self.buffer) - self.pos > self.max_chars:
                    raise ValueError("invalid or oversized legacy capability entry") from error
                if not self._read():
                    raise ValueError("truncated legacy capability entry") from error


def _legacy_values(stream, max_chars):
    reader = _LegacyStream(stream, max_chars)
    opening = reader.peek()
    if opening == "[":
        reader.expect("[")
        if reader.peek() == "]":
            return
        while True:
            yield reader.value()
            nxt = reader.peek()
            if nxt == ",":
                reader.pos += 1
            elif nxt == "]":
                return
            else:
                raise ValueError("malformed legacy capability array")
    if opening == "{":
        reader.expect("{")
        if reader.peek() == "}":
            return
        while True:
            reader.value()
            reader.expect(":")
            yield reader.value()
            nxt = reader.peek()
            if nxt == ",":
                reader.pos += 1
            elif nxt == "}":
                return
            else:
                raise ValueError("malformed legacy capability map")
    raise ValueError("legacy capability roster must be a JSON object or array")
