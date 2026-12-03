# LLM: 原操作账是副作用唯一权威；恢复请求显式携当前attempt，跨attempt核对不能获得重新执行权。
# 模块用途: 定义并持久化工具执行与核对事实，保护UNKNOWN原身份和幂等边界。
from __future__ import annotations

"""Authoritative, owner-scoped tool operation state.

The runtime-gate ledger is observability: losing one audit row must not crash a
task.  This store is different.  A side-effecting tool must atomically claim an
operation here before its implementation is called, and an unavailable store
therefore fails closed.
"""

import json
import math
import os
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any

from ..common.heartbeat import process_start_time, start_time_matches
from ..contracts.tool_execution_result import matches_tool_execution_result

TOOL_OPERATION_RUNNING = "running"
TOOL_OPERATION_SUCCEEDED = "succeeded"
TOOL_OPERATION_FAILED = "failed"
TOOL_OPERATION_UNKNOWN = "unknown"
TOOL_OPERATION_CANCELLED = "cancelled"
TOOL_OPERATION_TERMINAL_STATUSES = frozenset(
    {
        TOOL_OPERATION_SUCCEEDED,
        TOOL_OPERATION_FAILED,
        TOOL_OPERATION_CANCELLED,
    }
)
TOOL_OPERATION_IDEMPOTENCY_SCOPES = frozenset({"operation", "business"})

_PROCESS_START_TOKEN = ""
_PROCESS_INSTANCE_ID = uuid.uuid4().hex


@dataclass(frozen=True)
class ToolOperationHolder:
    holder_id: str
    host: str
    pid: int
    process_start_token: str


@dataclass(frozen=True)
class ToolOperationClaimRequest:
    owner_id: str
    run_id: str
    task_id: str
    operation_id: str
    tool: str
    args_hash: str
    idempotency_key: str
    idempotency_scope: str
    idempotency_namespace: str
    holder: ToolOperationHolder
    lease_expires_at: float
    now: float = 0.0
    resource_scopes: tuple[str, ...] = ()
    # seq 245 P2：调用者 attempt fence。ToolCall.attempt_id 是宿主注入的可信
    # 身份，claim 用它同事务 CAS current_attempt_id（takeover 后旧 attempt 的
    # 调用被拦截）；空 = 非主链直调（LOCAL/本地兼容），不做 CAS。
    attempt_id: str = ""


# LLM: 记录原操作身份/代数/结果；reconciliation_only是持久只读恢复限制，不是新执行许可。
# 类用途: 给执行器和核对器提供同一操作事实，旧记录默认不改变既有同attempt行为。
@dataclass(frozen=True)
class ToolOperationRecord:
    owner_id: str
    run_id: str
    task_id: str
    operation_id: str
    tool: str
    args_hash: str
    idempotency_key: str
    idempotency_scope: str
    idempotency_namespace: str
    status: str
    holder_id: str
    holder_host: str
    holder_pid: int
    holder_process_start_token: str
    generation: int
    lease_expires_at: float
    result: dict[str, Any] = field(default_factory=dict)
    result_ref: str = ""
    error_code: str = ""
    unknown_reason: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    completed_at: float = 0.0
    reconciliation_only: bool = False
    attempt_id: str = ""
    first_dispatch_at: float | None = None
    component_receipts: list[dict[str, Any]] = field(default_factory=list)


def has_complete_terminal_tool_result(record: ToolOperationRecord) -> bool:
    """按原操作行的工具和终态校验已持久的工具结果。"""
    return record.status in TOOL_OPERATION_TERMINAL_STATUSES and matches_tool_execution_result(
        record.result,
        tool=record.tool,
        expected_ok=record.status == TOOL_OPERATION_SUCCEEDED,
        require_unstarted=record.status == TOOL_OPERATION_CANCELLED,
    )


@dataclass(frozen=True)
class ToolOperationClaim:
    action: str
    record: ToolOperationRecord
    reason: str = ""


@dataclass(frozen=True)
class ToolOperationCompletionRequest:
    owner_id: str
    run_id: str
    operation_id: str
    holder_id: str
    generation: int
    status: str
    result: dict[str, Any]
    error_code: str = ""
    unknown_reason: str = ""
    now: float | None = None


@dataclass(frozen=True)
class ToolOperationReopenRequest:
    owner_id: str
    run_id: str
    operation_id: str
    expected_generation: int
    holder: ToolOperationHolder
    lease_expires_at: float
    source_ref: str
    reconciliation_result: dict[str, Any] = field(default_factory=dict)
    now: float | None = None


# LLM: 新恢复调用必须显式携当前attempt及原任务/tool/args；旧同attempt调用字段可空，但不能跨attempt猜身份。
# 类用途: 在原账申请独占只读核对，不等于重新执行授权。
@dataclass(frozen=True)
class ToolOperationReconciliationClaimRequest:
    """Atomic ownership request for inspecting one unknown side effect."""

    owner_id: str
    run_id: str
    operation_id: str
    expected_generation: int
    holder: ToolOperationHolder
    lease_expires_at: float
    now: float | None = None
    authority_attempt_id: str = ""
    task_id: str = ""
    tool_name: str = ""
    args_hash: str = ""


class ToolOperationStateError(RuntimeError):
    """The authoritative operation store is missing or inconsistent."""


class ToolOperationOwnershipError(ToolOperationStateError):
    """A completion did not belong to the current claim holder/generation."""


class LocalStoreToolOperationMixin:
    """Atomic tool-operation claims backed by the owner LocalStore database."""

    # LLM: 只在原 holder/generation 下追加组件事实；事务提交先于外发，重开不能重置首次发送时刻。
    # 函数用途: 保存原操作的上传/发送回执，不把附件上传当作消息已经尝试发送。
    def record_tool_operation_dispatch(
        self, record: ToolOperationRecord, *, component_id: str,
        first_dispatch_at: float | None = None, receipt: dict[str, Any] | None = None,
    ) -> ToolOperationRecord:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = _select_operation(conn, record.owner_id, record.run_id, record.operation_id)
            if (current is None or current.status not in {TOOL_OPERATION_RUNNING, TOOL_OPERATION_UNKNOWN}
                    or current.holder_id != record.holder_id or current.generation != record.generation):
                raise ToolOperationOwnershipError("dispatch checkpoint lost holder ownership")
            updated = merge_tool_operation_dispatch(current, component_id=component_id,
                first_dispatch_at=first_dispatch_at, receipt=receipt)
            conn.execute(
                "UPDATE tool_operations SET first_dispatch_at=?, component_receipts_json=?, updated_at=? "
                "WHERE owner_id=? AND run_id=? AND operation_id=? AND holder_id=? AND generation=?",
                (updated.first_dispatch_at, json.dumps(updated.component_receipts, ensure_ascii=False), time.time(),
                 record.owner_id, record.run_id, record.operation_id, record.holder_id, record.generation),
            )
            conn.commit()
            return updated

    def claim_tool_operation(
        self,
        request: ToolOperationClaimRequest,
    ) -> ToolOperationClaim:
        _validate_claim_request(request)
        now = float(request.now or time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = _select_claim_identity(conn, request)
            if existing is None:
                unresolved = _select_equivalent_unknown_operation(conn, request)
                if unresolved is not None:
                    if unresolved.status == TOOL_OPERATION_RUNNING:
                        # 终态保存可能失败，行仍 RUNNING；换 call id 不能绕过原占位。
                        decision = _existing_claim_decision(conn, unresolved, replace(request,
                            operation_id=unresolved.operation_id, idempotency_key=unresolved.idempotency_key), now)
                        conn.commit()
                        return decision
                    conn.commit()
                    return ToolOperationClaim(
                        "unknown",
                        unresolved,
                        f"equivalent_unknown_operation:{unresolved.operation_id}",
                    )
                _insert_running_operation(conn, request, now)
                record = _select_operation(
                    conn,
                    request.owner_id,
                    request.run_id,
                    request.operation_id,
                )
                if record is None:
                    raise ToolOperationStateError("tool operation claim was not persisted")
                conn.commit()
                return ToolOperationClaim("execute", record)
            decision = _existing_claim_decision(conn, existing, request, now)
            conn.commit()
            return decision

    def finish_tool_operation(
        self,
        request: ToolOperationCompletionRequest,
    ) -> ToolOperationRecord:
        if request.status not in (
            TOOL_OPERATION_TERMINAL_STATUSES | {TOOL_OPERATION_UNKNOWN}
        ):
            raise ValueError(
                f"invalid settled tool operation status: {request.status}"
            )
        current = float(
            request.now if request.now is not None else time.time()
        )
        encoded = _json_dumps(request.result)
        from ..runtime_db.recovery_guard import retry_settlement_admission

        # 连接准入被拒（事务从未开始）时有界重放；本函数对同一 holder/generation/结果幂等，重放安全。
        return retry_settlement_admission(lambda: self._finish_tool_operation_once(request, current, encoded))

    # 函数用途: 在一个 BEGIN IMMEDIATE 事务里写入一次终态结算并读回权威行（幂等，可整体重放）。
    def _finish_tool_operation_once(
        self, request: ToolOperationCompletionRequest, current: float, encoded: str,
    ) -> ToolOperationRecord:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = _update_operation_completion(
                conn,
                request,
                current=current,
                encoded_result=encoded,
            )
            record = _select_operation(
                conn,
                request.owner_id,
                request.run_id,
                request.operation_id,
            )
            if not updated:
                if (
                    record is not None
                    and record.status == request.status
                    and record.holder_id == request.holder_id
                    and record.generation == request.generation
                    and _json_dumps(record.result) == encoded
                ):
                    conn.commit()
                    return record
                raise ToolOperationOwnershipError(
                    "tool operation completion lost claim ownership"
                )
            if record is None:
                raise ToolOperationStateError(
                    "tool operation disappeared after completion"
                )
            conn.commit()
            return record

    # LLM: UNKNOWN reconciliation may itself append receipts or clean recovery data. Exactly one
    # holder must own that phase; normal claim/replay is deliberately not reused because UNKNOWN
    # must remain the externally visible effect state until reconciliation proves a terminal fact.
    # 函数用途: 原子领取一次未知副作用的核对权，避免多个 TUI 同时重复对账。
    def claim_tool_operation_reconciliation(
        self,
        request: ToolOperationReconciliationClaimRequest,
    ) -> ToolOperationClaim:
        return _claim_local_tool_operation_reconciliation(self, request)

    # LLM: A non-terminal reconciliation result releases only the exact holder/generation. The
    # operation remains UNKNOWN, so a later caller may safely re-inspect after partial recovery.
    # 函数用途: 核对未能得到终态时释放本次核对权，保留原操作为未知状态。
    def release_tool_operation_reconciliation(
        self,
        request: ToolOperationReconciliationClaimRequest,
    ) -> ToolOperationRecord:
        return _release_local_tool_operation_reconciliation(self, request)

    # LLM: 只有目标系统证明 not_started，或 provider 声明同一幂等键可安全重放，才可原子重开 unknown。
    # 函数用途: 在同一业务键和同一参数身份上换新 holder/generation，供当前调用安全重试一次。
    def reopen_tool_operation_after_reconciliation(
        self,
        request: ToolOperationReopenRequest,
    ) -> ToolOperationRecord:
        if not str(request.source_ref or "").strip():
            raise ValueError("tool operation reconciliation source_ref is required")
        current = float(
            request.now if request.now is not None else time.time()
        )
        if float(request.lease_expires_at or 0) <= current:
            raise ValueError("reopened tool operation lease must expire in the future")
        encoded_reconciliation = _json_dumps(request.reconciliation_result)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current_record = _select_operation(
                conn,
                request.owner_id,
                request.run_id,
                request.operation_id,
            )
            if current_record is None:
                raise ToolOperationOwnershipError(
                    "tool operation reconciliation target is missing"
                )
            marker = _reconciliation_marker(current_record.result)
            if marker and current_record.holder_id != request.holder.holder_id:
                raise ToolOperationOwnershipError(
                    "tool operation reconciliation reopen lost holder ownership"
                )
            cursor = conn.execute(
                """
                UPDATE tool_operations
                SET status = 'running',
                    holder_id = ?, holder_host = ?, holder_pid = ?,
                    holder_process_start_token = ?,
                    generation = generation + 1,
                    lease_expires_at = ?,
                    result_json = ?, error_code = '', unknown_reason = '',
                    updated_at = ?, completed_at = 0
                WHERE owner_id = ? AND run_id = ? AND operation_id = ?
                  AND status = 'unknown' AND generation = ?
                """,
                (
                    request.holder.holder_id,
                    request.holder.host,
                    request.holder.pid,
                    request.holder.process_start_token,
                    float(request.lease_expires_at),
                    encoded_reconciliation,
                    current,
                    request.owner_id,
                    request.run_id,
                    request.operation_id,
                    int(request.expected_generation),
                ),
            )
            record = _select_operation(
                conn,
                request.owner_id,
                request.run_id,
                request.operation_id,
            )
            if cursor.rowcount <= 0 or record is None:
                raise ToolOperationOwnershipError(
                    "tool operation reconciliation lost unknown generation"
                )
            conn.commit()
            return record

    def get_tool_operation(
        self,
        *,
        owner_id: str,
        run_id: str,
        operation_id: str,
    ) -> ToolOperationRecord | None:
        with self._connection() as conn:
            return _select_operation(conn, owner_id, run_id, operation_id)

    def list_tool_operations(
        self,
        *,
        owner_id: str = "",
        run_id: str = "",
        status: str = "",
        limit: int = 100,
    ) -> list[ToolOperationRecord]:
        if limit <= 0:
            return []
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (
            ("owner_id", owner_id),
            ("run_id", run_id),
            ("status", status),
        ):
            text = str(value or "").strip()
            if text:
                clauses.append(f"{column} = ?")
                values.append(text)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM tool_operations
                {where}
                ORDER BY created_at ASC, operation_id ASC
                LIMIT ?
                """,
                [*values, int(limit)],
            ).fetchall()
        return [_record_from_row(row) for row in rows]


# LLM: This implementation sits outside the mixin size boundary but remains the only local-store
# atomic UNKNOWN reconciliation claim. It must run entirely under one BEGIN IMMEDIATE transaction.
# 函数用途: 在 owner 本地账本中原子领取一次未知副作用的核对权。
def _claim_local_tool_operation_reconciliation(
    store: Any,
    request: ToolOperationReconciliationClaimRequest,
) -> ToolOperationClaim:
    current = float(request.now if request.now is not None else time.time())
    if float(request.lease_expires_at or 0) <= current:
        raise ValueError("tool operation reconciliation lease must expire in the future")
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        record = _select_operation(
            conn, request.owner_id, request.run_id, request.operation_id
        )
        if record is None:
            raise ToolOperationOwnershipError(
                "tool operation reconciliation target is missing"
            )
        conflict = _local_reconciliation_claim_conflict(record, request, current)
        if conflict is not None:
            conn.commit()
            return conflict
        payload = dict(record.result)
        payload["_reconciliation_claim"] = {
            "holder": _holder_payload(request.holder),
            "lease_expires_at": float(request.lease_expires_at),
            "generation": record.generation,
        }
        conn.execute(
            """
            UPDATE tool_operations
            SET holder_id = ?, holder_host = ?, holder_pid = ?,
                holder_process_start_token = ?, lease_expires_at = ?,
                result_json = ?, updated_at = ?
            WHERE owner_id = ? AND run_id = ? AND operation_id = ?
              AND status = 'unknown' AND generation = ?
            """,
            (
                request.holder.holder_id,
                request.holder.host,
                request.holder.pid,
                request.holder.process_start_token,
                float(request.lease_expires_at),
                _json_dumps(payload),
                current,
                request.owner_id,
                request.run_id,
                request.operation_id,
                int(request.expected_generation),
            ),
        )
        claimed = _select_operation(
            conn, request.owner_id, request.run_id, request.operation_id
        )
        if claimed is None or claimed.holder_id != request.holder.holder_id:
            raise ToolOperationOwnershipError(
                "tool operation reconciliation claim was not persisted"
            )
        conn.commit()
        return ToolOperationClaim("reconcile", claimed)


# LLM: Conflict decisions are derived only from persisted state, generation, and live lease facts.
# 函数用途: 判断本地 UNKNOWN 行当前能否被新的核对者领取。
def _local_reconciliation_claim_conflict(
    record: ToolOperationRecord,
    request: ToolOperationReconciliationClaimRequest,
    current: float,
) -> ToolOperationClaim | None:
    if record.status != TOOL_OPERATION_UNKNOWN:
        return ToolOperationClaim("conflict", record, "operation_is_not_unknown")
    if record.generation != int(request.expected_generation):
        return ToolOperationClaim("conflict", record, "unknown_generation_changed")
    marker = _reconciliation_marker(record.result)
    if marker and _reconciliation_marker_is_live(marker, current):
        return ToolOperationClaim("in_flight", record, "reconciliation_in_flight")
    return None


# LLM: Release uses the exact holder and generation and only removes the host-reserved marker.
# Provider result data and UNKNOWN reason remain unchanged for the next reconciliation attempt.
# 函数用途: 原子释放本地未知操作的核对租约。
def _release_local_tool_operation_reconciliation(
    store: Any,
    request: ToolOperationReconciliationClaimRequest,
) -> ToolOperationRecord:
    current = float(request.now if request.now is not None else time.time())
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        record = _select_operation(
            conn, request.owner_id, request.run_id, request.operation_id
        )
        if (
            record is None
            or record.status != TOOL_OPERATION_UNKNOWN
            or record.generation != int(request.expected_generation)
            or record.holder_id != request.holder.holder_id
        ):
            raise ToolOperationOwnershipError(
                "tool operation reconciliation release lost ownership"
            )
        payload = dict(record.result)
        payload.pop("_reconciliation_claim", None)
        conn.execute(
            """
            UPDATE tool_operations
            SET lease_expires_at = 0, result_json = ?, updated_at = ?
            WHERE owner_id = ? AND run_id = ? AND operation_id = ?
              AND status = 'unknown' AND generation = ? AND holder_id = ?
            """,
            (
                _json_dumps(payload),
                current,
                request.owner_id,
                request.run_id,
                request.operation_id,
                int(request.expected_generation),
                request.holder.holder_id,
            ),
        )
        released = _select_operation(
            conn, request.owner_id, request.run_id, request.operation_id
        )
        if released is None:
            raise ToolOperationStateError("tool operation disappeared during release")
        conn.commit()
        return released


# LLM: 同主机判定只认 daemon_metadata.process_host_id（进程内缓存的稳定主机身份），不读主机名：macOS 换网络后主机名会变，
#   拿主机名比会把本机持有者当成别的主机。持有者写入和三处比较（本文件两处、managed_operation_store 一处）用同一个值。
#   上一版写的是主机名，与它不相等，按“另一主机”处理，只等租约到期，不会被误接管。懒导入避免 local_storage 与 gateway_parts 循环。
# 函数用途: 返回本机在工具操作持有者记录里使用的主机身份。
def tool_operation_host_id() -> str:
    from ..gateway_parts.daemon_metadata import process_host_id

    return process_host_id()


# LLM: holder_id 只要求唯一，里面的主机段同样用 tool_operation_host_id，不再嵌主机名；host 字段供同主机判定。
# 函数用途: 为本进程生成一个工具操作持有者身份（主机、PID、进程启动标记与随机后缀）。
def new_tool_operation_holder() -> ToolOperationHolder:
    host = tool_operation_host_id()
    pid = os.getpid()
    start_token = _process_start_token()
    return ToolOperationHolder(
        holder_id=f"{host}:{pid}:{start_token or 'x'}:{_PROCESS_INSTANCE_ID}:{uuid.uuid4().hex}",
        host=host,
        pid=pid,
        process_start_token=start_token,
    )


def _validate_claim_request(request: ToolOperationClaimRequest) -> None:
    required = {
        "owner_id": request.owner_id,
        "run_id": request.run_id,
        "operation_id": request.operation_id,
        "tool": request.tool,
        "args_hash": request.args_hash,
        "idempotency_key": request.idempotency_key,
        "idempotency_namespace": request.idempotency_namespace,
        "holder_id": request.holder.holder_id,
    }
    missing = sorted(name for name, value in required.items() if not str(value or "").strip())
    if missing:
        raise ValueError(f"tool operation claim missing fields: {','.join(missing)}")
    if request.idempotency_scope not in TOOL_OPERATION_IDEMPOTENCY_SCOPES:
        raise ValueError(
            f"invalid tool operation idempotency scope: {request.idempotency_scope}"
        )
    if float(request.lease_expires_at or 0) <= float(request.now or time.time()):
        raise ValueError("tool operation lease must expire in the future")


def _select_claim_identity(conn: Any, request: ToolOperationClaimRequest) -> ToolOperationRecord | None:
    direct = _select_operation(
        conn,
        request.owner_id,
        request.run_id,
        request.operation_id,
    )
    if direct is not None or request.idempotency_scope != "business":
        return direct
    row = conn.execute(
        """
        SELECT * FROM tool_operations
        WHERE owner_id = ? AND idempotency_scope = 'business'
          AND idempotency_namespace = ? AND idempotency_key = ?
        """,
        (
            request.owner_id,
            request.idempotency_namespace,
            request.idempotency_key,
        ),
    ).fetchone()
    return _record_from_row(row) if row is not None else None


# LLM: A fresh model call id must not turn the same unresolved operation into permission to run
# again. Business-scoped tools already deduplicate by their declared key; operation-scoped tools
# get this narrower same-run, exact-arguments barrier only while the earlier outcome is unknown.
# 函数用途: 在同一运行中查找参数完全相同但终态未知的副作用操作，阻止换 call_id 盲重试。
def _select_equivalent_unknown_operation(
    conn: Any,
    request: ToolOperationClaimRequest,
) -> ToolOperationRecord | None:
    if request.idempotency_scope != "operation":
        return None
    row = conn.execute(
        """
        SELECT * FROM tool_operations
        WHERE owner_id = ? AND run_id = ? AND task_id = ?
          AND idempotency_scope = 'operation'
          AND idempotency_namespace = ? AND args_hash = ?
          AND status IN ('unknown', 'running')
        ORDER BY created_at ASC, operation_id ASC
        LIMIT 1
        """,
        (
            request.owner_id,
            request.run_id,
            request.task_id,
            request.idempotency_namespace,
            request.args_hash,
        ),
    ).fetchone()
    return _record_from_row(row) if row is not None else None


def _insert_running_operation(
    conn: Any,
    request: ToolOperationClaimRequest,
    now: float,
) -> None:
    conn.execute(
        """
        INSERT INTO tool_operations(
            owner_id, run_id, task_id, operation_id, tool, args_hash,
            idempotency_key, idempotency_scope, idempotency_namespace,
            status, holder_id, holder_host, holder_pid,
            holder_process_start_token, generation, lease_expires_at,
            result_json, error_code, unknown_reason,
            created_at, updated_at, completed_at, attempt_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, 1, ?,
                '{}', '', '', ?, ?, 0, ?)
        """,
        (
            request.owner_id,
            request.run_id,
            request.task_id,
            request.operation_id,
            request.tool,
            request.args_hash,
            request.idempotency_key,
            request.idempotency_scope,
            request.idempotency_namespace,
            request.holder.holder_id,
            request.holder.host,
            request.holder.pid,
            request.holder.process_start_token,
            float(request.lease_expires_at),
            now,
            now,
            request.attempt_id,
        ),
    )


def _existing_claim_decision(
    conn: Any,
    record: ToolOperationRecord,
    request: ToolOperationClaimRequest,
    now: float,
) -> ToolOperationClaim:
    mismatch = _claim_mismatch_reason(record, request)
    if mismatch:
        return ToolOperationClaim("conflict", record, mismatch)
    if record.status in TOOL_OPERATION_TERMINAL_STATUSES:
        return ToolOperationClaim("replay", record)
    if record.status == TOOL_OPERATION_UNKNOWN:
        return ToolOperationClaim("unknown", record, record.unknown_reason)
    if record.status != TOOL_OPERATION_RUNNING:
        return ToolOperationClaim(
            "conflict",
            record,
            f"unsupported persisted status: {record.status}",
        )
    if _operation_holder_is_live(record, now):
        return ToolOperationClaim("in_flight", record)
    reason = (
        "operation lease expired before a terminal result was persisted"
        if record.lease_expires_at <= now
        else "operation owner process is no longer alive"
    )
    updated = _mark_operation_unknown(conn, record, reason=reason, now=now)
    return ToolOperationClaim("unknown", updated or record, reason)


def _mark_operation_unknown(
    conn: Any,
    record: ToolOperationRecord,
    *,
    reason: str,
    now: float,
) -> ToolOperationRecord | None:
    conn.execute(
        """
        UPDATE tool_operations
        SET status = 'unknown', unknown_reason = ?, updated_at = ?
        WHERE owner_id = ? AND run_id = ? AND operation_id = ?
          AND status = 'running' AND generation = ?
        """,
        (
            reason,
            now,
            record.owner_id,
            record.run_id,
            record.operation_id,
            record.generation,
        ),
    )
    return _select_operation(
        conn,
        record.owner_id,
        record.run_id,
        record.operation_id,
    )


def _update_operation_completion(
    conn: Any,
    request: ToolOperationCompletionRequest,
    *,
    current: float,
    encoded_result: str,
) -> bool:
    unknown_reason = (
        str(request.unknown_reason or "")
        if request.status == TOOL_OPERATION_UNKNOWN
        else ""
    )
    completed_at = 0.0 if request.status == TOOL_OPERATION_UNKNOWN else current
    cursor = conn.execute(
        """
        UPDATE tool_operations
        SET status = ?, result_json = ?, error_code = ?,
            unknown_reason = ?, updated_at = ?, completed_at = ?
        WHERE owner_id = ? AND run_id = ? AND operation_id = ?
          AND holder_id = ? AND generation = ?
          AND status IN ('running', 'unknown')
        """,
        (
            request.status,
            encoded_result,
            str(request.error_code or ""),
            unknown_reason,
            current,
            completed_at,
            request.owner_id,
            request.run_id,
            request.operation_id,
            request.holder_id,
            int(request.generation),
        ),
    )
    return cursor.rowcount > 0


def _claim_mismatch_reason(
    record: ToolOperationRecord,
    request: ToolOperationClaimRequest,
) -> str:
    comparisons = (
        ("tool", record.tool, request.tool),
        ("args_hash", record.args_hash, request.args_hash),
        ("idempotency_scope", record.idempotency_scope, request.idempotency_scope),
        (
            "idempotency_namespace",
            record.idempotency_namespace,
            request.idempotency_namespace,
        ),
        ("idempotency_key", record.idempotency_key, request.idempotency_key),
    )
    changed = [name for name, previous, current in comparisons if previous != current]
    return (
        "operation identity was reused with different structured input: "
        + ",".join(changed)
        if changed
        else ""
    )


# LLM: 租约过期即不活；持有者主机为空或不是本机（tool_operation_host_id）时无法核验 PID，到期前一律当活着；
#   本机才看 PID 与启动标记。老记录的主机名与本机身份不等，所以只能等租约到期。
# 函数用途: 判断一条工具操作的持有者是否仍可能在执行，决定能否接管。
def _operation_holder_is_live(record: ToolOperationRecord, now: float) -> bool:
    if record.lease_expires_at <= now:
        return False
    if not record.holder_host or record.holder_host != tool_operation_host_id():
        return True
    if record.holder_pid <= 0:
        return False
    if not _pid_exists(record.holder_pid):
        return False
    expected = str(record.holder_process_start_token or "")
    actual = process_start_time(record.holder_pid)
    if not expected or actual is None:
        return True
    return start_time_matches(expected, actual)


# LLM: Reconciliation ownership lives inside the existing result JSON to avoid a second authority
# table. Only this host-written reserved key is interpreted; provider/model payload fields are not.
# 函数用途: 从未知操作结果中读取宿主写入的核对租约标记。
def _reconciliation_marker(result: dict[str, Any]) -> dict[str, Any]:
    marker = result.get("_reconciliation_claim")
    return dict(marker) if isinstance(marker, dict) else {}


# LLM: A remote-host holder is considered live until lease expiry; a local dead pid may be taken
# over immediately. This mirrors normal operation-claim liveness without changing UNKNOWN status.
# 函数用途: 判断已有未知操作核对租约是否仍由活跃进程持有。
def _reconciliation_marker_is_live(marker: dict[str, Any], now: float) -> bool:
    if float(marker.get("lease_expires_at") or 0) <= now:
        return False
    holder = marker.get("holder")
    if not isinstance(holder, dict):
        return False
    host = str(holder.get("host") or "")
    if not host or host != tool_operation_host_id():
        return True
    pid = int(holder.get("pid") or 0)
    if pid <= 0 or not _pid_exists(pid):
        return False
    expected = str(holder.get("process_start_token") or "")
    actual = process_start_time(pid)
    return True if not expected or actual is None else start_time_matches(expected, actual)


# LLM: Holder serialization is structural and must stay aligned with ToolOperationHolder fields.
# 函数用途: 把核对持有者身份写入本地 operation JSON 标记。
def _holder_payload(holder: ToolOperationHolder) -> dict[str, object]:
    return {
        "holder_id": holder.holder_id,
        "host": holder.host,
        "pid": holder.pid,
        "process_start_token": holder.process_start_token,
    }


def _pid_exists(pid: int) -> bool:
    if os.name == "nt":
        from ..common.heartbeat import windows_process_alive

        return windows_process_alive(pid) is not False
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


# LLM: 进程启动标记统一走 common.heartbeat.process_start_time（Linux /proc ticks、macOS sysctl“秒.微秒”，
#   与 scheduler/runtime_db 同一读取权威）；本进程启动时刻不变，进程内缓存一次。
# 函数用途: 返回本进程的启动标记；读不到时为空串（空值=不可核验，判活保守）。
def _process_start_token() -> str:
    global _PROCESS_START_TOKEN
    if not _PROCESS_START_TOKEN:
        _PROCESS_START_TOKEN = process_start_time(os.getpid()) or ""
    return _PROCESS_START_TOKEN


def _select_operation(
    conn: Any,
    owner_id: str,
    run_id: str,
    operation_id: str,
) -> ToolOperationRecord | None:
    row = conn.execute(
        """
        SELECT * FROM tool_operations
        WHERE owner_id = ? AND run_id = ? AND operation_id = ?
        """,
        (owner_id, run_id, operation_id),
    ).fetchone()
    return _record_from_row(row) if row is not None else None


def _record_from_row(row: Any) -> ToolOperationRecord:
    result = _json_loads(row["result_json"])
    return ToolOperationRecord(
        owner_id=str(row["owner_id"]),
        run_id=str(row["run_id"]),
        task_id=str(row["task_id"] or ""),
        operation_id=str(row["operation_id"]),
        tool=str(row["tool"]),
        args_hash=str(row["args_hash"]),
        idempotency_key=str(row["idempotency_key"]),
        idempotency_scope=str(row["idempotency_scope"]),
        idempotency_namespace=str(row["idempotency_namespace"]),
        status=str(row["status"]),
        holder_id=str(row["holder_id"]),
        holder_host=str(row["holder_host"] or ""),
        holder_pid=int(row["holder_pid"] or 0),
        holder_process_start_token=str(
            row["holder_process_start_token"] or ""
        ),
        generation=int(row["generation"] or 0),
        lease_expires_at=float(row["lease_expires_at"] or 0),
        result=result,
        result_ref=_result_ref(result),
        error_code=str(row["error_code"] or ""),
        unknown_reason=str(row["unknown_reason"] or ""),
        created_at=float(row["created_at"] or 0),
        updated_at=float(row["updated_at"] or 0),
        completed_at=float(row["completed_at"] or 0),
        attempt_id=str(row["attempt_id"] or ""),
        first_dispatch_at=checked_first_dispatch_at(row["first_dispatch_at"]),
        component_receipts=checked_component_receipts(json.loads(row["component_receipts_json"])),
    )


# LLM: None 表示旧记录或仅上传；非空时必须是有限正数，不能拿创建/handler 时间猜发送时间。
# 函数用途: 校验操作账中的原生发送时刻。
def checked_first_dispatch_at(value: object) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ToolOperationStateError("invalid first_dispatch_at in operation store")
    return float(value)


# LLM: 回执来自原操作账；损坏结构不能当空记录或安全重放依据，返回副本避免核对器改写历史。
# 函数用途: 读取逐组件事实，保留提供方字段并验证稳定组件身份。
def checked_component_receipts(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ToolOperationStateError("invalid component_receipts in operation store")
    seen = set()
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get("component_id"), str)
                or not item["component_id"].strip() or item["component_id"] in seen):
            raise ToolOperationStateError("invalid component identity in operation store")
        seen.add(item["component_id"])
        checked_first_dispatch_at(item.get("first_dispatch_at"))
    return deepcopy(value)


# LLM: 仅做原组件的增量合并，不写库或授权；已落账 message_key 和 first_dispatch_at 不得漂移。
# 函数用途: 让本地与运行库共用同一首次发送和逐组件更新规则。
def merge_tool_operation_dispatch(
    record: ToolOperationRecord, *, component_id: str,
    first_dispatch_at: float | None = None, receipt: dict[str, Any] | None = None,
) -> ToolOperationRecord:
    if not isinstance(component_id, str) or not component_id.strip():
        raise ValueError("dispatch component_id is required")
    stamp = checked_first_dispatch_at(first_dispatch_at)
    if receipt is not None and not isinstance(receipt, dict):
        raise ValueError("dispatch receipt must be an object")
    components = checked_component_receipts(record.component_receipts)
    previous = next((item for item in components if item["component_id"] == component_id), None)
    incoming = deepcopy(receipt or {})
    if incoming.get("component_id", component_id) != component_id:
        raise ToolOperationOwnershipError("dispatch component identity changed")
    # 该时间只能来自发送前的显式 checkpoint 参数，不接受提供方回执覆盖。
    incoming.pop("first_dispatch_at", None)
    if previous is None:
        previous = {"component_id": component_id, "first_dispatch_at": None}
        components.append(previous)
    if (previous.get("message_key") and incoming.get("message_key", previous["message_key"])
            != previous["message_key"]):
        raise ToolOperationOwnershipError("dispatch message_key changed")
    first = previous.get("first_dispatch_at")
    previous.update(incoming)
    previous["first_dispatch_at"] = first if first is not None else stamp
    return replace(record, first_dispatch_at=(record.first_dispatch_at
        if record.first_dispatch_at is not None else stamp), component_receipts=components)


def _result_ref(result: dict[str, Any]) -> str:
    direct = str(result.get("result_ref") or "").strip()
    if direct:
        return direct
    envelope = result.get("result_envelope")
    operation = (
        envelope.get("tool_operation")
        if isinstance(envelope, dict)
        else None
    )
    return (
        str(operation.get("result_ref") or "").strip()
        if isinstance(operation, dict)
        else ""
    )


def _json_dumps(value: object) -> str:
    payload = value if isinstance(value, dict) else {}
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _json_loads(value: object) -> dict[str, Any]:
    if not isinstance(value, str) or not value:
        return {}
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


__all__ = [
    "LocalStoreToolOperationMixin",
    "TOOL_OPERATION_CANCELLED",
    "TOOL_OPERATION_FAILED",
    "TOOL_OPERATION_IDEMPOTENCY_SCOPES",
    "TOOL_OPERATION_RUNNING",
    "TOOL_OPERATION_SUCCEEDED",
    "TOOL_OPERATION_TERMINAL_STATUSES",
    "TOOL_OPERATION_UNKNOWN",
    "ToolOperationClaim",
    "ToolOperationClaimRequest",
    "ToolOperationCompletionRequest",
    "ToolOperationReconciliationClaimRequest",
    "ToolOperationReopenRequest",
    "ToolOperationHolder",
    "ToolOperationOwnershipError",
    "ToolOperationRecord",
    "ToolOperationStateError",
    "new_tool_operation_holder",
]
