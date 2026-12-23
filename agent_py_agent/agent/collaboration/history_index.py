"""按行能力登记及协作待回应读投影；case/请求/证据原文件仍是权威。"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import stat
import time
from contextlib import ExitStack, contextmanager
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


class HandoffCoverageError(RuntimeError):
    def __init__(self, reason):
        super().__init__(f"HANDOFF_COVERAGE_UNAVAILABLE: {reason}。本次未修改账本（not_started）。"
                         "请等待协作维护核验账本并重新提交索引后重试。")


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
        entries.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(entries)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _cleanup_legacy_history_files(root: Path, legacy_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        _unlink_quiet(Path(f"{legacy_path}{suffix}") if suffix else legacy_path)
    for name in _LEGACY_LOCK_FILES:
        _unlink_quiet(root / name)


def _legacy_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,),
    ).fetchone() is not None


def _migrate_legacy_history_db(legacy_path: Path, rt_db: sqlite3.Connection, root_key: str) -> None:
    src = sqlite3.connect(str(legacy_path), timeout=5.0)
    try:
        if _legacy_table_exists(src, "agents"):
            rows = src.execute("SELECT agent_id, payload, source FROM agents ORDER BY rowid").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_agents(root_key, agent_id, payload, source) VALUES (?,?,?,?)",
                [(root_key, r[0], r[1], r[2]) for r in rows],
            )
        if _legacy_table_exists(src, "active_agents"):
            rows = src.execute("SELECT agent_id, load FROM active_agents").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_active_agents(root_key, agent_id, load) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "agent_features"):
            rows = src.execute("SELECT agent_id, feature FROM agent_features").fetchall()
            rt_db.executemany(
                "INSERT OR IGNORE INTO col_agent_features(root_key, agent_id, feature) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "cases"):
            rows = src.execute("SELECT case_id, payload, status, created FROM cases").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_cases(root_key, case_id, payload, status, created) VALUES (?,?,?,?,?)",
                [(root_key, r[0], r[1], r[2], r[3]) for r in rows],
            )
        if _legacy_table_exists(src, "case_tick_checks"):
            rows = src.execute("SELECT case_id, next_due, urgent_min, normal_min FROM case_tick_checks").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_case_tick_checks(root_key, case_id, next_due, urgent_min, normal_min) "
                "VALUES (?,?,?,?,?)",
                [(root_key, r[0], r[1], r[2], r[3]) for r in rows],
            )
        req_seq_map: dict[tuple[str, str], int] = {}
        if _legacy_table_exists(src, "requests"):
            rows = src.execute(
                "SELECT seq, case_id, request_id, payload, eligible, priority, created FROM requests ORDER BY seq",
            ).fetchall()
            for _old_seq, case_id, request_id, payload, eligible, priority, created in rows:
                new_seq = rt_db.execute(
                    "INSERT INTO col_requests(root_key, case_id, request_id, payload, eligible, priority, created) "
                    "VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(root_key, case_id, request_id) DO UPDATE SET "
                    "payload=excluded.payload, eligible=excluded.eligible, priority=excluded.priority, "
                    "created=excluded.created RETURNING seq",
                    (root_key, case_id, request_id, payload, eligible, priority, created),
                ).fetchone()[0]
                req_seq_map[(case_id, request_id)] = int(new_seq)
        if _legacy_table_exists(src, "targets"):
            rows = src.execute("SELECT case_id, request_id, identity FROM targets").fetchall()
            rt_db.executemany(
                "INSERT OR IGNORE INTO col_targets(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
                [(root_key, r[0], r[1], r[2]) for r in rows],
            )
        if _legacy_table_exists(src, "responses"):
            rows = src.execute("SELECT case_id, request_id, identity FROM responses").fetchall()
            rt_db.executemany(
                "INSERT OR IGNORE INTO col_responses(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
                [(root_key, r[0], r[1], r[2]) for r in rows],
            )
        if _legacy_table_exists(src, "pending"):
            rows = src.execute(
                "SELECT identity, case_id, request_id, priority, created, case_created, request_seq FROM pending",
            ).fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_pending"
                "(root_key, identity, case_id, request_id, priority, created, case_created, request_seq) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    (root_key, r[0], r[1], r[2], r[3], r[4], r[5], req_seq_map.get((r[1], r[2]), r[6]))
                    for r in rows
                ],
            )
        if _legacy_table_exists(src, "dirty"):
            rows = src.execute("SELECT case_id, published FROM dirty").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_dirty(root_key, case_id, published) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "case_files"):
            rows = src.execute("SELECT case_id, signature FROM case_files").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_case_files(root_key, case_id, signature) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "case_errors"):
            rows = src.execute("SELECT case_id, payload FROM case_errors").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_case_errors(root_key, case_id, payload) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "inventory"):
            rows = src.execute("SELECT case_id, done FROM inventory ORDER BY seq").fetchall()
            rt_db.executemany(
                "INSERT OR IGNORE INTO col_inventory(root_key, case_id, done) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "meta"):
            rows = src.execute("SELECT key, value FROM meta").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_meta(root_key, key, value) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "roster_seen"):
            rows = src.execute("SELECT agent_id FROM roster_seen").fetchall()
            rt_db.executemany(
                "INSERT OR IGNORE INTO col_roster_seen(root_key, agent_id) VALUES (?,?)",
                [(root_key, r[0]) for r in rows],
            )
        handoff_seq_map: dict[int, int] = {}
        if _legacy_table_exists(src, "handoff_rows"):
            rows = src.execute(
                "SELECT seq, case_id, item_id, state, actor, payload FROM handoff_rows ORDER BY seq",
            ).fetchall()
            for old_seq, case_id, item_id, state, actor, payload in rows:
                new_seq = rt_db.execute(
                    "INSERT INTO col_handoff_rows(root_key, case_id, item_id, state, actor, payload) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(root_key, case_id, item_id) DO UPDATE SET "
                    "state=excluded.state, actor=excluded.actor, payload=excluded.payload RETURNING seq",
                    (root_key, case_id, item_id, state, actor, payload),
                ).fetchone()[0]
                handoff_seq_map[int(old_seq)] = int(new_seq)
        if _legacy_table_exists(src, "handoff_routes"):
            rows = src.execute("SELECT scope, case_id, seq FROM handoff_routes").fetchall()
            rt_db.executemany(
                "INSERT OR IGNORE INTO col_handoff_routes(root_key, scope, case_id, seq) VALUES (?,?,?,?)",
                [(root_key, r[0], r[1], handoff_seq_map[int(r[2])]) for r in rows if int(r[2]) in handoff_seq_map],
            )
        if _legacy_table_exists(src, "handoff_counts"):
            rows = src.execute("SELECT scope, n FROM handoff_counts").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_handoff_counts(root_key, scope, n) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
        if _legacy_table_exists(src, "handoff_sources"):
            rows = src.execute("SELECT case_id, signature FROM handoff_sources").fetchall()
            rt_db.executemany(
                "INSERT OR REPLACE INTO col_handoff_sources(root_key, case_id, signature) VALUES (?,?,?)",
                [(root_key, r[0], r[1]) for r in rows],
            )
    finally:
        src.close()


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
        extracted = kept_file_families.extract_user_owner_root(Path(os.path.abspath(self.root)).parts)
        if extracted is not None:
            owner_root, remainder = extracted
            self._owner_root: Path | None = owner_root
            self._root_key: str = "/".join(remainder)
            self._family_name: str = f"col_history_index:{self._root_key}"
            self.uses_runtime_db: bool = True
            self.path = kept_files.db_path_for_root(owner_root, "user")
            self._materialized: bool = False
            if self._legacy_path.exists() or self._has_legacy_sources():
                if kept_files.is_writable_process():
                    self._ensure_materialized()
                elif self._family_enabled_in_runtime_db():
                    self._materialized = True
                elif self._legacy_path.exists():
                    self.uses_runtime_db = False
                    self.path = self._legacy_path
                    self._materialized = True
            elif self._family_enabled_in_runtime_db():
                self._materialized = True
            return

        self._owner_root = None
        self._root_key = ""
        self._family_name = ""
        self.uses_runtime_db = False
        self._materialized = True
        ensure_private_dir(self.root)
        self.path = self._legacy_path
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

    def is_lazy_empty(self) -> bool:
        return self.uses_runtime_db and not self._materialized

    def _has_legacy_sources(self) -> bool:
        if (self.root / "agent_capabilities.json").exists():
            return True
        if (self.root / "handoff_items").exists():
            return True
        try:
            with os.scandir(self.root / "cases") as entries:
                if next(entries, None) is not None:
                    return True
        except FileNotFoundError:
            pass
        return False

    def _family_enabled_in_runtime_db(self) -> bool:
        if not self.uses_runtime_db or self._owner_root is None:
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

    def _seed_runtime_meta(self, db: sqlite3.Connection) -> None:
        rk = self._root_key
        if not db.execute("SELECT 1 FROM col_meta WHERE root_key=? AND key='handoffs_complete'", (rk,)).fetchone():
            complete = "0" if (self.root / "handoff_items").exists() else "1"
            db.execute("INSERT INTO col_meta(root_key, key, value) VALUES (?, 'handoffs_complete', ?)", (rk, complete))
        if not db.execute("SELECT 1 FROM col_meta WHERE root_key=? AND key='cases_complete'", (rk,)).fetchone():
            try:
                with os.scandir(self.root / "cases") as entries:
                    legacy = next(entries, None) is not None
            except FileNotFoundError:
                legacy = False
            db.executemany(
                "INSERT OR IGNORE INTO col_meta(root_key, key, value) VALUES (?, ?, ?)",
                [
                    (rk, "cases_complete", str(int(not legacy))),
                    (rk, "inventory_ready", str(int(not legacy))),
                ],
            )

    def _ensure_materialized(self) -> None:
        if not self.uses_runtime_db or self._materialized:
            return
        assert self._owner_root is not None
        legacy_present = self._legacy_path.exists()
        with kept_files.transaction(self._owner_root, scope="user", durable=True) as db:
            row = db.execute(
                "SELECT enabled FROM kept_families WHERE family=?", (self._family_name,),
            ).fetchone()
            already = row is not None and int(row[0]) == 1
            if not already:
                if legacy_present:
                    _migrate_legacy_history_db(self._legacy_path, db, self._root_key)
                self._seed_runtime_meta(db)
                db.execute(
                    "INSERT INTO kept_families(family, enabled, changes) VALUES (?, 1, 0) "
                    "ON CONFLICT(family) DO UPDATE SET enabled=1",
                    (self._family_name,),
                )
        _cleanup_legacy_history_files(self.root, self._legacy_path)
        self._materialized = True

    @contextmanager
    def _rt_read(self):
        assert self._owner_root is not None
        with kept_files._borrow_read_connection(self._owner_root, "user", writable_hint=False) as conn:
            if conn is None:
                raise FileNotFoundError(self.path)
            yield conn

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
    # 函数用途: 在当前连接安装原投影表和覆盖标记。
    def _install(self, db):
        self._note_case_write()
        # executescript 在入口提交上一事务；两组表放在同一个显式事务里，由 connect 复核身份后提交。
        db.executescript("""
                    BEGIN;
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
                    CREATE INDEX IF NOT EXISTS cases_tick_order
                        ON cases(created,case_id) WHERE status='open';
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
                        seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL UNIQUE, done INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS remaining_inventory ON inventory(done,seq);
                    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS roster_seen (agent_id TEXT PRIMARY KEY);
                    CREATE TABLE IF NOT EXISTS handoff_rows (
                        seq INTEGER PRIMARY KEY, case_id TEXT NOT NULL, item_id TEXT NOT NULL,
                        state TEXT NOT NULL, actor TEXT NOT NULL, payload TEXT NOT NULL,
                        UNIQUE(case_id,item_id)
                    );
                    CREATE INDEX IF NOT EXISTS handoff_case_order ON handoff_rows(case_id,seq);
                    CREATE TABLE IF NOT EXISTS handoff_routes (
                        scope TEXT NOT NULL, case_id TEXT NOT NULL, seq INTEGER NOT NULL
                            REFERENCES handoff_rows(seq) ON DELETE CASCADE,
                        PRIMARY KEY(scope,case_id,seq)
                    ) WITHOUT ROWID;
                    CREATE TABLE IF NOT EXISTS handoff_counts (scope TEXT PRIMARY KEY, n INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS handoff_sources (case_id TEXT PRIMARY KEY, signature TEXT);
                    CREATE INDEX IF NOT EXISTS handoff_dirty ON handoff_sources(case_id) WHERE signature IS NULL;
        """)
        if not db.execute("SELECT 1 FROM meta WHERE key='handoffs_complete'").fetchone():
            complete = "0" if (self.root / "handoff_items").exists() else "1"
            db.execute("INSERT INTO meta VALUES ('handoffs_complete',?)", (complete,))
        if not db.execute("SELECT 1 FROM meta WHERE key='cases_complete'").fetchone():
            try:
                with os.scandir(self.root / "cases") as entries:
                    legacy = next(entries, None) is not None
            except FileNotFoundError:
                legacy = False
            db.executemany("INSERT INTO meta VALUES (?,?)", [("cases_complete", str(int(not legacy))),
                           ("inventory_ready", str(int(not legacy)))])

    # LLM: 每连接只点查覆盖header；缺表或种子未完成时重用原安装器，其他SQLite错误原样拒绝。
    # 函数用途: 修复未初始化的schema，供调用者复核身份并在交给业务前提交。
    def _ensure_schema(self, db):
        try:
            if db.execute("SELECT 1 FROM meta WHERE key='cases_complete'").fetchone():
                return False
        except OperationalError as exc:
            if str(exc) != "no such table: meta":
                raise
        self._install(db)
        return True

    @contextmanager
    def _read_handoffs(self):
        try:
            if self.uses_runtime_db:
                with self._rt_read() as db:
                    yield db
            else:
                with self._read_snapshot(blocking=False) as db:
                    yield db
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HandoffCoverageError(f"索引读取失败（{type(exc).__name__}）") from exc

    @contextmanager
    def _read_snapshot(self, *, blocking=True, deadline=None):
        if self.uses_runtime_db:
            with self._rt_read() as db:
                yield db
            return
        self._sqlite_files()
        # 预算限制等待；本页 SQL 已完成时仍核验快照，调用方按同一截止决定是否处理该页。
        timeout = 5 if deadline is None else max(0, deadline - time.monotonic())
        with readonly_sqlite_connection(self.path, blocking=blocking, timeout=timeout) as db:
            db.execute("BEGIN")
            yield db
            self._sqlite_files()

    def mark_handoff_dirty(self, case_id):
        with self.connect() as db:
            if self.uses_runtime_db:
                rk = self._root_key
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
            previous = db.execute("SELECT signature FROM handoff_sources WHERE case_id=?", (case_id,)).fetchone()
            db.execute("INSERT INTO handoff_sources VALUES (?,NULL) ON CONFLICT(case_id) "
                       "DO UPDATE SET signature=NULL", (case_id,))
            return previous[0] if previous else None

    @staticmethod
    def _handoff_scopes(case_id, state, actor):
        return [_encode([c, s, a]) for c in (None, case_id)
                for s in (None, state) for a in (None, actor)]

    def publish_handoffs(self, case_id, signature, items, *, replace_case):
        with self.connect() as db:
            if self.uses_runtime_db:
                rk = self._root_key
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
                return

            if replace_case:
                previous = db.execute("SELECT seq,state,actor FROM handoff_rows WHERE case_id=?", (case_id,))
                for seq, state, actor in previous.fetchall():
                    self._remove_handoff_routes(db, case_id, seq, state, actor)
                db.execute("DELETE FROM handoff_rows WHERE case_id=?", (case_id,))
            for item in items:
                old = db.execute("SELECT seq,state,actor FROM handoff_rows WHERE case_id=? AND item_id=?",
                                 (case_id, item.item_id)).fetchone()
                if old is not None:
                    self._remove_handoff_routes(db, case_id, *old)
                seq = db.execute(
                    "INSERT INTO handoff_rows(case_id,item_id,state,actor,payload) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(case_id,item_id) DO UPDATE SET state=excluded.state,actor=excluded.actor,"
                    "payload=excluded.payload RETURNING seq",
                    (case_id, item.item_id, item.state, item.responsible_actor, _encode(item.to_dict()))
                ).fetchone()[0]
                scopes = self._handoff_scopes(case_id, item.state, item.responsible_actor)
                db.executemany("INSERT INTO handoff_routes VALUES (?,?,?)", ((scope, case_id, seq) for scope in scopes))
                db.executemany("INSERT INTO handoff_counts VALUES (?,1) ON CONFLICT(scope) "
                               "DO UPDATE SET n=n+1", ((scope,) for scope in scopes))
            db.execute("UPDATE handoff_sources SET signature=? WHERE case_id=?", (signature, case_id))

    def _remove_handoff_routes(self, db, case_id, seq, state, actor):
        scopes = self._handoff_scopes(case_id, state, actor)
        if self.uses_runtime_db:
            rk = self._root_key
            db.executemany(
                "DELETE FROM col_handoff_routes WHERE root_key=? AND scope=? AND case_id=? AND seq=?",
                ((rk, scope, case_id, seq) for scope in scopes),
            )
            db.executemany(
                "UPDATE col_handoff_counts SET n=n-1 WHERE root_key=? AND scope=?",
                ((rk, scope) for scope in scopes),
            )
            db.executemany(
                "DELETE FROM col_handoff_counts WHERE root_key=? AND scope=? AND n=0",
                ((rk, scope) for scope in scopes),
            )
            return
        db.executemany("DELETE FROM handoff_routes WHERE scope=? AND case_id=? AND seq=?",
                       ((scope, case_id, seq) for scope in scopes))
        db.executemany("UPDATE handoff_counts SET n=n-1 WHERE scope=?", ((scope,) for scope in scopes))
        db.executemany("DELETE FROM handoff_counts WHERE scope=? AND n=0", ((scope,) for scope in scopes))

    def handoff_coverage(self):
        if self.is_lazy_empty():
            return True, []
        if self.uses_runtime_db:
            rk = self._root_key
            with self._rt_read() as db:
                complete = db.execute(
                    "SELECT value FROM col_meta WHERE root_key=? AND key='handoffs_complete'", (rk,),
                ).fetchone()
                dirty = db.execute(
                    "SELECT case_id FROM col_handoff_sources WHERE root_key=? AND signature IS NULL "
                    "ORDER BY case_id LIMIT ?",
                    (rk, self.PAGE_SIZE),
                ).fetchall()
            return (complete is not None and complete[0] == "1"), [row[0] for row in dirty]
        with self.connect() as db:
            complete = db.execute("SELECT value FROM meta WHERE key='handoffs_complete'").fetchone()
            dirty = db.execute("SELECT case_id FROM handoff_sources WHERE signature IS NULL "
                               "ORDER BY case_id LIMIT ?", (self.PAGE_SIZE,)).fetchall()
        return complete is not None and complete[0] == "1", [row[0] for row in dirty]

    def complete_handoffs(self):
        with self.connect() as db:
            if self.uses_runtime_db:
                db.execute(
                    "UPDATE col_meta SET value='1' WHERE root_key=? AND key='handoffs_complete'",
                    (self._root_key,),
                )
                return
            db.execute("UPDATE meta SET value='1' WHERE key='handoffs_complete'")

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
            if self.uses_runtime_db:
                rk = self._root_key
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
            else:
                if case_id is None:
                    complete = db.execute("SELECT value FROM meta WHERE key='handoffs_complete'").fetchone()
                    dirty = db.execute("SELECT 1 FROM handoff_sources WHERE signature IS NULL LIMIT 1").fetchone()
                    if complete is None or complete[0] != "1" or dirty:
                        raise HandoffCoverageError("全局覆盖尚未提交")
                else:
                    parts = ("handoff_items", case_id + ".jsonl")
                    current = file_signature(self.root.joinpath(*parts))
                    indexed = db.execute("SELECT signature FROM handoff_sources WHERE case_id=?", (case_id,)).fetchone()
                    if not _persisted_signature_matches(self.root, parts, indexed[0] if indexed else "", current):
                        raise HandoffCoverageError("该 case 的账本版本尚未提交")
                count = db.execute("SELECT n FROM handoff_counts WHERE scope=?", (scope,)).fetchone()
                rows = db.execute(
                    "SELECT route.case_id,route.seq,item.payload FROM handoff_routes route "
                    "CROSS JOIN handoff_rows item ON item.seq=route.seq "
                    "WHERE route.scope=? AND (route.case_id,route.seq)>(?,?) ORDER BY route.case_id,route.seq LIMIT ?",
                    (scope, *after, limit + 1)).fetchall()
                if case_id is None:
                    for candidate in {row[0] for row in rows}:
                        signature = db.execute("SELECT signature FROM handoff_sources WHERE case_id=?",
                                               (candidate,)).fetchone()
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
        if self.uses_runtime_db:
            self._ensure_materialized()
            assert self._owner_root is not None
            with kept_files.transaction(self._owner_root, scope="user", durable=True) as db:
                yield db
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
            with db:
                if self._ensure_schema(db):
                    verify()
                    db.commit()
                    logger.warning("SQLITE_SCHEMA_REINSTALLED store=collaboration_history path=%s", self.path)
                yield db
                verify()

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

    # LLM: 原子更新一个身份及活跃投影；legacy 可恢复 retired 身份，但不能覆盖 native 的后来登记。
    # 函数用途: 按精确 agent_id 登记能力，并同步独立活跃投影。
    def upsert_agent(self, capability, *, source="native", connection=None):
        if connection is None:
            with self.connect() as db:
                self.upsert_agent(capability, source=source, connection=db)
            return
        db = connection
        if self.uses_runtime_db:
            rk = self._root_key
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
            return
        if source == "legacy":
            existing = db.execute("SELECT source FROM agents WHERE agent_id=?", (capability.agent_id,)).fetchone()
            if existing and existing[0] not in {"legacy", "retired"}:
                return
        db.execute("INSERT INTO agents VALUES (?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                   "payload=excluded.payload,source=excluded.source",
                   (capability.agent_id, _encode(capability.to_dict()), source))
        db.execute("DELETE FROM active_agents WHERE agent_id=?", (capability.agent_id,))
        db.execute("DELETE FROM agent_features WHERE agent_id=?", (capability.agent_id,))
        if capability.status == AGENT_CAPABILITY_STATUS_AVAILABLE:
            db.execute("INSERT INTO active_agents VALUES (?,?)", (capability.agent_id, capability.load))
            db.executemany("INSERT OR IGNORE INTO agent_features VALUES (?,?)",
                           [(capability.agent_id, item) for item in capability.capabilities])

    # LLM: 固定页迁移旧来源；已知来源整文件消失也完成一次 retire，空签名作耐久完成标记，保留身份和 open 责任。
    # 函数用途: 可重启迁移任意大小旧名册，原件不改，重复身份遵守最后旧行及 native 优先规则。
    def migrate_roster(self):
        parts = ("agent_capabilities.json",)
        path = self.root.joinpath(*parts)
        if self.uses_runtime_db:
            signature = file_signature(path)
            if self.is_lazy_empty() and not signature:
                return
            rk = self._root_key
            with self.connect() as db:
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
            return

        with locked_json_path(self.root / ".history-roster-migration"):
            signature = file_signature(path)
            with self.connect() as db:
                meta = dict(db.execute("SELECT key,value FROM meta WHERE key LIKE 'roster_%'"))
                if _persisted_signature_matches(self.root, parts, meta.get("roster_complete"), signature):
                    if meta["roster_complete"] != signature:
                        db.execute("UPDATE meta SET value=? WHERE key='roster_complete'", (signature,))
                    return
                if not signature and "roster_complete" not in meta and not meta.get("roster_work"):
                    return
                same_work = _persisted_signature_matches(self.root, parts, meta.get("roster_work"), signature)
                offset = int(meta.get("roster_offset", "0")) if same_work else 0
                if not same_work:
                    db.execute("DELETE FROM roster_seen")
                    db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [("roster_work", signature), ("roster_offset", "0")])
                elif meta["roster_work"] != signature:
                    db.execute("UPDATE meta SET value=? WHERE key='roster_work'", (signature,))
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
                retired = "SELECT agent_id FROM agents WHERE source='legacy' AND agent_id NOT IN (SELECT agent_id FROM roster_seen)"
                db.execute(f"DELETE FROM active_agents WHERE agent_id IN ({retired})")
                db.execute(f"DELETE FROM agent_features WHERE agent_id IN ({retired})")
                db.execute("UPDATE agents SET source='retired' WHERE source='legacy' AND agent_id NOT IN (SELECT agent_id FROM roster_seen)")
                db.execute("INSERT OR REPLACE INTO meta VALUES ('roster_complete',?)", (signature,))

    # LLM: checkpoint 与本页能力行在同一事务，失败回滚整页；非对象旧值按原读取语义忽略但仍推进源序号。
    # 函数用途: 提交最多一页旧身份及耐久偏移。
    def _roster_page(self, page, offset):
        with self.connect() as db:
            for item in page:
                if not isinstance(item, dict):
                    continue
                capability = AgentCapability.from_dict(item)
                self.upsert_agent(capability, source="legacy", connection=db)
                if self.uses_runtime_db:
                    db.execute(
                        "INSERT OR IGNORE INTO col_roster_seen(root_key, agent_id) VALUES (?,?)",
                        (self._root_key, capability.agent_id),
                    )
                else:
                    db.execute("INSERT OR IGNORE INTO roster_seen VALUES (?)", (capability.agent_id,))
            if self.uses_runtime_db:
                db.execute(
                    "INSERT OR REPLACE INTO col_meta(root_key, key, value) VALUES (?,'roster_offset',?)",
                    (self._root_key, str(offset)),
                )
            else:
                db.execute("INSERT OR REPLACE INTO meta VALUES ('roster_offset',?)", (str(offset),))

    # LLM: 全集读取保留公开报告语义，不能让历史身份丢失。
    # 函数用途: 返回所有已登记身份的独立能力模型。
    def agents(self):
        if self.is_lazy_empty():
            return []
        self.migrate_roster()
        if self.uses_runtime_db:
            with self._rt_read() as db:
                return [
                    AgentCapability.from_dict(json.loads(row[0]))
                    for row in db.execute(
                        "SELECT payload FROM col_agents WHERE root_key=? ORDER BY rowid",
                        (self._root_key,),
                    )
                ]
        with self.connect() as db:
            return [AgentCapability.from_dict(json.loads(row[0])) for row in db.execute("SELECT payload FROM agents ORDER BY rowid")]

    # LLM: 精确指纹读不遍历历史；写者在原 case 锁内以此核验自己将要改写的规范版本。
    # 函数用途: 读取一个已发表 case 的来源指纹。
    def case_signature(self, case_id):
        if self.is_lazy_empty():
            return None
        if self.uses_runtime_db:
            with self._rt_read() as db:
                row = db.execute(
                    "SELECT signature FROM col_case_files WHERE root_key=? AND case_id=?",
                    (self._root_key, case_id),
                ).fetchone()
                return row[0] if row else None
        with self.connect() as db:
            row = db.execute("SELECT signature FROM case_files WHERE case_id=?", (case_id,)).fetchone()
            return row[0] if row else None

    def tick_page(self, *, now, limits, limit, deadline):
        """在同一 SQLite 只读事务中扫描固定页，未安装索引时保持覆盖未完成。"""
        if self.is_lazy_empty():
            self._last_tick_min_due = math.inf
            return None, [], False, False
        if self.uses_runtime_db:
            try:
                return self._read_tick_page(now=now, limits=limits, limit=limit, deadline=deadline)
            except FileNotFoundError:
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
        except FileNotFoundError:
            return None, (), True, False
        except ProjectionReadUnavailableError as exc:
            if exc.reason == "projection_file_missing":
                return None, (), True, False
            raise

    def _read_tick_page(self, *, now, limits, limit, deadline):
        from ..io.verified_read_cache import read_verified_projection_keys

        cache_key = ("tick_page_raw", int(limit))

        def _load_raw(_key):
            with self._read_snapshot(deadline=deadline) as db:
                if self.uses_runtime_db:
                    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='col_meta'").fetchone():
                        return (False, None, (), True, False)
                    return (True, *self._tick_page_raw_from_snapshot(db, limit=limit))
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='meta'").fetchone():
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

    def _tick_page_raw_from_snapshot(self, db, *, limit):
        if self.uses_runtime_db:
            rk = self._root_key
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

        cursor = db.execute("SELECT value FROM meta WHERE key='case_tick_cursor'").fetchone()
        after = tuple(json.loads(cursor[0])) if cursor and cursor[0] != "null" else None
        boundary = "AND (c.created,c.case_id)>(?,?)" if after is not None else ""
        raw_rows = tuple(db.execute(
            "SELECT c.created,c.case_id,f.signature,d.case_id IS NOT NULL,"
            "t.case_id IS NULL,t.urgent_min,t.normal_min,t.next_due "
            "FROM cases c INDEXED BY cases_tick_order "
            "LEFT JOIN case_files f ON f.case_id=c.case_id "
            "LEFT JOIN dirty d ON d.case_id=c.case_id "
            "LEFT JOIN case_tick_checks t ON t.case_id=c.case_id "
            f"WHERE c.status='open' {boundary} ORDER BY c.created,c.case_id LIMIT ?",
            (*(after or ()), limit),
        ).fetchall())
        comp_row = db.execute("SELECT value FROM meta WHERE key='cases_complete'").fetchone()
        partial = comp_row is None or comp_row[0] != "1"
        dirty = db.execute("SELECT 1 FROM dirty LIMIT 1").fetchone() is not None
        return cursor, raw_rows, partial, dirty

    def save_tick_progress(self, *, previous, cursor, checks, limits):
        """仅对未变化的规范版本登记判断结果，游标更新只接受原快照。"""
        self._note_case_write()
        # 到期后仍可无等待地提交已完成页；锁忙时保留旧游标，下一轮重读。
        with self.connect(blocking=False) as db:
            encoded = json.dumps(cursor)
            if self.uses_runtime_db:
                rk = self._root_key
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
                return
            db.executemany(
                "INSERT OR REPLACE INTO case_tick_checks "
                "SELECT f.case_id,?,?,? FROM case_files f JOIN cases c ON c.case_id=f.case_id "
                "WHERE f.case_id=? AND f.signature=? AND c.status='open' "
                "AND NOT EXISTS(SELECT 1 FROM dirty d WHERE d.case_id=f.case_id)",
                [(next_due, *limits, case_id, signature) for case_id, signature, next_due in checks],
            )
            if previous is None:
                db.execute("INSERT OR IGNORE INTO meta VALUES ('case_tick_cursor',?)", (encoded,))
            else:
                db.execute("UPDATE meta SET value=? WHERE key='case_tick_cursor' AND value=?", (encoded, previous[0]))

    # LLM: 索引未结标记先于 canonical 写；旧已发表事实只能增强，首次写失败不可释放已知旧 case。
    # 函数用途: 耐久标记一个 case 的投影正在更新。
    def mark_dirty(self, case_id, *, published):
        self._note_case_write()
        with self.connect() as db:
            if self.uses_runtime_db:
                rk = self._root_key
                published = published or bool(db.execute(
                    "SELECT 1 FROM col_cases WHERE root_key=? AND case_id=?", (rk, case_id),
                ).fetchone())
                db.execute(
                    "INSERT INTO col_dirty(root_key, case_id, published) VALUES (?,?,?) "
                    "ON CONFLICT(root_key, case_id) DO UPDATE SET published=max(published,excluded.published)",
                    (rk, case_id, int(published)),
                )
                return
            published = published or bool(db.execute("SELECT 1 FROM cases WHERE case_id=?", (case_id,)).fetchone())
            db.execute("INSERT INTO dirty VALUES (?,?) ON CONFLICT(case_id) DO UPDATE SET "
                       "published=max(published,excluded.published)", (case_id, int(published)))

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
            if self.uses_runtime_db:
                rk = self._root_key
                db.execute("INSERT OR REPLACE INTO col_case_files(root_key, case_id, signature) VALUES (?,?,?)", (rk, case_id, signature))
                db.execute("DELETE FROM col_case_tick_checks WHERE root_key=? AND case_id=?", (rk, case_id))
                db.execute("DELETE FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case_id))
            else:
                db.execute("INSERT OR REPLACE INTO case_files VALUES (?,?)", (case_id, signature))
                db.execute("DELETE FROM case_tick_checks WHERE case_id=?", (case_id,))
                db.execute("DELETE FROM dirty WHERE case_id=?", (case_id,))

    # LLM: case 原状态仍按字面 open 匹配；关闭时清热路由，重开时按保留的请求/回应恢复，不删除历史身份。
    # 函数用途: 更新一个 case 的规范投影及其路由状态。
    def _put_case(self, db, case):
        if self.uses_runtime_db:
            db.execute(
                "INSERT INTO col_cases(root_key, case_id, payload, status, created) VALUES (?,?,?,?,?) "
                "ON CONFLICT(root_key, case_id) DO UPDATE SET "
                "payload=excluded.payload,status=excluded.status,created=excluded.created",
                (self._root_key, case.case_id, _encode(case.to_dict()), case.status, case.created_at),
            )
        else:
            db.execute("INSERT INTO cases VALUES (?,?,?,?) ON CONFLICT(case_id) DO UPDATE SET "
                       "payload=excluded.payload,status=excluded.status,created=excluded.created",
                       (case.case_id, _encode(case.to_dict()), case.status, case.created_at))
        self._refresh_routes(db, case.case_id)

    # LLM: completed 没有证据时仍按原 pending 语义等待；只有 declined/blocked 排除，精确目标不扩名/角色。
    # 函数用途: 保存一条请求的最后快照、目标集合和独立热路由。
    def _put_request(self, db, request):
        eligible = int(not (is_declined_request_status(request.status) or is_blocked_request_status(request.status)))
        if self.uses_runtime_db:
            rk = self._root_key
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
        else:
            db.execute("INSERT INTO requests(case_id,request_id,payload,eligible,priority,created) VALUES (?,?,?,?,?,?) "
                       "ON CONFLICT(case_id,request_id) DO UPDATE SET payload=excluded.payload,eligible=excluded.eligible,"
                       "priority=excluded.priority,created=excluded.created",
                       (request.case_id, request.request_id, _encode(request.to_dict()), eligible, request.priority, request.created_at))
            db.execute("DELETE FROM targets WHERE case_id=? AND request_id=?", (request.case_id, request.request_id))
            db.executemany("INSERT INTO targets VALUES (?,?,?)", [(request.case_id, request.request_id, identity)
                           for identity in agent_identity_keys(request.target_agent_ids)])
        self._refresh_routes(db, request.case_id, request.request_id)

    # LLM: 任意有效回应都停止同一 source 的等待，matched 不改变该合同；回应历史永久保留供改派/重开复核。
    # 函数用途: 登记请求的精确回应身份，移除已回答的热路由。
    def _put_evidence(self, db, evidence):
        if evidence.request_id and evidence.source_agent_id:
            if self.uses_runtime_db:
                rk = self._root_key
                db.executemany(
                    "INSERT OR IGNORE INTO col_responses(root_key, case_id, request_id, identity) VALUES (?,?,?,?)",
                    [(rk, evidence.case_id, evidence.request_id, identity) for identity in agent_identity_keys(evidence.source_agent_id)],
                )
            else:
                db.executemany("INSERT OR IGNORE INTO responses VALUES (?,?,?)", [
                    (evidence.case_id, evidence.request_id, identity) for identity in agent_identity_keys(evidence.source_agent_id)])
            self._refresh_routes(db, evidence.case_id, evidence.request_id)

    # LLM: 所有删除和重建均带 case/request 索引键；热表不包含关闭 case、拒绝/阻塞及已回应的目标。
    # 函数用途: 只重算被修改的 case 或请求的派发候选。
    def _refresh_routes(self, db, case_id, request_id=None):
        if self.uses_runtime_db:
            rk = self._root_key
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
            return
        where, values = "case_id=?", [case_id]
        selected = "t.case_id=?"
        if request_id is not None:
            where += " AND request_id=?"
            selected += " AND t.request_id=?"
            values.append(request_id)
        db.execute("DELETE FROM pending WHERE " + where, values)
        db.execute("INSERT OR IGNORE INTO pending SELECT t.identity,t.case_id,t.request_id,r.priority,r.created,c.created,r.seq "
                   "FROM targets t JOIN requests r ON r.case_id=t.case_id AND r.request_id=t.request_id "
                   "JOIN cases c ON c.case_id=t.case_id WHERE " + selected + " AND c.status='open' AND r.eligible=1 "
                   "AND NOT EXISTS(SELECT 1 FROM responses e WHERE e.case_id=t.case_id "
                   "AND e.request_id=t.request_id AND e.identity=t.identity)", values)

    # LLM: 仅迁移或精确 dirty 恢复走全 case 重建；规范文件错误保留在独立错误表，不冒充空账。
    # 函数用途: 在原 case 锁内原子替换一个 case 的读投影并清理耐久 pending。
    def sync_case(self, case, requests, evidence, errors, signature):
        self._assert_case_rows(case.case_id, requests)
        self._assert_case_rows(case.case_id, evidence)
        self._note_case_write()
        with self.connect() as db:
            if self.uses_runtime_db:
                rk = self._root_key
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
                return
            for table in ("pending", "targets", "responses", "requests"):
                db.execute(f"DELETE FROM {table} WHERE case_id=?", (case.case_id,))
            self._put_case(db, case)
            for request in requests:
                self._put_request(db, request)
            for item in evidence:
                self._put_evidence(db, item)
            db.execute("DELETE FROM case_errors WHERE case_id=?", (case.case_id,))
            if errors:
                db.execute("INSERT INTO case_errors VALUES (?,?)", (case.case_id, _encode(errors)))
            db.execute("INSERT OR REPLACE INTO case_files VALUES (?,?)", (case.case_id, signature))
            db.execute("DELETE FROM case_tick_checks WHERE case_id=?", (case.case_id,))
            db.execute("DELETE FROM dirty WHERE case_id=?", (case_id := case.case_id,))

    # LLM: 首写尚未发表需耐久 published=0 且 canonical 缺失共同证明；旧已发表缺失一直保持未知。
    # 函数用途: 精确清除没有产生任何 case 的失败首写占位。
    def discard_unpublished(self, case_id):
        self._note_case_write()
        with self.connect() as db:
            if self.uses_runtime_db:
                rk = self._root_key
                row = db.execute("SELECT published FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case_id)).fetchone()
                if row is not None and row[0] == 0 and not db.execute("SELECT 1 FROM col_cases WHERE root_key=? AND case_id=?", (rk, case_id)).fetchone():
                    db.execute("DELETE FROM col_dirty WHERE root_key=? AND case_id=?", (rk, case_id))
                    return True
                return False
            row = db.execute("SELECT published FROM dirty WHERE case_id=?", (case_id,)).fetchone()
            if row is not None and row[0] == 0 and not db.execute("SELECT 1 FROM cases WHERE case_id=?", (case_id,)).fetchone():
                db.execute("DELETE FROM dirty WHERE case_id=?", (case_id,))
                return True
            return False

    # LLM: 只选固定一页已知 ID；调用方在原 case 锁内重读，不用目录发现恢复 pending。
    # 函数用途: 为生产恢复返回一页未结 case。
    def dirty_cases(self):
        if self.is_lazy_empty():
            return []
        if self.uses_runtime_db:
            with self._rt_read() as db:
                return [
                    row[0] for row in db.execute(
                        "SELECT case_id FROM col_dirty WHERE root_key=? ORDER BY case_id LIMIT ?",
                        (self._root_key, self.PAGE_SIZE),
                    )
                ]
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT case_id FROM dirty ORDER BY case_id LIMIT ?", (self.PAGE_SIZE,))]

    # LLM: 覆盖观察不枚举目录；耐久 dirty 也是未收敛工作，不能因旧迁移完成而忽略精确恢复通知。
    # 函数用途: 返回迁移/精确修复是否完成及剩余维护工作量。
    def coverage(self):
        if self.is_lazy_empty():
            return {"complete": True, "remaining": 0}
        if self.uses_runtime_db:
            rk = self._root_key
            with self._rt_read() as db:
                comp = db.execute("SELECT value FROM col_meta WHERE root_key=? AND key='cases_complete'", (rk,)).fetchone()
                complete = comp is not None and comp[0] == "1"
                remaining = db.execute("SELECT count(*) FROM col_inventory WHERE root_key=? AND done=0", (rk,)).fetchone()[0]
                remaining += db.execute("SELECT count(*) FROM col_dirty WHERE root_key=?", (rk,)).fetchone()[0]
                return {"complete": complete and remaining == 0, "remaining": remaining}
        with self.connect() as db:
            complete = db.execute("SELECT value FROM meta WHERE key='cases_complete'").fetchone()[0] == "1"
            remaining = db.execute("SELECT count(*) FROM inventory WHERE done=0").fetchone()[0]
            remaining += db.execute("SELECT count(*) FROM dirty").fetchone()[0]
            return {"complete": complete and remaining == 0, "remaining": remaining}

    # LLM: 后台一次发现后使用稳定 SQL seq；包括已知 SQL case，防止缺 canonical 的旧身份被静默丢弃。
    # 函数用途: 建立可重启的 case 库存，每次内存及 SQL 参数为固定页。
    def inventory_batch(self):
        if self.is_lazy_empty():
            return []
        self._note_case_write()
        if self.uses_runtime_db:
            rk = self._root_key
            with self.connect() as db:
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
                                page.append((rk, entry.name[:-5]))
                            if len(page) == self.PAGE_SIZE:
                                with self.connect() as db:
                                    db.executemany("INSERT OR IGNORE INTO col_inventory(root_key, case_id) VALUES (?,?)", page)
                                page.clear()
                except FileNotFoundError:
                    pass
                with self.connect() as db:
                    db.executemany("INSERT OR IGNORE INTO col_inventory(root_key, case_id) VALUES (?,?)", page)
                    db.execute("UPDATE col_meta SET value='1' WHERE root_key=? AND key='inventory_ready'", (rk,))
            with self._rt_read() as db:
                return [
                    (row[0], row[1]) for row in db.execute(
                        "SELECT seq,case_id FROM col_inventory WHERE root_key=? AND done=0 ORDER BY seq LIMIT ?",
                        (rk, self.PAGE_SIZE),
                    )
                ]

        with locked_json_path(self.root / ".history-inventory"):
            with self.connect() as db:
                ready = db.execute("SELECT value FROM meta WHERE key='inventory_ready'").fetchone()[0] == "1"
                if not ready:
                    cursor = db.execute("SELECT case_id FROM cases ORDER BY case_id")
                    for page in iter(lambda: cursor.fetchmany(self.PAGE_SIZE), []):
                        db.executemany("INSERT OR IGNORE INTO inventory(case_id) VALUES (?)", page)
            if not ready:
                page = []
                with os.scandir(self.root / "cases") as entries:
                    for entry in entries:
                        if entry.name.endswith(".json"):
                            page.append((entry.name[:-5],))
                        if len(page) == self.PAGE_SIZE:
                            with self.connect() as db:
                                db.executemany("INSERT OR IGNORE INTO inventory(case_id) VALUES (?)", page)
                            page.clear()
                with self.connect() as db:
                    db.executemany("INSERT OR IGNORE INTO inventory(case_id) VALUES (?)", page)
                    db.execute("UPDATE meta SET value='1' WHERE key='inventory_ready'")
            with self.connect() as db:
                return list(db.execute("SELECT seq,case_id FROM inventory WHERE done=0 ORDER BY seq LIMIT ?", (self.PAGE_SIZE,)))

    # LLM: 只有原文件复核成功的精确 case 才完成；失败库存不跳过，后续维护可在原 seq 重试。
    # 函数用途: 标记一条迁移库存完成并按真实剩余数发布覆盖。
    def complete_inventory(self, seq):
        if self.is_lazy_empty() and seq is None:
            return
        self._note_case_write()
        with self.connect() as db:
            if self.uses_runtime_db:
                rk = self._root_key
                if seq is not None:
                    db.execute("UPDATE col_inventory SET done=1 WHERE root_key=? AND seq=?", (rk, seq))
                remaining = db.execute("SELECT 1 FROM col_inventory WHERE root_key=? AND done=0 LIMIT 1", (rk,)).fetchone()
                ready_row = db.execute("SELECT value FROM col_meta WHERE root_key=? AND key='inventory_ready'", (rk,)).fetchone()
                ready = ready_row is not None and ready_row[0] == "1"
                db.execute(
                    "UPDATE col_meta SET value=? WHERE root_key=? AND key='cases_complete'",
                    (str(int(ready and not remaining)), rk),
                )
                return
            if seq is not None:
                db.execute("UPDATE inventory SET done=1 WHERE seq=?", (seq,))
            remaining = db.execute("SELECT 1 FROM inventory WHERE done=0 LIMIT 1").fetchone()
            ready = db.execute("SELECT value FROM meta WHERE key='inventory_ready'").fetchone()[0] == "1"
            db.execute("UPDATE meta SET value=? WHERE key='cases_complete'", (str(int(ready and not remaining)),))

    # LLM: 一个读事务按精确身份点查；错误查询固定稀疏错误表为外层，不让优化器反向遍历所有 open case。
    # 函数用途: 获取有限目标的待回应请求及覆盖/坏账事实，关闭及已回应历史不进入候选。
    def pending_rows(self, identities, limit):
        if self.is_lazy_empty():
            return [], []
        identities = sorted(identities)
        selected, errors = {}, []
        slots = ",".join("?" for _ in identities)
        if self.uses_runtime_db:
            rk = self._root_key
            with self._rt_read() as db:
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

        with self.connect() as db:
            db.execute("BEGIN")
            for identity in identities:
                sql = ("SELECT p.case_id,p.request_id,c.payload,r.payload,f.signature,p.priority,p.created,p.case_created,p.request_seq "
                       "FROM pending p INDEXED BY pending_target_order JOIN cases c ON c.case_id=p.case_id "
                       "JOIN requests r ON r.case_id=p.case_id AND r.request_id=p.request_id "
                       "LEFT JOIN case_files f ON f.case_id=p.case_id WHERE p.identity=? "
                       "AND NOT EXISTS(SELECT 1 FROM dirty d WHERE d.case_id=p.case_id) "
                       "AND NOT EXISTS(SELECT 1 FROM responses e WHERE e.case_id=p.case_id AND e.request_id=p.request_id "
                       f"AND e.identity IN ({slots})) ORDER BY p.priority,p.created,p.case_created,p.case_id,p.request_seq")
                values = [identity, *identities]
                if limit > 0:
                    sql += " LIMIT ?"
                    values.append(limit)
                cursor = db.execute(sql, values)
                for page in iter(lambda: cursor.fetchmany(self.PAGE_SIZE), []):
                    for row in page:
                        selected[(row[0], row[1])] = row
            if db.execute("SELECT value FROM meta WHERE key='cases_complete'").fetchone()[0] != "1":
                errors.append({"context": "collaboration.pending.index", "error_type": "PartialCoverage", "message": "legacy case migration is partial"})
            dirty = list(db.execute("SELECT case_id FROM dirty ORDER BY case_id LIMIT ?", (self.PAGE_SIZE + 1,)))
            errors.extend({"context": "collaboration.pending.index", "error_type": "PendingCanonicalCommit", "case_id": item[0]} for item in dirty)
            for row in db.execute("SELECT e.payload FROM case_errors e CROSS JOIN cases c ON c.case_id=e.case_id "
                                  "WHERE c.status='open' LIMIT ?", (self.PAGE_SIZE + 1,)):
                errors.extend(json.loads(row[0]))
        rows = sorted(selected.values(), key=lambda row: (row[5], row[6], row[7], row[0], row[8]))
        return (rows if limit <= 0 else rows[:limit]), errors


# LLM: 读写均使用同一稳定序列化，拒绝 NaN 等不能作为稳定能力/路由事实的值。
# 函数用途: 编码私有 SQL 行及指纹，不生成解释性字段。
def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


# LLM: 每次只 stat 精确路径；链接及非普通文件不是健康缺失，缺失用空标记供写者证明首次未发表。
# 函数用途: 生成目录内文件的稳定身份/版本指纹。
def file_signature(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("collaboration source must be a regular single-link file")
    return _encode(_source_version(info))


def _source_version(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _persisted_signature_matches(root, parts, saved, current):
    if saved == current:
        return True
    if not saved or not current:
        return False
    try:
        before, now = json.loads(saved), json.loads(current)
    except ValueError:
        return False
    if (not isinstance(before, list) or len(before) != len(now)
            or any(type(value) is not int for value in before)
            or before[0] == now[0] or before[1:] != now[1:]):
        return False
    # 仅耐久指纹允许设备号重绑定，并在受管父目录内复核刚才采样的文件。
    with ExitStack() as stack:
        if nofollow_fs._supports_dir_fd():
            parent = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
            stack.callback(os.close, parent)
            parent_info = os.fstat(parent)
            leaf = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        else:
            parent = nofollow_fs._portable_directory(root, parts[:-1], create=False)
            parent_info = parent.lstat()
            leaf = (parent / parts[-1]).lstat()
        return (stat.S_ISDIR(parent_info.st_mode) and parent_info.st_dev == now[0]
                and stat.S_ISREG(leaf.st_mode) and leaf.st_nlink == 1 and _source_version(leaf) == now)


# LLM: 旧名册是一个 JSON 对象，不能按行拆或把全文件交 json.load；单值上界与固定读块避免累计整份历史。
# 类用途: 为旧 map 提供保留 JSON 语法错误及重复键顺序的流式读取。
class _MapReader:
    # LLM: 缓冲只保存尚未消费的一个值及下一固定块；不缓存已经提交的旧记录。
    # 函数用途: 初始化流式 JSON 解码器。
    def __init__(self, stream, max_chars):
        self.stream, self.max_chars = stream, max_chars
        self.buffer, self.eof = "", False
        self.decoder = json.JSONDecoder()

    # LLM: 只在当前值未完整时继续固定块读取；EOF 是来源事实，不按空数据猜测成功。
    # 函数用途: 补充一个源块。
    def _read(self):
        chunk = self.stream.read(65536)
        self.eof = not chunk
        self.buffer += chunk

    # LLM: 大片空白逐块消费，不使空白前缀累积成整份文件。
    # 函数用途: 返回下一个 JSON 符号或显式 EOF。
    def peek(self):
        self.buffer = self.buffer.lstrip()
        while not self.buffer and not self.eof:
            self._read()
            self.buffer = self.buffer.lstrip()
        return self.buffer[:1]

    # LLM: 严格匹配对象分隔符，不接受逗号缺失、尾逗号或把截断来源当作完整对象。
    # 函数用途: 消费一个预期符号。
    def expect(self, symbol):
        if self.peek() != symbol:
            raise ValueError("invalid legacy capability roster object syntax")
        self.buffer = self.buffer[1:]

    # LLM: 数字恰好结束在读块边界也需读下一块确认；错误和超大单值显式返回，不静默跳行。
    # 函数用途: 解码一个有界 JSON 值。
    # LLM: raw_decode 可只识别数字前缀；必须看到完整 token 的分隔符或 EOF 才提交消费位置。
    # 函数用途: 跨固定读取块完整解出一个旧 JSON 值。
    def value(self):
        self.peek()
        while True:
            if len(self.buffer) > self.max_chars:
                raise ValueError("legacy capability roster item exceeds bounded migration limit")
            try:
                value, end = self.decoder.raw_decode(self.buffer)
            except json.JSONDecodeError:
                if self.eof:
                    raise
                self._read()
                continue
            if end == len(self.buffer) and not self.eof:
                self._read()
                continue
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and end < len(self.buffer) and self.buffer[end] not in " \t\r\n,}]"):
                if self.eof:
                    raise ValueError("invalid legacy capability roster number token")
                self._read()
                continue
            self.buffer = self.buffer[end:]
            return value


# LLM: 按原 map 顺序产出所有值，调用方按固定页提交且保留源序号；尾部垃圾绝不标记迁移完成。
# 函数用途: 流式迁移旧名册，保留非对象值的原忽略口径及错误边界。
def _legacy_values(stream, max_chars):
    reader = _MapReader(stream, max_chars)
    reader.expect("{")
    if reader.peek() != "}":
        while True:
            if not isinstance(reader.value(), str):
                raise ValueError("legacy capability roster key must be a string")
            reader.expect(":")
            yield reader.value()
            if reader.peek() == "}":
                break
            reader.expect(",")
    reader.expect("}")
    if reader.peek():
        raise ValueError("trailing data in legacy capability roster")
