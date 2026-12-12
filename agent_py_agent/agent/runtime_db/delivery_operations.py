"""R4 Delivery 权威操作（3.txt K 节）。

同库状态用本地事务（K.1）；跨进程/外部副作用不宣称 exactly-once
（K.2），走 at-least-once outbox + effect_key 去重（K.4）：
- enqueue 幂等：effect_key UNIQUE，重复入队返回既有条目（K.4）。
- claim 原子租约：CAS 只认 PENDING/FAILED → IN_FLIGHT（并发安全，
  两 worker 不会同投一条）。
- settle：ACKED（provider 确认）| FAILED（退避重试，attempts 超限进
  DEAD_LETTER，K.6 完整证据保留）。

K.7：最终用户消息内容由模型按结构化事实生成，本模块只保证投递一次；
确定性文本仍只用于 /status、/stop 等显式控制协议（工具层既有约束）。
"""

# LLM: Delivery 只管理客观投递状态和 provider 回执；不得把业务质量、
# 验收清单或模型完成文案重新变成发送最终回复的机器硬门。
# 模块用途: 提供 owner runtime.db 的 outbox 幂等投递与查询能力。

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ..common.id_generator import new_id
from .operations import (
    MAX_DELIVERY_ATTEMPT_COUNT,
    OUTBOX_ACKED,
    OUTBOX_DEAD_LETTER,
    OUTBOX_FAILED,
    OUTBOX_IN_FLIGHT,
    RuntimeConflictError,
)

_UPDATE_OUTBOX_SETTLEMENT = (
    "UPDATE outbox_entries SET status = ?, provider_evidence_json = ?, "
    "next_retry_at = ?, settled_at = ?, updated_at = ? WHERE outbox_id = ?"
)


# LLM: RuntimeDB 事件投影保留 seq 和准确执行身份并解析 payload JSON；要求非空合法行，损坏应传播而不伪造空事件。
# 函数用途: 将事件数据库行转换为供调用方读取的字典，不修改原账。
def conn_row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": row["seq"],
        "event_id": row["event_id"],
        "event_type": row["event_type"],
        "attempt_id": row["attempt_id"],
        "agent_run_id": row["agent_run_id"],
        "task_run_id": row["task_run_id"],
        "payload": json.loads(row["payload_json"] or "{}"),
        "created_at": row["created_at"],
    }


# LLM: 该 mixin 只保存消息投递事实；TaskRun 终态由 RuntimeRepository 的
# 执行生命周期入口负责，避免投递与任务收口互相卡死。
# 类用途: 为 RuntimeRepository 增加 outbox 和投递审计查询。
class RuntimeDeliveryMixin:
    """R4 outbox（挂到 RuntimeRepository）。"""

    # ------------------------------------------------------------ outbox
    def enqueue_outbox(
        self,
        *,
        effect_key: str,
        scope: str = "",
        payload: dict[str, Any] | None = None,
        owner_id: str = "",
        task_run_id: str = "",
    ) -> dict[str, Any]:
        """入队一条外部副作用（K.4 at-least-once 起点）。

        effect_key UNIQUE：重复入队幂等返回既有条目（不产生第二份投递）。
        """
        key = str(effect_key or "").strip()
        if not key:
            raise RuntimeConflictError("outbox effect_key 不能为空")
        now = time.time()
        outbox_id = new_id("outbox_id")
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO outbox_entries(
                    outbox_id, effect_key, owner_id, task_run_id, scope,
                    payload_json, status, attempts, next_retry_at,
                    created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, 'PENDING', 0, 0, ?, ?)
                """,
                (
                    outbox_id,
                    key,
                    owner_id,
                    task_run_id,
                    scope,
                    json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT outbox_id FROM outbox_entries WHERE effect_key = ?", (key,)
            ).fetchone()
        return {
            "outbox_id": str(row["outbox_id"]),
            "effect_key": key,
            "created": str(row["outbox_id"]) == outbox_id,
        }

    def replay_dead_letter(self, *, outbox_id: str) -> dict[str, Any]:
        """K.6：人工重放 dead-letter → PENDING 重新投递（attempts 清零）。"""
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status FROM outbox_entries WHERE outbox_id = ?", (outbox_id,)
            ).fetchone()
            if row is None:
                raise RuntimeConflictError(f"outbox_entries 不存在: {outbox_id}")
            if row["status"] != OUTBOX_DEAD_LETTER:
                raise RuntimeConflictError(
                    f"只有 DEAD_LETTER 可重放（当前 {row['status']}）: {outbox_id}"
                )
            conn.execute(
                """
                UPDATE outbox_entries
                SET status = 'PENDING', attempts = 0, next_retry_at = 0,
                    claimed_by = '', updated_at = ?
                WHERE outbox_id = ?
                """,
                (now, outbox_id),
            )
        return self.outbox_entry(outbox_id)

    def outbox_entry(self, outbox_id: str) -> dict[str, Any] | None:
        with self._runtime_connection() as conn:
            row = conn.execute(
                "SELECT * FROM outbox_entries WHERE outbox_id = ?", (outbox_id,)
            ).fetchone()
        if row is None:
            return None
        return self._outbox_row_to_dict(row)

    @staticmethod
    def _ensure_scoped_outbox_indexes(conn):
        """W0 尚未合入时补齐相同索引；不改变已有投递状态或旧方法语义。"""
        conn.execute('CREATE INDEX IF NOT EXISTS idx_outbox_scope_owner '
                     'ON outbox_entries(scope, owner_id, created_at, outbox_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_outbox_scope_due '
                     'ON outbox_entries(scope, owner_id, status, next_retry_at, created_at, outbox_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_outbox_scope_lease '
                     'ON outbox_entries(scope, owner_id, status, claimed_at, outbox_id)')

    def prepare_outbox_pages(self):
        """写入消费者初始化时提交 W0 缺失的兼容索引；只读分页永不执行 DDL。"""
        with self._runtime_connection() as conn:
            self._ensure_scoped_outbox_indexes(conn)
            conn.commit()

    def list_outbox_page(self, *, scope, owner_id='', status='', after=None, limit=50):
        """按准确 scope/owner 的复合键取有界窗口；空 owner 不是跨用户通配符。"""
        import math

        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('outbox page limit must be in 1..100')
        clauses, args = ['scope = ?', 'owner_id = ?'], [scope, owner_id]
        if status:
            clauses.append('status = ?')
            args.append(status)
        if after is not None:
            if (not isinstance(after, (tuple, list)) or len(after) != 2
                    or isinstance(after[0], bool) or not isinstance(after[0], (float, int))
                    or not math.isfinite(after[0]) or not isinstance(after[1], str)):
                raise ValueError('invalid outbox keyset')
            clauses.append('(created_at, outbox_id) > (?, ?)')
            args.extend(after)
        with self._runtime_connection() as conn:
            rows = conn.execute(
                'SELECT * FROM outbox_entries WHERE ' + ' AND '.join(clauses)
                + ' ORDER BY created_at, outbox_id LIMIT ?', (*args, limit + 1)).fetchall()
        page = [self._outbox_row_to_dict(row) for row in rows[:limit]]
        next_after = (page[-1]['created_at'], page[-1]['outbox_id']) if len(rows) > limit else None
        return page, next_after

    def claim_outbox_for_scope(self, *, scope, owner_id, claimed_by, batch_size=10, now=None,
                               outbox_id=''):
        """新消费者只领本 scope/owner 的到期行，不能抢走原通道消费者的投递。"""
        if type(batch_size) is not int or not 1 <= batch_size <= 100:
            raise ValueError('outbox claim batch must be in 1..100')
        current = time.time() if now is None else now
        claimed = []
        with self._runtime_connection() as conn:
            self._ensure_scoped_outbox_indexes(conn)
            target_clause = ' AND outbox_id = ?' if outbox_id else ''
            target_args = (outbox_id,) if outbox_id else ()
            rows = conn.execute(
                "SELECT * FROM outbox_entries WHERE scope = ? AND owner_id = ? "
                "AND status IN ('PENDING', 'FAILED') AND next_retry_at <= ? "
                + target_clause + ' ORDER BY next_retry_at, created_at, outbox_id LIMIT ?',
                (scope, owner_id, current, *target_args, batch_size)).fetchall()
            for row in rows:
                changed = conn.execute(
                    "UPDATE outbox_entries SET status = 'IN_FLIGHT', claimed_at = ?, "
                    'claimed_by = ?, attempts = attempts + 1, updated_at = ? '
                    "WHERE outbox_id = ? AND scope = ? AND owner_id = ? "
                    "AND status IN ('PENDING', 'FAILED') AND next_retry_at <= ?",
                    (current, claimed_by, current, row['outbox_id'], scope, owner_id, current))
                if changed.rowcount == 1:
                    item = self._outbox_row_to_dict(row)
                    item.update(status=OUTBOX_IN_FLIGHT, attempts=item['attempts'] + 1,
                                claimed_at=current, claimed_by=claimed_by, updated_at=current)
                    claimed.append(item)
            conn.commit()
        return claimed

    def recover_outbox_for_scope(self, *, scope, owner_id, now, lease_seconds, limit=50):
        """由新入队或显式重试触发有界租约回收；过期不代表副作用未发生。"""
        if lease_seconds <= 0 or not 1 <= limit <= 100:
            raise ValueError('invalid outbox recovery budget')
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute(
                "SELECT outbox_id, attempts, provider_evidence_json FROM outbox_entries WHERE scope=? AND owner_id=? "
                "AND status='IN_FLIGHT' AND claimed_at<=? ORDER BY claimed_at,outbox_id LIMIT ?",
                (scope, owner_id, now - lease_seconds, limit)).fetchall()
            for row in rows:
                state = OUTBOX_DEAD_LETTER if row['attempts'] >= MAX_DELIVERY_ATTEMPT_COUNT else OUTBOX_FAILED
                evidence = json.loads(row['provider_evidence_json'] or '{}')
                evidence['attempt_' + str(row['attempts'])] = {'ok': False, 'error_code': 'OUTCOME_UNKNOWN',
                    'reason': 'claim_lease_expired'}
                conn.execute("UPDATE outbox_entries SET status=?, claimed_by='', next_retry_at=0, updated_at=?, "
                    "provider_evidence_json=? WHERE outbox_id=? AND scope=? AND owner_id=? "
                    "AND status='IN_FLIGHT' AND claimed_at<=?",
                    (state, now, json.dumps(evidence, ensure_ascii=False, sort_keys=True), row['outbox_id'],
                     scope, owner_id, now - lease_seconds))
        return len(rows)

    def settle_outbox_for_claim(self, *, claim, status, provider_evidence=None, next_retry_at=0.0):
        """同事务核对 owner、scope、领取者和次数；过期 worker 不能结算后继尝试。"""
        if status not in (OUTBOX_ACKED, OUTBOX_FAILED, OUTBOX_DEAD_LETTER):
            raise RuntimeConflictError('invalid scoped outbox settlement')
        current = time.time()
        with self.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM outbox_entries WHERE outbox_id=? AND scope=? AND owner_id=?',
                (claim['outbox_id'], claim['scope'], claim['owner_id'])).fetchone()
            if (row is None or row['status'] != OUTBOX_IN_FLIGHT
                    or row['claimed_by'] != claim['claimed_by'] or row['attempts'] != claim['attempts']):
                raise RuntimeConflictError('outbox claim is no longer current')
            final = (OUTBOX_DEAD_LETTER if status == OUTBOX_FAILED
                     and row['attempts'] >= MAX_DELIVERY_ATTEMPT_COUNT else status)
            evidence = json.loads(row['provider_evidence_json'] or '{}')
            evidence['attempt_' + str(row['attempts'])] = dict(provider_evidence or {})
            conn.execute(_UPDATE_OUTBOX_SETTLEMENT,
                (final, json.dumps(evidence, ensure_ascii=False, sort_keys=True), next_retry_at,
                 current if final == OUTBOX_ACKED else 0, current, claim['outbox_id']))
        return self.outbox_entry(claim['outbox_id'])

    @staticmethod
    def _outbox_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "outbox_id": str(row["outbox_id"]),
            "effect_key": str(row["effect_key"]),
            "owner_id": str(row["owner_id"]),
            "task_run_id": str(row["task_run_id"]),
            "scope": str(row["scope"]),
            "payload": json.loads(row["payload_json"] or "{}"),
            "status": str(row["status"]),
            "attempts": int(row["attempts"]),
            "claimed_at": row["claimed_at"],
            "claimed_by": str(row["claimed_by"]),
            "next_retry_at": row["next_retry_at"],
            "provider_evidence": json.loads(row["provider_evidence_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "settled_at": row["settled_at"],
        }
