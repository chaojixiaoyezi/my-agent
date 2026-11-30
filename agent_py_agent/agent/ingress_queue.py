"""持久化入站队列(Tier 1.2 企业规模化):IM(飞书等)webhook 永不被 LLM 拖死 + 跨实例 exactly-once。

持久入站队列：支持多实例、租约、墓碑与通道公平调度。
**自建**(用 DB 原语,不引 Celery/Kafka——它们绑死重运维栈且要再包飞书重投/lane 公平语义):
- 入站 webhook verify→dedup→enqueue→立即 ack;多步 agent loop 在独立 worker 拉取跑,HTTP 不阻塞。
- claim 用 PG ``FOR UPDATE SKIP LOCKED``(任意多 worker 无竞争分发);SQLite 用 ``BEGIN IMMEDIATE`` 写锁串行。
- **墓碑去重**(任意状态都去重,防平台重投重复处理)、**lease 租约**(超时由 recover_stale 退回,防 worker
  崩后消息卡死)、**lane**(同会话串行 / 跨会话并行)、**max_attempts 毒丸保护**、**两级背压**
  (全局 + per-lane → QueueBackpressure → HTTP 429 让平台重投)。

须 ``scale`` extra(SQLAlchemy)。SQLite=本地/开发,PostgreSQL=10k-100k 规模(同代码)。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from threading import local
from typing import Any

from agent_py_agent.agent.storage_backend import StorageBackend

try:
    from sqlalchemy import (
        BigInteger,
        Column,
        Integer,
        MetaData,
        String,
        Table,
        Text,
        and_,
        case,
        cast,
        delete,
        func,
        inspect,
        literal_column,
        select,
        text,
        tuple_,
        update,
    )
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    _PENDING = literal_column("'pending'")
    _CLAIMED = literal_column("'claimed'")
    _FAILED = literal_column("'failed'")
    _TERMINAL = (literal_column("'completed'"), _FAILED)
    _HAS_SQLALCHEMY = True
except ImportError:
    _HAS_SQLALCHEMY = False


class QueueBackpressure(Exception):
    """队列满(全局或 per-lane 超限);上层应转 HTTP 429 让平台重投。"""


class QueueClaimContended(Exception):
    """可领取 lane 正在竞争，本次未提交领取。"""


@dataclass(frozen=True)
class ClaimedMessage:
    id: int
    lane: str
    payload: dict[str, Any]
    claim_token: str
    attempts: int


def _messages_table(meta: Any) -> Any:
    return Table(
        "ingress_messages",
        meta,
        Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True),
        Column("dedup_key", String(200), nullable=False, unique=True),
        Column("lane", String(200), nullable=False),
        Column("release_channel", String(20), nullable=False, server_default="stable"),
        Column("payload", Text, nullable=False),
        Column("status", String(20), nullable=False),  # pending / claimed / completed / failed(=死信)
        Column("attempts", Integer, nullable=False),
        Column("delivery_attempts", Integer, nullable=False, server_default="0"),
        Column("claim_token", String(64), nullable=True),
        Column("lease_until", BigInteger, nullable=True),  # epoch ms
        Column("created_at", BigInteger, nullable=False),  # epoch ms
        Column("next_visible_at", BigInteger, nullable=False, server_default="0"),  # 退避延迟可见:到点才可被领(审计 #17)
        Column("version", BigInteger, nullable=False, server_default="0"),
        Column("finalized_at", BigInteger),
        Column("last_claim_at", BigInteger),
        Column("last_error", Text, nullable=True),  # 末次失败原因(死信排查用)
    )


# 入队重试的基础退避毫秒数；退避按指数增长，基础值决定首退时间。
_BASE_BACKOFF_MS = 1000
# 入队重试的退避毫秒数上限；防止队列堆积时退避无限拉长。
_MAX_BACKOFF_MS = 300_000  # 退避上限 5 分钟
# lane advisory 锁的命名空间(int4 classid):与共享 DB 里别的产品的 advisory 锁隔开,绝不串号互锁。
_LANE_LOCK_NS = 0x6D796167  # "myag"
# 入队请求领取令牌所用互斥锁的命名空间编号。
_CLAIM_TOKEN_LOCK_NS = 0x6D796174  # "myat"


def _backoff_ms(attempts: int) -> int:
    """指数退避(确定性可测):attempts=1→1s, 2→2s, 3→4s…封顶 5min。瞬时失败退避后重投而非永久丢。"""
    exponent_cap = (_MAX_BACKOFF_MS // _BASE_BACKOFF_MS).bit_length()
    return min(_MAX_BACKOFF_MS, _BASE_BACKOFF_MS * (2 ** min(exponent_cap, max(0, attempts - 1))))


def _ensure_queue_columns(backend: StorageBackend) -> None:
    existing = {c["name"] for c in inspect(backend.engine).get_columns("ingress_messages")}
    definitions = {
        "next_visible_at": "BIGINT NOT NULL DEFAULT 0",
        "last_error": "TEXT",
        "release_channel": "VARCHAR(20) NOT NULL DEFAULT 'stable'",
    }
    missing = [(name, definition) for name, definition in definitions.items() if name not in existing]
    if not missing:
        return
    with backend.begin() as conn:
        for name, definition in missing:
            conn.execute(text(f"ALTER TABLE ingress_messages ADD COLUMN {name} {definition}"))


@dataclass(frozen=True)
class QueueConfig:
    global_cap: int = 10000
    lane_cap: int = 50
    max_attempts: int = 5


class IngressQueue:
    def __init__(
        self,
        backend: StorageBackend,
        config: QueueConfig | None = None,
        *,
        release_channel: str = "stable",
    ) -> None:
        if not _HAS_SQLALCHEMY:
            raise RuntimeError("入站队列需 SQLAlchemy:pip install 'my-agent[scale]'")
        self._backend = backend
        self._cfg = config or QueueConfig()
        self._release_channel = str(release_channel or "stable").strip().lower()
        if self._release_channel not in {"stable", "canary"}:
            raise ValueError("release_channel 只允许 stable 或 canary")
        self._claim_cursor = local()
        self._meta = MetaData()
        self._t = _messages_table(self._meta)

    def ensure_schema(self) -> None:
        """本地/测试便利入口；正式 scale Pod 只验版本，DDL 由 migrate_entry 独立执行。"""
        from agent_py_agent.agent.runtime_schema import apply_runtime_migrations

        # local/test 仍允许自修复临时库；生产 scale 路径不会调用本方法。
        self._meta.create_all(self._backend.engine)
        _ensure_queue_columns(self._backend)
        self._ensure_indexes()
        apply_runtime_migrations(self._backend)

    def require_schema_current(self) -> None:
        from agent_py_agent.agent.runtime_schema import require_runtime_schema_current

        require_runtime_schema_current(self._backend)

    def _ensure_indexes(self) -> None:
        """幂等建 claim 复合索引(status, next_visible_at, created_at)。

        claim 热路径按 status='pending' + next_visible_at<=now 过滤再按 created_at 排序;原表除
        dedup_key 外零索引,扫描随表线性退化、PG 上 autovacuum 膨胀(审计 #16)。CREATE INDEX
        IF NOT EXISTS 两端(SQLite/PG)都支持,老客户库再 ensure_schema 也会补上(create_all
        不给已存在表补索引,#10 教训)。"""
        sql = (
            "CREATE INDEX IF NOT EXISTS ix_ingress_status_visible "
            "ON ingress_messages (status, next_visible_at, created_at)"
        )
        with self._backend.begin() as conn:
            conn.execute(text(sql))

    def _clock(self, conn: Any, now_ms: int = 0) -> int:
        if now_ms:
            return now_ms
        if self._backend.is_postgres:
            return int(conn.execute(select(cast(func.extract("epoch", func.clock_timestamp()) * 1000, BigInteger))).scalar_one())
        return _now_ms()

    def _purgeable(self, cutoff: int) -> Any:
        c = self._t.c
        return and_(
            c.status.in_(_TERMINAL),
            c.release_channel == self._release_channel,
            c.finalized_at < cutoff,
            text(
                "NOT EXISTS (SELECT 1 FROM ingress_reply_outbox WHERE message_id = ingress_messages.id "
                "AND (status <> 'confirmed' OR finalized_at IS NULL OR finalized_at >= :cutoff))"
            ).bindparams(cutoff=cutoff),
        )

    def purge_old(self, *, retention_ms: int, now_ms: int = 0, limit: int = 10_000) -> int:
        """按终态时间分批清理墓碑，写入前复核代次与回复引用。"""
        if limit <= 0:
            return 0
        c = self._t.c
        with self._backend.begin() as conn:
            eligible = self._purgeable(self._clock(conn, now_ms) - max(0, retention_ms))
            rows = conn.execute(
                select(c.id, c.version).where(eligible).order_by(c.finalized_at, c.id).limit(min(limit, 10_000))
            ).all()
            if not rows:
                return 0
            fence = tuple_(c.id, c.version).in_([(row.id, row.version) for row in rows])
            if self._backend.is_postgres:
                ids = conn.execute(select(c.id).where(
                    fence, eligible,
                ).order_by(c.id).with_for_update(skip_locked=True)).scalars().all()
                if not ids:
                    return 0
                fence = and_(fence, c.id.in_(ids))
            return int(conn.execute(delete(self._t).where(eligible, fence)).rowcount)

    def oldest_purgeable_age_ms(self, *, retention_ms: int) -> int:
        c = self._t.c
        with self._backend.connect() as conn:
            cutoff = self._clock(conn) - max(0, retention_ms)
            oldest = conn.execute(select(c.finalized_at).where(
                self._purgeable(cutoff),
            ).order_by(c.finalized_at).limit(1)).scalar()
        return cutoff - int(oldest) if oldest is not None else 0

    # --- 入站(webhook 调用,立即返回)---
    def enqueue(self, dedup_key: str, lane: str, payload: dict[str, Any], *, now_ms: int = 0) -> bool:
        """重复事件保留原 ACK；新增事件与两级配额更新同事务提交。"""
        payload_text = json.dumps(payload, ensure_ascii=False)
        insert_row = pg_insert if self._backend.is_postgres else sqlite_insert
        with self._backend.begin() as conn:
            now = self._clock(conn, now_ms)
            new_id = conn.execute(insert_row(self._t).values(
                dedup_key=dedup_key, lane=lane, release_channel=self._release_channel,
                payload=payload_text, status="pending", attempts=0, created_at=now,
            ).on_conflict_do_nothing(index_elements=[self._t.c.dedup_key]).returning(self._t.c.id)).scalar_one_or_none()
            if new_id is None:
                return False
            self._check_backpressure(conn, lane)
        return True

    def has_receipt(self, dedup_key: str) -> bool:
        c = self._t.c
        with self._backend.connect() as conn:
            return conn.execute(select(c.id).where(c.dedup_key == dedup_key)).scalar_one_or_none() is not None

    def _check_backpressure(self, conn: Any, lane: str) -> None:
        # INSERT 的事务投影持有全局配额行的锁，失败时连同消息和计数一起回滚。
        counts = dict(conn.execute(text(
            "SELECT scope, pending + claimed FROM ingress_queue_counts "
            "WHERE (scope = 'global' AND scope_key = '') OR (scope = 'lane' AND scope_key = :lane)"
        ), {"lane": lane}).all())
        total, in_lane = counts["global"], counts["lane"]
        if total > self._cfg.global_cap:
            raise QueueBackpressure(f"全局队列满({total - 1}/{self._cfg.global_cap})")
        if in_lane > self._cfg.lane_cap:
            raise QueueBackpressure(f"lane '{lane}' 满({in_lane - 1}/{self._cfg.lane_cap})")

    # --- worker 拉取 ---
    def claim(
        self, lease_seconds: int = 120, *, now_ms: int = 0, claim_token: str | None = None,
    ) -> ClaimedMessage | None:
        """持久化领取后解码。坏消息在独立事务进入死信，正常 lane 继续。"""
        for _ in range(1 if claim_token else 8):
            token = claim_token or uuid.uuid4().hex
            row, contended = self._claim_row(token, lease_seconds, now_ms, reconcile=claim_token is not None)
            if row is None:
                if contended and claim_token is not None:
                    raise QueueClaimContended("QUEUE_CLAIM_CONTENDED: 当前未领取，请短暂退避后重试")
                return None
            message = self._decode_claim(row, token, now_ms=now_ms)
            if message is not None:
                return message
        return None

    def _lock_claim_token(self, conn: Any, token: str) -> None:
        if self._backend.is_postgres:
            conn.execute(text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:token))"), {
                "namespace": _CLAIM_TOKEN_LOCK_NS, "token": token,
            })

    def _claim_row(self, token: str, lease_seconds: int, now_ms: int, *, reconcile: bool) -> tuple[Any, bool]:
        c = self._t.c
        with self._backend.begin() as conn:
            self._lock_claim_token(conn, token)
            now = self._clock(conn, now_ms)
            if reconcile:
                existing = self._read_claim(conn, token, now)
                if existing is not None:
                    return existing, False
            contended = False
            for lane, cursor in self._candidate_lanes(conn, now):
                contended = True
                self._claim_cursor.position = cursor
                if not self._lock_lane(conn, lane) or self._lane_busy(conn, lane):
                    continue
                lane_head = select(c.id).where(
                    c.status == _PENDING, c.release_channel == self._release_channel,
                    c.next_visible_at <= now, c.lane == lane,
                ).order_by(c.created_at, c.id).limit(1).scalar_subquery()
                stmt = select(c.id, c.lane, c.payload, c.attempts).where(c.id == lane_head)
                if self._backend.is_postgres:
                    stmt = stmt.with_for_update(skip_locked=True)
                row = conn.execute(stmt).first()
                if row is None:
                    continue
                claimed = conn.execute(update(self._t).where(c.id == row.id).values(
                    status="claimed", claim_token=token, lease_until=now + lease_seconds * 1000,
                    attempts=c.attempts + 1, delivery_attempts=c.delivery_attempts + 1,
                    version=c.version + 1, last_claim_at=now,
                ).returning(c.id, c.lane, c.payload, c.attempts)).one()
                self._claim_cursor.position = None
                return claimed, False
        return None, contended

    def reconcile_claim(self, claim_token: str, *, now_ms: int = 0) -> ClaimedMessage | None:
        """等候同 token 的领取事务结束后，再确认当前有效领取。"""
        with self._backend.begin() as conn:
            self._lock_claim_token(conn, claim_token)
            row = self._read_claim(conn, claim_token, self._clock(conn, now_ms))
        return None if row is None else self._decode_claim(row, claim_token, now_ms=now_ms)

    def _read_claim(self, conn: Any, claim_token: str, now: int) -> Any:
        c = self._t.c
        return conn.execute(select(c.id, c.lane, c.payload, c.attempts).where(
            c.claim_token == claim_token, c.status == _CLAIMED,
            c.release_channel == self._release_channel, c.lease_until >= now,
        )).first()

    def _decode_claim(self, row: Any, token: str, *, now_ms: int) -> ClaimedMessage | None:
        try:
            payload = json.loads(row.payload)
        except (ValueError, RecursionError) as exc:
            self.fail(token, retryable=False, error=f"QUEUE_PAYLOAD_INVALID: {type(exc).__name__}", now_ms=now_ms)
            return None
        if not isinstance(payload, dict):
            self.fail(token, retryable=False, error="QUEUE_PAYLOAD_INVALID: expected object", now_ms=now_ms)
            return None
        return ClaimedMessage(int(row.id), str(row.lane), payload, token, int(row.attempts))

    def _lock_lane(self, conn: Any, lane: str) -> bool:
        """PG:非阻塞 advisory xact 锁,序列化"同 lane 并发认领"——SKIP LOCKED 会让两 worker 跳过彼此锁住的行
        各领同 lane 不同行,破坏 lane 串行;此锁堵上这个竞态窗口。锁随事务提交释放,而 claimed 状态同事务
        落库 → 释放即 lane busy,无缝衔接 busy_lanes 排他。命名空间键(_LANE_LOCK_NS)把锁与共享 DB 里别的
        产品的 advisory 锁隔开,绝不互相干扰。SQLite:BEGIN IMMEDIATE 已全序列化 claim,无需。"""
        if not self._backend.is_postgres:
            return True
        locked = conn.execute(
            text("SELECT pg_try_advisory_xact_lock(:ns, hashtext(:lane))"),
            {"ns": _LANE_LOCK_NS, "lane": lane},
        ).scalar()
        return bool(locked)

    def _lane_busy(self, conn: Any, lane: str) -> bool:
        """该 lane 当前是否有在飞(claimed)消息。拿到 lane advisory 锁后做新鲜读,看见已提交的认领,
        堵上"select 时没看见、拿锁后别人已提交"的 MVCC 竞态窗口(与 _lock_lane 合起来才保证 lane 串行)。"""
        return conn.execute(
            select(self._t.c.id).where(and_(self._t.c.lane == lane, self._t.c.status == _CLAIMED)).limit(1)
        ).first() is not None

    def _candidate_lanes(self, conn: Any, now: int) -> Iterator[tuple[str, tuple[int, int]]]:
        c = self._t.c
        lanes: list[str] = []
        after = getattr(self._claim_cursor, "position", None)
        claimed = self._t.alias("claimed")
        stmt = select(c.lane, c.created_at, c.id).where(
            c.status == _PENDING, c.release_channel == self._release_channel, c.next_visible_at <= now,
            ~select(claimed.c.id).where(claimed.c.lane == c.lane, claimed.c.status == _CLAIMED).exists(),
        ).order_by(c.created_at, c.id).limit(1)
        # 竞争窗口耗尽时，下一次从上次位置继续，避免老热 lane 长期占满窗口。
        for _ in range(16 if self._backend.is_postgres else 1):
            candidate = stmt.where(c.lane.notin_(lanes))
            if after is not None:
                row = conn.execute(candidate.where(tuple_(c.created_at, c.id) > after)).first()
                if row is None:
                    after = None
                    row = conn.execute(candidate).first()
            else:
                row = conn.execute(candidate).first()
            if row is None:
                break
            lanes.append(row.lane)
            yield row.lane, (row.created_at, row.id)

    def complete(self, claim_token: str, *, now_ms: int = 0) -> bool:
        c = self._t.c
        with self._backend.begin() as conn:
            now = self._clock(conn, now_ms)
            result = conn.execute(update(self._t).where(
                c.claim_token == claim_token, c.status == _CLAIMED, c.lease_until >= now,
            ).values(
                status="completed", claim_token=None, lease_until=None, finalized_at=now,
                version=c.version + 1,
            ))
        return result.rowcount > 0

    @staticmethod
    def _reconciliation_open(now: Any) -> Any:
        return text(
            "EXISTS (SELECT 1 FROM ingress_reply_outbox WHERE message_id = ingress_messages.id "
            "AND status IN ('unknown', 'retryable_failed') AND reconcile_until > :reconcile_now)"
        ).bindparams(reconcile_now=now)

    def fail(self, claim_token: str, *, retryable: bool = True, error: str = "", now_ms: int = 0) -> bool:
        """仅当前领取代次可退回或进入死信。"""
        c = self._t.c
        with self._backend.begin() as conn:
            now = self._clock(conn, now_ms)
            row = conn.execute(select(c.id, c.attempts, c.version, c.delivery_attempts).where(
                c.claim_token == claim_token, c.status == _CLAIMED, c.lease_until >= now,
            )).first()
            if row is None:
                return False
            retry = retryable and (
                row.delivery_attempts < self._cfg.max_attempts or bool(conn.execute(select(
                    self._reconciliation_open(now),
                ).select_from(self._t).where(c.id == row.id)).scalar_one_or_none())
            )
            result = conn.execute(update(self._t).where(
                c.id == row.id, c.status == _CLAIMED, c.claim_token == claim_token,
                c.attempts == row.attempts, c.delivery_attempts == row.delivery_attempts,
                c.version == row.version, c.lease_until >= now,
            ).values(
                status="pending" if retry else "failed",
                claim_token=None, lease_until=None, version=c.version + 1,
                next_visible_at=now + _backoff_ms(row.delivery_attempts) if retry else 0,
                finalized_at=None if retry else now, last_error=error[:500],
            ))
        return result.rowcount > 0

    def defer_capacity(
        self, claim_token: str, *, not_before_ms: int, reason_code: str = "capacity_wait", now_ms: int = 0,
    ) -> bool:
        """释放未执行副作用的容量暂缓，保留领取代次并归还本次投递尝试。"""
        if type(not_before_ms) is not int or not_before_ms <= 0 or not_before_ms >= 2**63:
            raise ValueError("QUEUE_DEFER_TIMESTAMP_INVALID: not_before_ms 须为正的 64 位 epoch 毫秒，未写入")
        if not isinstance(reason_code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", reason_code):
            raise ValueError("QUEUE_DEFER_REASON_INVALID: reason_code 须为 1~64 个小写字母、数字或下划线，未写入")
        c = self._t.c
        with self._backend.begin() as conn:
            now = self._clock(conn, now_ms)
            result = conn.execute(update(self._t).where(
                c.claim_token == claim_token, c.status == _CLAIMED, c.lease_until >= now,
                c.delivery_attempts > 0,
            ).values(
                status="pending", claim_token=None, lease_until=None,
                next_visible_at=max(now, not_before_ms), version=c.version + 1,
                delivery_attempts=c.delivery_attempts - 1, last_error=f"QUEUE_CAPACITY_DEFERRED: {reason_code}",
            ))
        return result.rowcount > 0

    def requeue_dead(self, *, limit: int = 100) -> int:
        """只重放原来的死信代次，仍遵守全局与 lane 配额。"""
        if limit <= 0:
            return 0
        c = self._t.c
        with self._backend.begin() as conn:
            terminal = c.status == _FAILED
            rows = conn.execute(
                select(c.id, c.version, c.lane).where(terminal).order_by(c.id).limit(min(limit, 1000))
            ).all()
            if not rows:
                return 0
            if self._backend.is_postgres:
                fence = tuple_(c.id, c.version).in_([(row.id, row.version) for row in rows])
                rows = conn.execute(select(c.id, c.version, c.lane).where(
                    terminal, fence,
                ).order_by(c.id).with_for_update(skip_locked=True)).all()
            replayed = 0
            for row in rows:
                try:
                    with conn.begin_nested():
                        result = conn.execute(update(self._t).where(
                            terminal, c.id == row.id, c.version == row.version,
                        ).values(
                            status="pending", attempts=0, delivery_attempts=0, claim_token=None, lease_until=None,
                            next_visible_at=0, last_error=None, finalized_at=None, version=c.version + 1,
                        ))
                        if result.rowcount:
                            self._check_backpressure(conn, row.lane)
                            replayed += 1
                except QueueBackpressure:
                    continue
        return replayed

    def heartbeat(self, claim_token: str, lease_seconds: int = 120, *, now_ms: int = 0) -> bool:
        """续租(多步 LLM turn 超 lease 前调用,防被 recover_stale 误回收重复处理)。"""
        with self._backend.begin() as conn:
            now = self._clock(conn, now_ms)
            result = conn.execute(
                update(self._t)
                .where(and_(self._t.c.claim_token == claim_token, self._t.c.status == _CLAIMED, self._t.c.lease_until >= now))
                .values(lease_until=now + lease_seconds * 1000)
            )
        return result.rowcount > 0

    def recover_stale(self, *, now_ms: int = 0, limit: int = 500) -> int:
        """从最早到期租约开始，异步 reaper 可安全并行分批。"""
        if limit <= 0:
            return 0
        c = self._t.c
        with self._backend.begin() as conn:
            now = self._clock(conn, now_ms)
            expired = and_(c.status == _CLAIMED, c.lease_until < now)
            stmt = select(c.id, c.version).where(expired).order_by(c.lease_until, c.id).limit(min(limit, 5000))
            if self._backend.is_postgres:
                stmt = stmt.with_for_update(skip_locked=True)
            rows = conn.execute(stmt).all()
            if not rows:
                return 0
            terminal = and_(
                c.delivery_attempts >= self._cfg.max_attempts,
                case((self._reconciliation_open(now), False), else_=True),
            )
            result = conn.execute(update(self._t).where(
                expired, tuple_(c.id, c.version).in_([(row.id, row.version) for row in rows]),
            ).values(
                status=case((terminal, "failed"), else_="pending"),
                finalized_at=case((terminal, now), else_=None),
                claim_token=None, lease_until=None, version=c.version + 1,
            ))
        return int(result.rowcount)

    def oldest_expired_age_ms(self) -> int:
        c = self._t.c
        with self._backend.connect() as conn:
            now = self._clock(conn)
            oldest = conn.execute(select(c.lease_until).where(
                c.status == _CLAIMED, c.lease_until < now,
            ).order_by(c.lease_until).limit(1)).scalar()
        return now - int(oldest) if oldest is not None else 0

    def probe(self) -> dict[str, int | None]:
        """读取当前消费通道的活跃计数、可领消息年龄和最近领取。"""
        clock = (
            "CAST(EXTRACT(EPOCH FROM clock_timestamp()) * 1000 AS BIGINT)"
            if self._backend.is_postgres
            else "CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)"
        )
        with self._backend.connect() as conn:
            row = conn.execute(text(f"""
                WITH current_clock(now_ms) AS (SELECT {clock})
                SELECT COALESCE(counts.pending, 0) AS pending, COALESCE(counts.claimed, 0) AS claimed,
                    counts.last_claim_at AS last_claim_at_ms, current_clock.now_ms,
                    (SELECT CASE WHEN q.created_at > q.next_visible_at THEN q.created_at ELSE q.next_visible_at END
                     FROM ingress_messages AS q
                     WHERE q.status = 'pending' AND q.release_channel = :channel
                         AND CASE WHEN q.created_at > q.next_visible_at THEN q.created_at
                             ELSE q.next_visible_at END <= current_clock.now_ms
                         AND NOT EXISTS (SELECT 1 FROM ingress_messages AS busy
                             WHERE busy.lane = q.lane AND busy.status = 'claimed')
                     ORDER BY CASE WHEN q.created_at > q.next_visible_at THEN q.created_at
                         ELSE q.next_visible_at END, q.id LIMIT 1) AS oldest_visible_at_ms
                FROM current_clock LEFT JOIN ingress_queue_counts AS counts
                    ON counts.scope = 'channel' AND counts.scope_key = :channel
            """), {"channel": self._release_channel}).mappings().one()
        return dict(row)

    def stats(self) -> dict[str, int]:
        with self._backend.connect() as conn:
            row = conn.execute(text(
                "SELECT pending, claimed, completed, failed FROM ingress_queue_counts "
                "WHERE scope = 'global' AND scope_key = ''"
            )).mappings().first()
        return {state: int(count) for state, count in row.items() if count} if row else {}


def _now_ms() -> int:
    return int(time.time() * 1000)
