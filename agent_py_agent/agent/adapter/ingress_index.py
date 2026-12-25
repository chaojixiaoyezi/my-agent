"""入站查找投影；规范 JSON 才是执行、租约与保留期的权威。"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from ..gateway_parts.recovery_pending_index import private_projection_connection
from ..io.projection_read_error import ProjectionReadUnavailableError

logger = logging.getLogger(__name__)
INGRESS_PENDING_AUTH = "pending_auth"
INGRESS_STOP_REPLY_PENDING = "stop_reply_pending"


def ingress_stop_control(content):
    from ..conversation.control_commands import parse_conversation_control

    command = parse_conversation_control(content, allow_scoped_stop=True)
    return command if command is not None and command.kind == "stop" and command.valid else None


def ingress_lane(record) -> tuple[str, bool]:
    # 命令已经办完，只差把回话送出去：自己一条车道，送不出去也不挡同会话后面的消息。
    if record.state == INGRESS_STOP_REPLY_PENDING:
        return json.dumps((record.channel, record.conversation_id or record.user_id, record.ingress_id, False),
                          separators=(',', ':')), False
    urgent = (record.kind == "message" and ingress_stop_control(record.content) is not None
              and record.state not in {"placeholder_ready", "completed"})
    scope = json.dumps((record.channel, record.conversation_id or record.user_id, urgent), separators=(',', ':'))
    return scope, urgent


# 函数用途: 同一个会话的停止车道叫什么；普通车道的名字以 false 收尾，停止车道以 true 收尾。
def stop_lane_of(scope: str) -> str:
    return scope.removesuffix("false]") + "true]"


# LLM: 停止和普通消息走两条车道，停止才不用排在一堆消息后面。但先发的停止要是还没交出去（网关刚重启、正在退避），
#   后发的新问题就不能抢先：抢先了，那个停止到的时候会把新问题一起停掉。
# 函数用途: 队头查询里多加的一条：同会话还有更早的停止没交出去时，普通消息先等着。
def _after_earlier_stop(heads: str, lanes: str) -> str:
    return (f"AND (h.urgent OR NOT EXISTS (SELECT 1 FROM {heads} s JOIN {lanes} sl ON sl.ingress_id = s.ingress_id "
            f"JOIN {lanes} l ON l.ingress_id = h.ingress_id "
            "WHERE s.scope = substr(h.scope, 1, length(h.scope) - length('false]')) || 'true]' "
            "AND (sl.created_at, sl.ingress_id) < (l.created_at, l.ingress_id))) ")


def ingress_due_at(record) -> float:
    return max(record.created_at, record.updated_at, record.next_attempt_at,
               record.claim_expires_at if record.claim_owner else 0.0)


class IngressAuthCoverageError(RuntimeError):
    pass


# LLM: 每个 spool 独立建库，不缓存正文或长期持有 SQLite 连接。
# 类用途: 管理有界候选查询、写前责任标记和可重放的维护位置。
class IngressIndex:
    # LLM: 首次安装沿用调用方的legacy判断，旧文件由维护批次逐步发现。
    # 函数用途: 创建私有 SQLite 投影及部分索引。
    def __init__(self, directory: Path, *, legacy: bool) -> None:
        self.path = directory / "index.sqlite3"
        with self.connect(legacy=legacy) as db:
            self._install(db, legacy=legacy)

    # LLM: 规范入站文件仍负责去重与责任，重装投影只恢复legacy标记供原有界维护重投影。
    # 函数用途: 在当前连接安装原入站DDL及旧源覆盖标记。
    def _install(self, db, *, legacy):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        had_auth_coverage = "meta" in tables and db.execute(
            "SELECT 1 FROM meta WHERE key = 'auth_coverage'",
        ).fetchone() is not None
        db.executescript("""
                CREATE TABLE IF NOT EXISTS ingress (
                    ingress_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                    created_at REAL NOT NULL, due_at REAL NOT NULL, expires_at REAL);
                CREATE INDEX IF NOT EXISTS ingress_pending ON ingress(created_at, ingress_id)
                    WHERE state != 'completed';
                CREATE INDEX IF NOT EXISTS ingress_due ON ingress(due_at, created_at, ingress_id)
                    WHERE state != 'completed';
                CREATE INDEX IF NOT EXISTS ingress_expires ON ingress(expires_at, ingress_id)
                    WHERE state = 'completed';
                CREATE TABLE IF NOT EXISTS ingress_lanes (
                    ingress_id TEXT PRIMARY KEY, scope TEXT NOT NULL, urgent INTEGER NOT NULL,
                    due_at REAL NOT NULL, created_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS ingress_lane_order ON ingress_lanes(scope, created_at, ingress_id);
                CREATE TABLE IF NOT EXISTS ingress_lane_heads (
                    scope TEXT PRIMARY KEY, ingress_id TEXT NOT NULL, urgent INTEGER NOT NULL, due_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS ingress_lane_due ON ingress_lane_heads(urgent, due_at, ingress_id);
                CREATE TABLE IF NOT EXISTS ingress_auth (
                    ingress_id TEXT PRIMARY KEY, channel TEXT NOT NULL, user_id TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS ingress_auth_scope ON ingress_auth(channel, user_id, created_at, ingress_id);
                CREATE INDEX IF NOT EXISTS ingress_auth_age ON ingress_auth(created_at, ingress_id);
                CREATE TABLE IF NOT EXISTS intents (ingress_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quarantine (name TEXT PRIMARY KEY, expires_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS quarantine_expires ON quarantine(expires_at, name);
        """)
        if "ingress_auth" not in tables or not had_auth_coverage:
            try:
                records = (self.path.parent / "records").stat()
                stamp = f"{records.st_dev}:{records.st_ino}:{records.st_mtime_ns}"
            except FileNotFoundError:
                stamp = None
            intact_legacy = stamp is not None and "ingress_auth" not in tables and not had_auth_coverage and db.execute(
                "SELECT value FROM meta WHERE key = 'dir_records'",
            ).fetchone() == (stamp,)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('auth_coverage', ?)",
                       ("0" if legacy and not intact_legacy else "1",))
            if legacy and not intact_legacy:
                db.execute("INSERT OR REPLACE INTO meta VALUES ('cookie_records','')")
                db.execute("INSERT OR REPLACE INTO meta VALUES ('scan_after_records','0')")
        db.execute("INSERT OR IGNORE INTO meta VALUES ('legacy', ?)", ("1" if legacy else "0",))
        correlation_new = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingress_correlation'").fetchone() is None
        # 独立的同库查找投影从空表建索引，避免升级时扫描整张历史 ingress 表。
        db.execute("CREATE TABLE IF NOT EXISTS ingress_correlation (ingress_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, message_ref TEXT NOT NULL, request_id TEXT NOT NULL, request_ref TEXT NOT NULL, target_turn_id TEXT NOT NULL)")
        for name in ('message_ref', 'request_id', 'request_ref'):
            db.execute(f"CREATE INDEX IF NOT EXISTS correlation_{name} ON ingress_correlation({name}, ingress_id)")
        db.execute("INSERT OR IGNORE INTO meta VALUES ('correlation_legacy', ?)", ("1" if legacy else "0",))
        if correlation_new and legacy:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('correlation_legacy','1')")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('cookie_records','')")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('scan_after_records','0')")


    # LLM: 首次传入legacy；缺meta表默认重建回填责任，每连接一次header探针，显式close合同不变。
    # 函数用途: 以耐久事务打开一个短生命周期连接。
    @contextmanager
    def connect(self, *, legacy: bool = True, deadline: float | None = None):
        try:
            with private_projection_connection(self.path, deadline=deadline) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone() is None:
                    self._install(db, legacy=legacy)
                    db.commit()
                    logger.warning("SQLITE_SCHEMA_REINSTALLED store=gateway_ingress path=%s", self.path)
                yield db
        except sqlite3.Error as exc:
            raise OSError(f"ingress index unavailable: {exc}") from exc

    # LLM: 先单独提交责任标记，再允许规范写；异常返回也不表示规范文件未发布。
    # 函数用途: 保存可按规范文件重放的写前 intent。
    def begin(self, ingress_id: str) -> None:
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO intents VALUES (?)", (ingress_id,))

    def reserve_auth(self, record, limits: tuple[int, int]) -> bool:
        per_user, total = limits
        with self.connect() as db:
            if db.execute("SELECT value FROM meta WHERE key = 'auth_coverage'").fetchone() != ("1",):
                raise IngressAuthCoverageError("pending authentication projection is being rebuilt")
            # 预留与 intent 一起提交，崩溃后的修复只能按规范文件确认或释放容量。
            already_reserved = db.execute("SELECT 1 FROM ingress_auth WHERE ingress_id = ?",
                                          (record.ingress_id,)).fetchone()
            if not already_reserved:
                scoped = db.execute("SELECT 1 FROM ingress_auth WHERE channel = ? AND user_id = ? LIMIT 1 OFFSET ?",
                                    (record.channel, record.user_id, per_user - 1)).fetchone()
                full = db.execute("SELECT 1 FROM ingress_auth LIMIT 1 OFFSET ?", (total - 1,)).fetchone()
                if scoped or full:
                    return False
                self._upsert_auth(db, record)
            db.execute("INSERT OR IGNORE INTO intents VALUES (?)", (record.ingress_id,))
            return True

    @staticmethod
    def _upsert_auth(db, record) -> None:
        db.execute("INSERT OR REPLACE INTO ingress_auth VALUES (?, ?, ?, ?)",
                   (record.ingress_id, record.channel, record.user_id, record.created_at))

    def auth_keys(self, channel: str, user_id: str, *, cutoff: float, limit: int) -> list[str]:
        with private_projection_connection(self.path, read_only=True) as db:
            if db.execute("SELECT value FROM meta WHERE key = 'auth_coverage'").fetchone() != ("1",):
                raise IngressAuthCoverageError("pending authentication projection is being rebuilt")
            return [row[0] for row in db.execute(
                "SELECT ingress_id FROM ingress_auth WHERE channel = ? AND user_id = ? AND created_at >= ? "
                "ORDER BY created_at, ingress_id LIMIT ?", (channel, user_id, cutoff, limit),
            )]

    def expired_auth_keys(self, cutoff: float, *, limit: int = 128) -> list[str]:
        with self.connect() as db:
            found = db.execute("SELECT value FROM meta WHERE key = 'auth_expiry_cursor'").fetchone()
            cursor = (float("-inf"), "")
            if found:
                try:
                    value = json.loads(found[0])
                    if (not isinstance(value, list) or len(value) != 2
                            or type(value[0]) not in (int, float) or not math.isfinite(value[0])
                            or not isinstance(value[1], str) or re.fullmatch(r"[0-9a-f]{64}", value[1]) is None):
                        raise ValueError("invalid pending authentication expiry cursor")
                    cursor = tuple(value)
                except (ValueError, TypeError, OverflowError, RecursionError):
                    logger.warning("reset malformed ingress auth expiry cursor path=%s", self.path)
            rows = db.execute(
                "SELECT created_at, ingress_id FROM ingress_auth WHERE (created_at, ingress_id) > (?, ?) "
                "AND created_at < ? ORDER BY created_at, ingress_id LIMIT ?", (*cursor, cutoff, limit),
            ).fetchall()
            # 不可读的原件保留以便修复，下一批仍能清理其后的记录。
            if rows:
                db.execute("INSERT OR REPLACE INTO meta VALUES ('auth_expiry_cursor', ?)", (json.dumps(rows[-1]),))
            elif found:
                db.execute("DELETE FROM meta WHERE key = 'auth_expiry_cursor'")
            return [row[1] for row in rows]

    def auth_users(self, channel: str, *, limit: int) -> list[str]:
        key = f"auth_cursor:{channel}"
        with self.connect() as db:
            if db.execute("SELECT value FROM meta WHERE key = 'auth_coverage'").fetchone() != ("1",):
                return []
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            cursor = row[0] if row else ""
            users = [item[0] for item in db.execute(
                "SELECT DISTINCT user_id FROM ingress_auth WHERE channel = ? AND user_id > ? "
                "ORDER BY user_id LIMIT ?", (channel, cursor, limit),
            )]
            next_cursor = users[-1] if len(users) == limit else ""
            if next_cursor != cursor:
                db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, next_cursor))
        return users

    def auth_projection_needs_sync(
        self, ingress_id: str, *, awaiting_auth: bool, deadline: float | None = None,
    ) -> bool:
        with private_projection_connection(self.path, read_only=True, deadline=deadline) as db:
            indexed, has_intent = db.execute(
                "SELECT EXISTS(SELECT 1 FROM ingress_auth WHERE ingress_id = ?), "
                "EXISTS(SELECT 1 FROM intents WHERE ingress_id = ?)", (ingress_id, ingress_id),
            ).fetchone()
            return (awaiting_auth and (not indexed or has_intent)) or (indexed and has_intent)

    def settle(
        self, ingress_id: str, record, *, unreadable: bool = False, check: bool = False, deadline: float | None = None,
    ) -> None:
        awaiting_auth = record is not None and record.state == INGRESS_PENDING_AUTH
        auth = (record.channel, record.user_id, record.created_at) if awaiting_auth else None
        ingress = correlation = lane = None
        if record is not None and not awaiting_auth:
            due = max(record.created_at, record.next_attempt_at, record.claim_expires_at if record.claim_owner else 0.0)
            expires = record.updated_at + 7 * 24 * 60 * 60 if record.state == "completed" else None
            ingress = (record.state, record.created_at, due, expires)
            if not record.auth_expired:
                from .protocol import provider_message_reference

                submission = record.submission or {}
                request_id = str(submission.get("request_id") or "")
                correlation = (record.owner_id, provider_message_reference(record.provider_message_id),
                               request_id, provider_message_reference(request_id),
                               str(submission.get("target_turn_id") or ""))
            if record.state != "completed":
                scope, urgent = ingress_lane(record)
                lane = (scope, urgent, ingress_due_at(record), record.created_at)

        # 调用方持有规范路径锁。核对与修复在同一索引连接上，避免读写之间发布旧投影。
        with self.connect(deadline=deadline) as db:
            old_lane = db.execute("SELECT scope, urgent, due_at, created_at FROM ingress_lanes WHERE ingress_id = ?",
                                  (ingress_id,)).fetchone()
            scopes = {row[0] for row in (old_lane, lane) if row is not None}
            if check:
                current = (
                    db.execute("SELECT state, created_at, due_at, expires_at FROM ingress WHERE ingress_id = ?",
                               (ingress_id,)).fetchone(),
                    db.execute("SELECT owner_id, message_ref, request_id, request_ref, target_turn_id "
                               "FROM ingress_correlation WHERE ingress_id = ?", (ingress_id,)).fetchone(),
                    db.execute("SELECT channel, user_id, created_at FROM ingress_auth WHERE ingress_id = ?",
                               (ingress_id,)).fetchone(),
                    db.execute("SELECT 1 FROM intents WHERE ingress_id = ?", (ingress_id,)).fetchone(),
                )
                expected = (ingress, correlation, current[2] if unreadable else auth, (1,) if unreadable else None)
                if current == expected and old_lane == lane and all(
                    db.execute("SELECT scope, ingress_id, urgent, due_at FROM ingress_lane_heads WHERE scope = ?",
                               (scope,)).fetchone() == self._lane_head(db, scope)
                    for scope in scopes
                ):
                    return
            if not unreadable:
                if auth is None:
                    db.execute("DELETE FROM ingress_auth WHERE ingress_id = ?", (ingress_id,))
                else:
                    self._upsert_auth(db, record)
            if ingress is None:
                db.execute("DELETE FROM ingress WHERE ingress_id = ?", (ingress_id,))
            else:
                db.execute(
                    "INSERT INTO ingress(ingress_id,state,created_at,due_at,expires_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(ingress_id) DO UPDATE SET state=excluded.state, created_at=excluded.created_at, "
                    "due_at=excluded.due_at, expires_at=excluded.expires_at", (ingress_id, *ingress),
                )
            if correlation is None:
                db.execute("DELETE FROM ingress_correlation WHERE ingress_id = ?", (ingress_id,))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO ingress_correlation"
                    "(ingress_id,owner_id,message_ref,request_id,request_ref,target_turn_id) VALUES (?,?,?,?,?,?)",
                    (ingress_id, *correlation),
                )
            if lane is None:
                db.execute("DELETE FROM ingress_lanes WHERE ingress_id = ?", (ingress_id,))
            else:
                db.execute("INSERT OR REPLACE INTO ingress_lanes VALUES (?, ?, ?, ?, ?)", (ingress_id, *lane))
            for scope in scopes:
                head = self._lane_head(db, scope)
                if head is None:
                    db.execute("DELETE FROM ingress_lane_heads WHERE scope = ?", (scope,))
                else:
                    db.execute("INSERT OR REPLACE INTO ingress_lane_heads VALUES (?, ?, ?, ?)", head)
            if unreadable:
                db.execute("INSERT OR IGNORE INTO intents VALUES (?)", (ingress_id,))
            else:
                db.execute("DELETE FROM intents WHERE ingress_id = ?", (ingress_id,))

    @staticmethod
    def _lane_head(db, scope: str):
        return db.execute("SELECT scope, ingress_id, urgent, due_at FROM ingress_lanes WHERE scope = ? "
                          "ORDER BY created_at, ingress_id LIMIT 1", (scope,)).fetchone()

    def lane_heads(self, *, now: float, urgent: bool, limit: int) -> list[str]:
        with private_projection_connection(self.path, read_only=True) as db:
            return [row[0] for row in db.execute(
                "SELECT h.ingress_id FROM ingress_lane_heads h WHERE h.urgent = ? AND h.due_at <= ? "
                + _after_earlier_stop("ingress_lane_heads", "ingress_lanes")
                + "ORDER BY h.due_at, h.ingress_id LIMIT ?", (urgent, now, limit))]

    # LLM: 三个查询均使用部分索引，不能在 Python 中筛选全部完成历史。
    # 函数用途: 取至多一批活跃、到期或终态过期候选。
    @staticmethod
    def pending_keys(path: Path, *, limit: int, after: tuple[float, str] | None) -> list[tuple[float, str]]:
        if not path.exists():
            return []
        cursor = after or (float('-inf'), '')
        with private_projection_connection(path, read_only=True) as db:
            return db.execute(
                "SELECT created_at, ingress_id FROM ingress WHERE state != 'completed' AND (created_at, ingress_id) > (?, ?) "
                "ORDER BY created_at, ingress_id LIMIT ?", (*cursor, limit)).fetchall()

    def candidates(self, kind: str, *, now: float = 0.0, limit: int = 128) -> list[str]:
        queries = {
            "pending": ("SELECT ingress_id FROM ingress WHERE state != 'completed' "
                        "ORDER BY created_at, ingress_id LIMIT ?", (limit,)),
            "due": ("SELECT ingress_id FROM ingress WHERE state != 'completed' AND due_at <= ? "
                    "ORDER BY due_at, created_at, ingress_id LIMIT ?", (now, limit)),
            "expires": ("SELECT ingress_id FROM ingress WHERE state = 'completed' AND expires_at < ? "
                        "ORDER BY expires_at, ingress_id LIMIT ?", (now, limit)),
        }
        sql, args = queries[kind]
        with self.connect() as db:
            return [row[0] for row in db.execute(sql, args)]

    def audit_ids(
        self, *, intents: bool = False, auth: bool = False, after: str = "", limit: int = 128,
        deadline: float | None = None,
    ) -> list[str]:
        table = "intents" if intents else ("ingress_auth" if auth else "ingress")
        with self.connect(deadline=deadline) as db:
            return [row[0] for row in db.execute(
                f"SELECT ingress_id FROM {table} WHERE ingress_id > ? ORDER BY ingress_id LIMIT ?",
                (after, limit),
            )]

    def confirmed_terminal_ids(self, ids: list[str], *, deadline: float | None = None) -> set[str]:
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        with private_projection_connection(self.path, read_only=True, deadline=deadline) as db:
            return {row[0] for row in db.execute(
                f"SELECT ingress_id FROM ingress WHERE ingress_id IN ({placeholders}) "
                "AND state = 'completed' AND expires_at IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM intents WHERE intents.ingress_id = ingress.ingress_id) "
                "AND NOT EXISTS (SELECT 1 FROM ingress_lanes WHERE ingress_lanes.ingress_id = ingress.ingress_id) "
                "AND NOT EXISTS (SELECT 1 FROM ingress_auth WHERE ingress_auth.ingress_id = ingress.ingress_id)", ids,
            )}

    def unprojected_ids(self, ids: list[str], *, deadline: float) -> list[str]:
        if not ids:
            return []
        values = ",".join("(?)" for _ in ids)
        with private_projection_connection(self.path, read_only=True, deadline=deadline) as db:
            return [row[0] for row in db.execute(
                f"WITH page(ingress_id) AS (VALUES {values}) SELECT ingress_id FROM page "
                "WHERE NOT EXISTS (SELECT 1 FROM ingress WHERE ingress.ingress_id = page.ingress_id) "
                "AND NOT EXISTS (SELECT 1 FROM ingress_auth WHERE ingress_auth.ingress_id = page.ingress_id) "
                "AND NOT EXISTS (SELECT 1 FROM intents WHERE intents.ingress_id = page.ingress_id)", ids,
            )]

    # LLM: 元数据仅保存维护位置，不作为消息执行许可。
    # 函数用途: 读取一个持久维护标记。
    def get(self, key: str, default: str = "") -> str:
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row else default

    # LLM: 不批量重写旧表，单个标记独立提交。
    # 函数用途: 更新一个持久维护标记。
    def set(self, key: str, value: str) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # LLM: 隔离证据没有执行责任，但仍按真实写入时间保留七天。
    # 函数用途: 登记或刷新一条隔离证据的过期位置。
    def quarantine_put(self, name: str, expires_at: float) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO quarantine VALUES (?, ?)", (name, expires_at))

    # LLM: 隔离清理同样只领取固定批次。
    # 函数用途: 取得已过保留期的隔离文件名。
    def quarantine_expired(self, now: float) -> list[str]:
        with self.connect() as db:
            return [r[0] for r in db.execute("SELECT name FROM quarantine WHERE expires_at < ? "
                "ORDER BY expires_at, name LIMIT 128", (now,))]

    # LLM: 删除后只确认对应投影，不影响其它证据。
    # 函数用途: 移除已清理的隔离文件索引。
    def quarantine_drop(self, name: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM quarantine WHERE name = ?", (name,))


# measured: 2026-12-23 通道入站去重与隔离清理保留 7 天，与 _TERMINAL_RETENTION_SECONDS 对齐
_KEPT_INGRESS_RETENTION_SECONDS = 7 * 24 * 60 * 60
_KEPT_INGRESS_RECORD_FAMILY = "gateway_channel_ingress_record"
_KEPT_INGRESS_QUARANTINE_FAMILY = "gateway_channel_ingress_quarantine"
_LAST_GW_DB_IDENTITY: dict[str, tuple[int, int]] = {}
_CLOSE_HOOK_REGISTERED = False

# LLM: 一条飞书消息要写好几笔，每多一棵树就多写一页：主键就是表本身，不另带一棵；state 只分“没办完 / completed”，
#   中间走到哪一步看原件，步骤变了就不必动按它筛的索引；还没有请求号的行，请求号留空，不进那条索引。
_GW_INGRESS_DDL = (
    """CREATE TABLE IF NOT EXISTS gw_ingress_entries (
        ingress_id TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        due_at REAL NOT NULL,
        expires_at REAL
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_pending
        ON gw_ingress_entries(created_at, ingress_id) WHERE state != 'completed'""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_due
        ON gw_ingress_entries(due_at, created_at, ingress_id) WHERE state != 'completed'""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_expires
        ON gw_ingress_entries(expires_at, ingress_id) WHERE state = 'completed'""",
    """CREATE TABLE IF NOT EXISTS gw_ingress_lanes (
        ingress_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        urgent INTEGER NOT NULL,
        due_at REAL NOT NULL,
        created_at REAL NOT NULL
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_lane_order
        ON gw_ingress_lanes(scope, created_at, ingress_id)""",
    """CREATE TABLE IF NOT EXISTS gw_ingress_lane_heads (
        scope TEXT PRIMARY KEY,
        ingress_id TEXT NOT NULL,
        urgent INTEGER NOT NULL,
        due_at REAL NOT NULL
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_lane_due
        ON gw_ingress_lane_heads(urgent, due_at, ingress_id)""",
    """CREATE TABLE IF NOT EXISTS gw_ingress_auth (
        ingress_id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        user_id TEXT NOT NULL,
        created_at REAL NOT NULL
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_auth_scope
        ON gw_ingress_auth(channel, user_id, created_at, ingress_id)""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_auth_age
        ON gw_ingress_auth(created_at, ingress_id)""",
    """CREATE TABLE IF NOT EXISTS gw_ingress_correlation (
        ingress_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        message_ref TEXT NOT NULL,
        request_id TEXT,
        request_ref TEXT,
        target_turn_id TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_corr_message_ref
        ON gw_ingress_correlation(message_ref, ingress_id)""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_corr_request_ref
        ON gw_ingress_correlation(request_ref, ingress_id) WHERE request_ref IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS gw_ingress_quarantine (
        name TEXT PRIMARY KEY,
        expires_at REAL NOT NULL
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS idx_gw_ingress_quarantine_expires
        ON gw_ingress_quarantine(expires_at, name)""",
    """CREATE TABLE IF NOT EXISTS gw_ingress_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    ) WITHOUT ROWID""",
)
# 定位表各列的名字，头一个是主键；写入值按这里的先后给。
_INDEX_COLUMNS = {
    "gw_ingress_entries": ("ingress_id", "state", "created_at", "due_at", "expires_at"),
    "gw_ingress_lanes": ("ingress_id", "scope", "urgent", "due_at", "created_at"),
    "gw_ingress_lane_heads": ("scope", "ingress_id", "urgent", "due_at"),
    "gw_ingress_auth": ("ingress_id", "channel", "user_id", "created_at"),
    "gw_ingress_correlation": ("ingress_id", "owner_id", "message_ref", "request_id", "request_ref", "target_turn_id"),
    "ch_delivery_pending": ("key", "stable_id", "created_at", "due_at", "watch_kind", "request_id"),
}


# LLM: 整行重写会把这一行的每条索引都删掉再插一遍，值没变也照写；这里先看一眼，只把变了的几列写进去，没动到的索引就不动。
# 函数用途: 让定位表里的这一行变成给定的样子（None 表示不该有这一行）；已经是了就一个字也不写。
def settle_index_row(conn: sqlite3.Connection, table: str, key: str, values: tuple | None) -> None:
    key_column, *columns = _INDEX_COLUMNS[table]
    stored = conn.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {key_column}=?", (key,)).fetchone()
    if values is None:
        if stored is not None:
            conn.execute(f"DELETE FROM {table} WHERE {key_column}=?", (key,))
        return
    if stored is None:
        conn.execute(f"INSERT INTO {table}({key_column},{','.join(columns)}) VALUES (?{',?' * len(columns)})", (key, *values))
        return
    changed = [(column, new) for column, old, new in zip(columns, stored, values, strict=True) if old != new]
    if changed:
        conn.execute(f"UPDATE {table} SET {','.join(column + '=?' for column, _new in changed)} WHERE {key_column}=?",
                     (*(new for _column, new in changed), key))


def _on_kept_close(root: Path | None) -> None:
    if root is None:
        _LAST_GW_DB_IDENTITY.clear()
        return
    from ..user_space import kept_files

    db_key = str(kept_files.db_path_for_root(root, "gateway"))
    _LAST_GW_DB_IDENTITY.pop(db_key, None)


def _ensure_close_hook() -> None:
    global _CLOSE_HOOK_REGISTERED
    if not _CLOSE_HOOK_REGISTERED:
        from ..user_space import kept_files

        kept_files.register_close_hook(_on_kept_close)
        _CLOSE_HOOK_REGISTERED = True


def refresh_gateway_kept_db_identity(gw_root: Path) -> tuple[int, int] | None:
    """一次 stat 核验 gateway_state.sqlite3 的 (dev, ino)；库文件被替换时立即作废本进程旧连接与启用缓存。"""
    from ..user_space import kept_files

    _ensure_close_hook()
    db_path = kept_files.db_path_for_root(gw_root, "gateway")
    db_key = str(db_path)
    if kept_files._LOCAL.txn_depth.get(db_key, 0) > 0:
        return _LAST_GW_DB_IDENTITY.get(db_key)
    try:
        info = os.stat(db_path)
        cur_id: tuple[int, int] | None = (info.st_dev, info.st_ino)
    except FileNotFoundError:  # absent: gateway_state.sqlite3 has not been created yet or was removed
        cur_id = None
    prev_id = _LAST_GW_DB_IDENTITY.get(db_key)
    if prev_id is not None and cur_id != prev_id:
        kept_files.close_connections(gw_root, scope="gateway")
    if cur_id is not None:
        _LAST_GW_DB_IDENTITY[db_key] = cur_id
    else:
        _LAST_GW_DB_IDENTITY.pop(db_key, None)
    return cur_id


# LLM: 升级后网关和飞书转接进程同时启动，另一个可能刚搬完并删掉这个小库；文件不在就是没有要搬的，不算出错。
# 函数用途: 只读打开退役的小库；文件已经没有时返回 None。
def open_retired_sqlite(db_file: Path) -> sqlite3.Connection | None:
    try:
        return sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.OperationalError:
        if os.path.lexists(db_file):
            raise
        return None  # absent: the other process has already moved and removed it


class RetainedLegacyProjection(ValueError):
    """原始投影含有与目标不同的独立事实，事务回滚，旧库不退役。"""

    def __init__(self, reason: str, count: int) -> None:
        self.reason, self.count = reason, count
        super().__init__(f"{reason}: retained {count} legacy value(s)")


def projection_pages(directory, *, limit):
    from ..user_space import kept_files

    after = ""
    while True:
        names, after, complete = kept_files.listing_page(directory, after=after, limit=limit)
        if names:
            yield names
        if complete:
            return


@contextmanager
def projection_batch(root, scope, source_token, expected, *, durable=False):
    from ..user_space import kept_files

    with kept_files.transaction(root, scope=scope, durable=durable) as conn:
        if source_token(conn) != expected:
            raise ProjectionReadUnavailableError("projection source changed before batch publication",
                                                 reason="source_changed", retryable=True)
        yield conn


def adopt_projection(root, scope, name, path, install, source_token, expected, publish=None, *, tables):
    """首装的最后一批与接管同一提交；没有旧投影可接时只发布本次核完的代数。"""
    from ..user_space import kept_files

    installed = False

    def install_checked(conn, first, older):
        nonlocal installed
        if source_token(conn) != expected:
            raise ProjectionReadUnavailableError("projection source changed before adoption",
                                                 reason="source_changed", retryable=True)
        install(conn, first, older)
        if publish is not None:
            publish(conn)
        installed = True

    kept_files.adopt_tables(root, name, scope=scope, for_write=True, found=path.exists, install=install_checked, tables=tables)
    if publish is not None and not installed:
        with projection_batch(root, scope, source_token, expected, durable=True) as conn:
            publish(conn)


def stale_projection_pages(root, scope, query, params, *, limit):
    """只分页返回已经没有原件的索引键，不触碰 kept_files 原件。"""
    from ..user_space import kept_files

    after = ""
    while True:
        with kept_files.read_connection(root, scope=scope) as conn:
            rows = [str(row[0]) for row in conn.execute(query, (after, *params, limit))]
        if not rows:
            return
        yield rows
        after = rows[-1]
        if len(rows) < limit:
            return


def resolve_kept_ingress_root(spool_root: Path | None, *, create: bool = True) -> tuple[Path, bool] | None:
    """判断入站 spool 是否归 gateway_state.sqlite3 保管，返回 (gw_root, initialized) 或 None。

    库文件是不是被换掉了不在这里看：接下来每次拿连接都会核对。"""
    if spool_root is None:
        return None
    from ..user_space import kept_files

    records_dir = spool_root / "ingress" / "records"
    quarantine_dir = spool_root / "ingress" / "quarantine"
    rec_ref = kept_files.resolve_kept_dir_ref(records_dir)
    quar_ref = kept_files.resolve_kept_dir_ref(quarantine_dir)
    if rec_ref is None or quar_ref is None:
        return None
    gw_root = rec_ref.root
    rec_marked = kept_files.is_family_marked(gw_root, rec_ref.family)
    quar_marked = kept_files.is_family_marked(gw_root, quar_ref.family)
    if rec_marked and quar_marked:
        if kept_files.is_writable_process():
            kept_files.active_dir(records_dir)
            kept_files.active_dir(quarantine_dir)
        return gw_root, True
    if not kept_files.is_writable_process():
        if rec_marked or quar_marked:
            return gw_root, True
        return None
    if not create and not rec_marked and not quar_marked and not (spool_root / "ingress").exists():
        return gw_root, False
    kept_files.active_dir(records_dir)
    kept_files.active_dir(quarantine_dir)
    return gw_root, True


class KeptIngressIndex:
    """存入 gateway_state.sqlite3 的入站索引表族，与 kept_files 入站记录行同事务提交。"""

    def __init__(self, gw_root: Path, spool_root: Path) -> None:
        self.gw_root = gw_root
        self.spool_root = spool_root

    @staticmethod
    def _changes_token_in_tx(conn: sqlite3.Connection) -> str:
        rows = dict(
            conn.execute(
                "SELECT family, changes FROM kept_families WHERE family IN (?, ?)",
                (_KEPT_INGRESS_RECORD_FAMILY, _KEPT_INGRESS_QUARANTINE_FAMILY),
            ).fetchall()
        )
        return f"{int(rows.get(_KEPT_INGRESS_RECORD_FAMILY, 0))}:{int(rows.get(_KEPT_INGRESS_QUARANTINE_FAMILY, 0))}"

    @staticmethod
    def _sync_token_in_tx(conn: sqlite3.Connection, family: str) -> None:
        token = KeptIngressIndex._changes_token_in_tx(conn)
        records, quarantine = map(int, token.split(":"))
        previous = (f"{records - 1}:{quarantine}" if family == _KEPT_INGRESS_RECORD_FAMILY
                    else f"{records}:{quarantine - 1}")
        conn.execute("UPDATE gw_ingress_meta SET value=? WHERE key='indexed_changes_v2' AND value IN (?,?)",
                     (token, previous, token))

    # LLM: 改动号和目录写到的号是同一笔提交一起改的，要用一条语句一起看：分两条看，中间别人提交一笔，好好的目录就被当成过期的。
    # 函数用途: 返回记录现在的改动号，和目录写到的改动号（还没建过就是 None）。
    @staticmethod
    def _changes_and_covered(conn: sqlite3.Connection) -> tuple[str, str | None]:
        records, quarantine, covered = conn.execute(
            "SELECT COALESCE((SELECT changes FROM kept_families WHERE family=?),0),"
            "COALESCE((SELECT changes FROM kept_families WHERE family=?),0),"
            "(SELECT value FROM gw_ingress_meta WHERE key='indexed_changes_v2')",
            (_KEPT_INGRESS_RECORD_FAMILY, _KEPT_INGRESS_QUARANTINE_FAMILY)).fetchone()
        return f"{records}:{quarantine}", covered

    @staticmethod
    def current_coverage(conn: sqlite3.Connection) -> bool:
        token, covered = KeptIngressIndex._changes_and_covered(conn)
        return covered == token

    def _adopt_old_index(self, conn, first, older):
        old_path = self.spool_root / "ingress" / "index.sqlite3"
        with older.database(old_path) as old:
            if old is None:
                return
            tables = {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "meta" in tables:
                for key, value in old.execute(
                    "SELECT key,value FROM meta WHERE key='auth_expiry_cursor' OR key LIKE 'auth_cursor:%'"
                ):
                    existing = conn.execute("SELECT value FROM gw_ingress_meta WHERE key=?", (key,)).fetchone()
                    if existing is not None and existing[0] != value:
                        raise RetainedLegacyProjection("ingress_cursor_conflict", 1)
                    conn.execute("INSERT OR IGNORE INTO gw_ingress_meta VALUES (?, ?)", (key, value))
            if "ingress_auth" in tables:
                # 能解码的记录始终用规范记录；只有未解出的键需要原先已占的名额。
                for (marker,) in conn.execute("SELECT key FROM gw_ingress_meta WHERE key GLOB 'unindexed:*'"):
                    key = marker.removeprefix("unindexed:")
                    old_slot = old.execute("SELECT channel,user_id,created_at FROM ingress_auth WHERE ingress_id=?",
                                           (key,)).fetchone()
                    if old_slot is None:
                        continue
                    reserved = conn.execute("SELECT channel,user_id,created_at FROM gw_ingress_auth WHERE ingress_id=?",
                                            (key,)).fetchone()
                    if reserved is not None and tuple(reserved) != tuple(old_slot):
                        raise RetainedLegacyProjection("ingress_reservation_conflict", 1)
                    conn.execute("INSERT OR IGNORE INTO gw_ingress_auth VALUES (?,?,?,?)", (key, *old_slot))
            if "quarantine" in tables:
                for key, expires in old.execute("SELECT name,expires_at FROM quarantine"):
                    current = conn.execute("SELECT q.expires_at,k.mtime_ns FROM gw_ingress_quarantine q "
                                           "JOIN kept_files k ON k.family=? AND k.key=q.name WHERE q.name=?",
                                           (_KEPT_INGRESS_QUARANTINE_FAMILY, key)).fetchone()
                    if current is not None and current[0] != expires:
                        derived = current[1] / 1_000_000_000.0 + _KEPT_INGRESS_RETENTION_SECONDS
                        if not first or current[0] != derived:
                            raise RetainedLegacyProjection("ingress_retention_conflict", 1)
                        conn.execute("UPDATE gw_ingress_quarantine SET expires_at=? WHERE name=?", (expires, key))

    def ensure_ready(self, decode_record) -> None:
        from ..user_space import kept_files

        root = self.gw_root
        adoption = "gateway_channel_ingress_ledger"
        if not kept_files.is_writable_process():
            if not kept_files.peek(root, lambda conn: self._has_table(conn, "gw_ingress_meta") and
                                   self.current_coverage(conn), scope="gateway"):
                raise ProjectionReadUnavailableError("ingress index is not current", reason="projection_incomplete",
                                                     retryable=True)
            return
        if not kept_files.is_name_marked(root, adoption, scope="gateway"):
            with kept_files.transaction(root, scope="gateway", durable=False) as conn:
                for stmt in _GW_INGRESS_DDL:
                    conn.execute(stmt)

        adopt = partial(adopt_projection, root, "gateway", adoption, self.spool_root / "ingress" / "index.sqlite3",
                        self._adopt_old_index, self._changes_token_in_tx, tables=_GW_INGRESS_DDL)
        with kept_files.read_connection(root, scope="gateway") as conn:
            expected, covered = self._changes_and_covered(conn)
        if covered == expected:
            adopt(expected)
            return
        directory = self.spool_root / "ingress"
        for names in projection_pages(directory / "records", limit=128):
            marks = ",".join("?" for _ in names)
            with kept_files.read_connection(root, scope="gateway") as conn:
                records = [(key.removesuffix(".json"), decode_record(bytes(body), key.removesuffix(".json")))
                           for key, body in conn.execute(
                               f"SELECT key,body FROM kept_files WHERE family=? AND key IN ({marks})",
                               (_KEPT_INGRESS_RECORD_FAMILY, *names))]
            with projection_batch(root, "gateway", self._changes_token_in_tx, expected) as conn:
                for key, record in records:
                    if isinstance(record, str):
                        self.settle_in_tx(conn, key, None, unreadable_reason=record, update_token=False)
                    else:
                        self.settle_in_tx(conn, key, record, update_token=False)
        for names in projection_pages(directory / "quarantine", limit=128):
            marks = ",".join("?" for _ in names)
            with projection_batch(root, "gateway", self._changes_token_in_tx, expected) as conn:
                conn.execute("INSERT OR IGNORE INTO gw_ingress_quarantine(name,expires_at) "
                             f"SELECT key,mtime_ns/1000000000.0+? FROM kept_files WHERE family=? AND key IN ({marks})",
                             (_KEPT_INGRESS_RETENTION_SECONDS, _KEPT_INGRESS_QUARANTINE_FAMILY, *names))

        # 清旧的定位行也分批；核对源代数，原件同时有改动就不宣布完整。
        for table in ("gw_ingress_entries", "gw_ingress_correlation", "gw_ingress_lanes", "gw_ingress_auth"):
            query = (f"SELECT ingress_id FROM {table} p WHERE ingress_id>? AND NOT EXISTS "
                     "(SELECT 1 FROM kept_files k WHERE k.family=? AND k.key=p.ingress_id||'.json') "
                     "ORDER BY ingress_id LIMIT ?")
            for keys in stale_projection_pages(root, "gateway", query, (_KEPT_INGRESS_RECORD_FAMILY,), limit=128):
                with projection_batch(root, "gateway", self._changes_token_in_tx, expected) as conn:
                    for key in keys:
                        self.settle_in_tx(conn, key, None, update_token=False)
        for table, col, source_key, family, condition in (
            ("gw_ingress_quarantine", "name", "p.name", _KEPT_INGRESS_QUARANTINE_FAMILY, ""),
            ("gw_ingress_meta", "key", "substr(p.key,11)||'.json'", _KEPT_INGRESS_RECORD_FAMILY,
             "AND p.key GLOB 'unindexed:*'"),
        ):
            query = (f"SELECT {col} FROM {table} p WHERE {col}>? {condition} AND NOT EXISTS "
                     f"(SELECT 1 FROM kept_files k WHERE k.family=? AND k.key={source_key}) ORDER BY {col} LIMIT ?")
            for keys in stale_projection_pages(root, "gateway", query, (family,), limit=128):
                with projection_batch(root, "gateway", self._changes_token_in_tx, expected) as conn:
                    conn.executemany(f"DELETE FROM {table} WHERE {col}=?", ((key,) for key in keys))
        def publish(conn):
            conn.execute("INSERT OR REPLACE INTO gw_ingress_meta VALUES ('auth_coverage','1')")
            conn.execute("INSERT OR REPLACE INTO gw_ingress_meta VALUES ('indexed_changes_v2',?)", (expected,))

        adopt(expected, publish)

    @staticmethod
    def _lane_head_in_tx(conn: sqlite3.Connection, scope: str):
        return conn.execute(
            "SELECT scope, ingress_id, urgent, due_at FROM gw_ingress_lanes WHERE scope = ? "
            "ORDER BY created_at, ingress_id LIMIT 1",
            (scope,),
        ).fetchone()

    def reserve_auth_in_tx(self, conn: sqlite3.Connection, record, limits: tuple[int, int]) -> bool:
        per_user, total = limits
        already = conn.execute("SELECT 1 FROM gw_ingress_auth WHERE ingress_id = ?", (record.ingress_id,)).fetchone()
        if not already:
            scoped = conn.execute(
                "SELECT 1 FROM gw_ingress_auth WHERE channel = ? AND user_id = ? LIMIT 1 OFFSET ?",
                (record.channel, record.user_id, per_user - 1),
            ).fetchone()
            full = conn.execute("SELECT 1 FROM gw_ingress_auth LIMIT 1 OFFSET ?", (total - 1,)).fetchone()
            if scoped or full:
                return False
            settle_index_row(conn, "gw_ingress_auth", record.ingress_id,
                             (record.channel, record.user_id, record.created_at))
        return True

    def settle_in_tx(
        self,
        conn: sqlite3.Connection,
        ingress_id: str,
        record,
        *,
        update_token: bool = True,
        unreadable_reason: str | None = None,
    ) -> None:
        if unreadable_reason is None:
            conn.execute("DELETE FROM gw_ingress_meta WHERE key = ?", ("unindexed:" + ingress_id,))
        else:
            conn.execute("INSERT OR REPLACE INTO gw_ingress_meta VALUES (?,?)", ("unindexed:" + ingress_id, unreadable_reason))
        awaiting_auth = record is not None and record.state == INGRESS_PENDING_AUTH
        auth = (record.channel, record.user_id, record.created_at) if awaiting_auth else None
        ingress = correlation = lane = None
        if record is not None and not awaiting_auth:
            due = max(record.created_at, record.next_attempt_at, record.claim_expires_at if record.claim_owner else 0.0)
            done = record.state == "completed"
            expires = record.updated_at + _KEPT_INGRESS_RETENTION_SECONDS if done else None
            ingress = (record.state if done else "open", record.created_at, due, expires)
            if not record.auth_expired:
                from .protocol import provider_message_reference

                submission = record.submission or {}
                request_id = str(submission.get("request_id") or "")
                correlation = (
                    record.owner_id,
                    provider_message_reference(record.provider_message_id),
                    request_id or None,
                    provider_message_reference(request_id) or None,
                    str(submission.get("target_turn_id") or ""),
                )
            if record.state != "completed":
                scope, urgent = ingress_lane(record)
                lane = (scope, urgent, ingress_due_at(record), record.created_at)

        old_lane = conn.execute(
            "SELECT scope, urgent, due_at, created_at FROM gw_ingress_lanes WHERE ingress_id = ?",
            (ingress_id,),
        ).fetchone()
        scopes = {row[0] for row in (old_lane, lane) if row is not None}
        if auth is not None or unreadable_reason is None:
            settle_index_row(conn, "gw_ingress_auth", ingress_id, auth)
        settle_index_row(conn, "gw_ingress_entries", ingress_id, ingress)
        settle_index_row(conn, "gw_ingress_correlation", ingress_id, correlation)
        settle_index_row(conn, "gw_ingress_lanes", ingress_id, lane)
        for scope in scopes:
            head = self._lane_head_in_tx(conn, scope)
            settle_index_row(conn, "gw_ingress_lane_heads", scope, None if head is None else tuple(head)[1:])
        if update_token:
            self._sync_token_in_tx(conn, _KEPT_INGRESS_RECORD_FAMILY)

    def quarantine_put_in_tx(self, conn: sqlite3.Connection, name: str, expires_at: float, *, update_token=True) -> None:
        conn.execute("INSERT OR REPLACE INTO gw_ingress_quarantine VALUES (?, ?)", (name, expires_at))
        if update_token:
            self._sync_token_in_tx(conn, _KEPT_INGRESS_QUARANTINE_FAMILY)

    def quarantine_drop_in_tx(self, conn: sqlite3.Connection, name: str, *, update_token=True) -> None:
        conn.execute("DELETE FROM gw_ingress_quarantine WHERE name = ?", (name,))
        if update_token:
            self._sync_token_in_tx(conn, _KEPT_INGRESS_QUARANTINE_FAMILY)

    @staticmethod
    def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table_name,),
            ).fetchone()
            is not None
        )

    def auth_keys(self, channel: str, user_id: str, *, cutoff: float, limit: int) -> list[tuple[str, bytes]]:
        from ..user_space import kept_files

        with kept_files._borrow_read_connection(self.gw_root, "gateway") as conn:
            if not self._has_table(conn, "gw_ingress_auth"):
                return []
            rows = conn.execute(
                "SELECT a.ingress_id, k.body FROM gw_ingress_auth a "
                "JOIN kept_files k ON k.family = ? AND k.key = a.ingress_id || '.json' "
                "WHERE a.channel = ? AND a.user_id = ? AND a.created_at >= ? "
                "ORDER BY a.created_at, a.ingress_id LIMIT ?",
                (_KEPT_INGRESS_RECORD_FAMILY, channel, user_id, cutoff, limit),
            ).fetchall()
            return [(str(r[0]), bytes(r[1])) for r in rows]

    def expired_auth_keys(self, cutoff: float, *, limit: int = 128) -> list[str]:
        from ..user_space import kept_files

        with kept_files._borrow_read_connection(self.gw_root, "gateway") as rconn:
            if not self._has_table(rconn, "gw_ingress_auth"):
                return []
            has_expired = rconn.execute(
                "SELECT 1 FROM gw_ingress_auth WHERE created_at < ? LIMIT 1", (cutoff,)
            ).fetchone()
            has_cursor = rconn.execute(
                "SELECT 1 FROM gw_ingress_meta WHERE key = 'auth_expiry_cursor' LIMIT 1"
            ).fetchone()
            if has_expired is None and has_cursor is None:
                return []

        with kept_files.transaction(self.gw_root, scope="gateway", durable=False) as conn:
            found = conn.execute("SELECT value FROM gw_ingress_meta WHERE key = 'auth_expiry_cursor'").fetchone()
            cursor: tuple[float, str] = (float("-inf"), "")
            if found:
                try:
                    value = json.loads(found[0])
                    if (
                        not isinstance(value, list)
                        or len(value) != 2
                        or type(value[0]) not in (int, float)
                        or not math.isfinite(value[0])
                        or not isinstance(value[1], str)
                        or re.fullmatch(r"[0-9a-f]{64}", value[1]) is None
                    ):
                        raise ValueError("invalid pending authentication expiry cursor")
                    cursor = (float(value[0]), str(value[1]))
                except (ValueError, TypeError, OverflowError, RecursionError):  # keep: malformed persisted cursor resets to start of auth table with warning
                    logger.warning("reset malformed gw_ingress auth expiry cursor root=%s", self.gw_root)
            rows = conn.execute(
                "SELECT created_at, ingress_id FROM gw_ingress_auth "
                "WHERE (created_at, ingress_id) > (?, ?) AND created_at < ? "
                "ORDER BY created_at, ingress_id LIMIT ?",
                (*cursor, cutoff, limit),
            ).fetchall()
            if rows:
                conn.execute(
                    "INSERT OR REPLACE INTO gw_ingress_meta VALUES ('auth_expiry_cursor', ?)",
                    (json.dumps(rows[-1]),),
                )
            elif found:
                conn.execute("DELETE FROM gw_ingress_meta WHERE key = 'auth_expiry_cursor'")
            return [str(row[1]) for row in rows]

    def auth_users(self, channel: str, *, limit: int) -> list[str]:
        from ..user_space import kept_files

        key = f"auth_cursor:{channel}"
        with kept_files.read_connection(self.gw_root, scope="gateway") as conn:
            # 每秒问一次，平时没有人在等授权：只读看一眼，不去占整个网关的写锁。
            if (not self._has_table(conn, "gw_ingress_auth")
                    or conn.execute("SELECT 1 FROM gw_ingress_auth WHERE channel = ? LIMIT 1", (channel,)).fetchone() is None):
                return []
        with kept_files.transaction(self.gw_root, scope="gateway", durable=False) as conn:
            for stmt in _GW_INGRESS_DDL:
                conn.execute(stmt)
            row = conn.execute("SELECT value FROM gw_ingress_meta WHERE key = ?", (key,)).fetchone()
            cursor = str(row[0]) if row else ""
            users = [
                str(item[0])
                for item in conn.execute(
                    "SELECT DISTINCT user_id FROM gw_ingress_auth WHERE channel = ? AND user_id > ? "
                    "ORDER BY user_id LIMIT ?",
                    (channel, cursor, limit),
                )
            ]
            next_cursor = users[-1] if len(users) == limit else ""
            if next_cursor != cursor:
                conn.execute("INSERT OR REPLACE INTO gw_ingress_meta VALUES (?, ?)", (key, next_cursor))
            return users

    def lane_head_rows(self, *, now: float, urgent: bool, limit: int) -> list[tuple[str, bytes]]:
        from ..user_space import kept_files

        with kept_files._borrow_read_connection(self.gw_root, "gateway") as conn:
            if not self._has_table(conn, "gw_ingress_lane_heads"):
                return []
            rows = conn.execute(
                "SELECT h.ingress_id, k.body FROM gw_ingress_lane_heads h "
                "JOIN kept_files k ON k.family = ? AND k.key = h.ingress_id || '.json' "
                "WHERE h.urgent = ? AND h.due_at <= ? "
                + _after_earlier_stop("gw_ingress_lane_heads", "gw_ingress_lanes")
                + "ORDER BY h.due_at, h.ingress_id LIMIT ?",
                (_KEPT_INGRESS_RECORD_FAMILY, int(bool(urgent)), now, limit),
            ).fetchall()
            return [(str(r[0]), bytes(r[1])) for r in rows]

    def pending_rows(
        self, *, limit: int, after: tuple[float, str] | None
    ) -> tuple[list[tuple[str, bytes]], tuple[float, str] | None]:
        from ..user_space import kept_files

        cursor = after or (float("-inf"), "")
        with kept_files._borrow_read_connection(self.gw_root, "gateway") as conn:
            if not self._has_table(conn, "gw_ingress_entries"):
                return [], None
            keys = conn.execute(
                "SELECT created_at, ingress_id FROM gw_ingress_entries "
                "WHERE state != 'completed' AND (created_at, ingress_id) > (?, ?) "
                "ORDER BY created_at, ingress_id LIMIT ?",
                (*cursor, limit),
            ).fetchall()
            if not keys:
                return [], None
            file_keys = [f"{row[1]}.json" for row in keys]
            placeholders = ",".join("?" for _ in file_keys)
            bodies = dict(
                conn.execute(
                    f"SELECT key, body FROM kept_files WHERE family = ? AND key IN ({placeholders})",
                    (_KEPT_INGRESS_RECORD_FAMILY, *file_keys),
                ).fetchall()
            )
            items = [
                (str(iid), bytes(bodies[f"{iid}.json"]))
                for _cat, iid in keys
                if f"{iid}.json" in bodies
            ]
            next_after = (float(keys[-1][0]), str(keys[-1][1])) if len(keys) == limit else None
            return items, next_after

    def candidate_rows(self, kind: str, *, now: float = 0.0, limit: int = 128) -> list[tuple[str, bytes]]:
        from ..user_space import kept_files

        queries = {
            "pending": (
                "SELECT e.ingress_id, k.body FROM gw_ingress_entries e "
                "LEFT JOIN kept_files k ON k.family = ? AND k.key = e.ingress_id || '.json' "
                "WHERE e.state != 'completed' ORDER BY e.created_at, e.ingress_id LIMIT ?",
                (_KEPT_INGRESS_RECORD_FAMILY, limit),
            ),
            "due": (
                "SELECT e.ingress_id, k.body FROM gw_ingress_entries e "
                "LEFT JOIN kept_files k ON k.family = ? AND k.key = e.ingress_id || '.json' "
                "WHERE e.state != 'completed' AND e.due_at <= ? "
                "ORDER BY e.due_at, e.created_at, e.ingress_id LIMIT ?",
                (_KEPT_INGRESS_RECORD_FAMILY, now, limit),
            ),
            "expires": (
                "SELECT e.ingress_id, k.body FROM gw_ingress_entries e "
                "LEFT JOIN kept_files k ON k.family = ? AND k.key = e.ingress_id || '.json' "
                "WHERE e.state = 'completed' AND e.expires_at < ? "
                "ORDER BY e.expires_at, e.ingress_id LIMIT ?",
                (_KEPT_INGRESS_RECORD_FAMILY, now, limit),
            ),
        }
        sql, args = queries[kind]
        with kept_files._borrow_read_connection(self.gw_root, "gateway") as conn:
            if not self._has_table(conn, "gw_ingress_entries"):
                return []
            return [(str(r[0]), bytes(r[1]) if r[1] is not None else b"") for r in conn.execute(sql, args).fetchall()]

    # LLM: 沿到点先后的索引翻页，只读还没到点的那一段；到点的、办完的一条也不碰。
    # 函数用途: 从续点往后取一页还没到点的未完成记录。
    def waiting_rows(
        self, *, after: tuple[float, float, str], limit: int = 128,
    ) -> tuple[list[tuple[str, bytes]], tuple[float, float, str] | None]:
        from ..user_space import kept_files

        with kept_files._borrow_read_connection(self.gw_root, "gateway") as conn:
            if not self._has_table(conn, "gw_ingress_entries"):
                return [], None
            rows = conn.execute(
                "SELECT e.due_at, e.created_at, e.ingress_id, k.body FROM gw_ingress_entries e "
                "LEFT JOIN kept_files k ON k.family = ? AND k.key = e.ingress_id || '.json' "
                "WHERE e.state != 'completed' AND (e.due_at, e.created_at, e.ingress_id) > (?, ?, ?) "
                "ORDER BY e.due_at, e.created_at, e.ingress_id LIMIT ?",
                (_KEPT_INGRESS_RECORD_FAMILY, *after, limit),
            ).fetchall()
        return ([(str(row[2]), bytes(row[3])) for row in rows if row[3] is not None],
                (float(rows[-1][0]), float(rows[-1][1]), str(rows[-1][2])) if len(rows) == limit else None)

    def quarantine_expired(self, now: float) -> list[str]:
        from ..user_space import kept_files

        with kept_files._borrow_read_connection(self.gw_root, "gateway") as conn:
            if not self._has_table(conn, "gw_ingress_quarantine"):
                return []
            return [
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM gw_ingress_quarantine WHERE expires_at < ? ORDER BY expires_at, name LIMIT 128",
                    (now,),
                ).fetchall()
            ]

