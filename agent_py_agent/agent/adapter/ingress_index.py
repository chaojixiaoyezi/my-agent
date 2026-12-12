"""入站查找投影；规范 JSON 才是执行、租约与保留期的权威。"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ..gateway_parts.recovery_pending_index import private_projection_connection

logger = logging.getLogger(__name__)
INGRESS_PENDING_AUTH = "pending_auth"
INGRESS_STOP_REPLY_PENDING = "stop_reply_pending"


def ingress_stop_control(content):
    from ..conversation.control_commands import parse_conversation_control

    command = parse_conversation_control(content, allow_scoped_stop=True)
    return command if command is not None and command.kind == "stop" and command.valid else None


def ingress_lane(record) -> tuple[str, bool]:
    urgent = (record.kind == "message" and ingress_stop_control(record.content) is not None
              and record.state not in {INGRESS_STOP_REPLY_PENDING, "placeholder_ready", "completed"})
    scope = json.dumps((record.channel, record.conversation_id or record.user_id, urgent), separators=(',', ':'))
    return scope, urgent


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
                "SELECT ingress_id FROM ingress_lane_heads WHERE urgent = ? AND due_at <= ? "
                "ORDER BY due_at, ingress_id LIMIT ?", (urgent, now, limit))]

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
