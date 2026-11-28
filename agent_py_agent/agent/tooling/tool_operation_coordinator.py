# LLM: 原操作协调器持有副作用领取与结算；终态只读重放复用原结果投影，不能重新取得执行权。
# 模块用途: 执行、保存和重放工具操作；原请求或工具来源未结时保原异常与实际账本责任，不改签为未执行。
from __future__ import annotations

"""Authoritative execution lifecycle for side-effecting tools.

The runtime gate decides whether a call may run.  This coordinator decides
whether this exact operation may run *now*.  Its durable claim is written
before the tool implementation is entered; audit ledgers remain best-effort
and are deliberately not consulted for execution authority.
"""

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common import hot_json
from ..common.cancellation import ToolCancelled
from ..common.fast_dataclass import fast_frozen, fast_replace
from ..common.request_execution_ports import (
    RequestExecutionContextUnavailable,
    RequestExecutionOutcomeUncertainError,
    raise_if_transport_uncertain,
)
from ..common.tool_write_context import ToolWriteContextUnavailable, tool_write_claim_scope
from ..concurrency.daemon_executor import DeferredCall
from ..concurrency.lease_scheduler import LEASE_TICKS, RenewalRetryBudget, try_submit_renewal
from ..concurrency.restart_gate import tool_execution_admission
from ..contracts.effect_settlement import (
    classify_effect_settlement,
    operation_status_for_settlement,
)
from ..io.sqlite_connection import sqlite_error_details
from ..io.sqlite_scope import sqlite_connection_reuse
from ..local_storage import (
    TOOL_OPERATION_FAILED,
    TOOL_OPERATION_SUCCEEDED,
    TOOL_OPERATION_UNKNOWN,
    ToolOperationClaim,
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    ToolOperationHolder,
    ToolOperationReconciliationClaimRequest,
    ToolOperationRecord,
    ToolOperationReopenRequest,
    new_tool_operation_holder,
)
from ..local_storage.tool_operations import TOOL_OPERATION_TERMINAL_STATUSES
from ..runtime_db.managed_operation_store import (
    AuthorityContextMissing,
    RuntimeConflictError,
)
from ..runtime_db.operations import RuntimeStopFenced
from .input_schema import clone_json_value
from .models import (
    ToolFailureStage,
    ToolHandlerOutcome,
    ToolOperationReconciliation,
    ToolOperationSettlementContext,
    apply_tool_execution_facts,
    host_error_facts,
    source_effect_facts,
)

_RESULT_SCHEMA = "tool_execution_result.v1"
# 工具操作租约最短 900 秒：低于此值没有并发保护意义。
_MINIMUM_LEASE_SECONDS = 900
# 工具操作租约宽限 300 秒：操作即将超时前给收尾机会。
_LEASE_GRACE_SECONDS = 300

# S-D1（2026-08-20 SUB-D 真机）：workspace 锁冲突（另一执行者持有同一 scope
# 的 claim）是瞬态并发语义——高频派工/并行创建子代理时，前一个操作通常
# 几百毫秒到几秒内释放。直接返回 BUSY_CONFLICT 会让 create_subagents 整批
# 失败且从不重试（b1_1 实锤）。这里做有界短重试：3 次 × 0.5s/1s/2s 递增，
# 重试耗尽才报冲突。
_BUSY_RETRY_ATTEMPT_COUNT = 3
_BUSY_RETRY_DELAYS = (0.5, 1.0, 2.0)


# LLM: Callers provide one immutable execution request; on_settled is notification-only and may
# run solely after the durable store has accepted a terminal operation fact.
# 类用途: 汇总一次副作用工具占位、执行、核对和终态回收所需的全部结构化输入。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolOperationExecutionRequest:
    store: object | None
    store_required: bool
    owner_id: str
    run_id: str
    task_id: str
    operation_id: str
    tool_name: str
    args_hash: str
    idempotency_key: str
    idempotency_scope: str
    idempotency_namespace: str
    timeout_seconds: int
    invoke: Callable[[], ToolHandlerOutcome]
    reconcile: Callable[[ToolOperationRecord], ToolOperationReconciliation] | None = None
    on_settled: Callable[[ToolOperationSettlementContext], None] | None = None
    resource_scopes: tuple[str, ...] = ()
    # seq 245 P2：调用者 attempt 身份透传（来源 = ToolCall.attempt_id）。
    attempt_id: str = ""
    operation_attempt_id: str = ""
    redacted_input: dict[str, Any] | None = None
    settled_effect_outcome: str = ""
    # 宿主已解析的 owner 根仅用于公平续租调度，不能授予操作权。
    renewal_owner_root: Path | None = None


@fast_frozen
@dataclass(frozen=True, slots=True)
class _ToolOperationClaimAttempt:
    claim: ToolOperationClaim
    holder: ToolOperationHolder
    lease_expires_at: float


# 只运输原领取的同步寿命，不是第二份执行权或持久操作账。
@dataclass
class _DispatchCheckpoint:
    request: ToolOperationExecutionRequest
    record: ToolOperationRecord
    pid: int
    thread_id: int
    allow_dispatch: bool = True
    active: bool = True


_ACTIVE_DISPATCH: ContextVar[_DispatchCheckpoint | None] = ContextVar("original_tool_dispatch", default=None)


# LLM: 仅原已领取 handler 寿命内有效；复制 Context 不延寿，外发前必须已成功提交原操作 checkpoint。
# 函数用途: 向投递叶提供原身份下的上传/首次发送/逐组件回执保存口。
def record_tool_operation_dispatch(
    component_id: str, *, receipt: dict[str, Any] | None = None, dispatch_started: bool = True,
) -> ToolOperationRecord:
    cell = _ACTIVE_DISPATCH.get()
    if (cell is None or not cell.active or cell.pid != os.getpid()
            or cell.thread_id != threading.get_ident()):
        raise ToolWriteContextUnavailable("original_tool_dispatch_claim_required")
    if dispatch_started and not cell.allow_dispatch:
        raise ToolWriteContextUnavailable("reconciliation_cannot_start_dispatch")
    persist = getattr(cell.request.store, "record_tool_operation_dispatch", None)
    if not callable(persist):
        raise ToolWriteContextUnavailable("operation_store_dispatch_checkpoint_missing")
    cell.record = persist(cell.record, component_id=component_id,
        first_dispatch_at=time.time() if dispatch_started else None, receipt=receipt)
    return deepcopy(cell.record)


# LLM: 原执行器在 handler 前安装，返回后撤销所有上下文副本；默认工具不调用 checkpoint 就不额外写库。
# 函数用途: 在一次已领取执行期间临时运输同一持久组件事实。
@contextmanager
def _operation_dispatch_scope(request: ToolOperationExecutionRequest, claim: ToolOperationClaim,
                              *, allow_dispatch: bool = True):
    cell = _DispatchCheckpoint(request, claim.record, os.getpid(), threading.get_ident(), allow_dispatch=allow_dispatch)
    token = _ACTIVE_DISPATCH.set(cell)
    try:
        yield cell
    finally:
        cell.active = False
        _ACTIVE_DISPATCH.reset(token)


# LLM: 领取、执行、结算全程处在重启关口内；只登记工具/操作/run/owner身份，不传参数正文，关门仍等待且中断按未启动收口。
# 函数用途: 领取、执行一次、持久化并可重放一次副作用工具调用；Gateway 安全重启排空时不让新工具开跑。
def execute_tool_operation(
    request: ToolOperationExecutionRequest,
) -> ToolHandlerOutcome:
    """Claim, execute once, persist, and replay an exact side-effect result."""

    with tool_execution_admission({
        "tool_name": str(getattr(request, "tool_name", "") or ""),
        "operation_id": str(getattr(request, "operation_id", "") or ""),
        "run_id": str(getattr(request, "run_id", "") or ""),
        "owner_id": str(getattr(request, "owner_id", "") or ""),
    }) as admitted:
        if not admitted:
            return _restart_gate_not_started(request)
        # 领取→执行→结算共用一条运行库连接（并入调用方已有作用域）；每次借用归还前结束事务，handler 期间不持事务。
        with sqlite_connection_reuse():
            return _execute_admitted_tool_operation(request)


# LLM: 仅等待中断时使用，工具未领取执行权；对象及宿主JSON同带专用reported码，保留CANCELLED分类，不绕过全局错误目录。
# 函数用途: 生成“Gateway 重启排空中、工具未开跑”的结构化结果。
def _restart_gate_not_started(request: ToolOperationExecutionRequest) -> ToolHandlerOutcome:
    result = _operation_error(
        request.tool_name,
        "CANCELLED",
        "Gateway 正在安全重启，工具在开跑前被停止，没有执行。",
        reported_error_code="GATEWAY_RESTART_DRAINING",
    )
    # 只补宿主工厂自建的拒绝JSON，不解析或信任工具返回的业务正文。
    payload = json.loads(result.output)
    payload["reported_error_code"] = result.reported_error_code
    result.output = hot_json.dumps(payload, ensure_ascii=False)
    _attach_operation_facts(result, request, status="not_started", action="gateway_restart_drain")
    return apply_tool_execution_facts(
        result,
        failure_stage=ToolFailureStage.RUNTIME_GATE,
        handler_executed=False,
    )


# LLM: 已过重启门后沿原操作领取；等价UNKNOWN返回原operation时所有核对/结算引用都绑定原编号，不新开操作。
# 函数用途: 在已准入的前提下领取、执行一次并持久化副作用工具调用。
def _execute_admitted_tool_operation(request: ToolOperationExecutionRequest) -> ToolHandlerOutcome:
    if not _operation_store_available(request.store):
        if request.store_required:
            result = _operation_error(
                request.tool_name,
                "TOOL_OPERATION_STORE_UNAVAILABLE",
                "副作用操作账本当前不可用，系统已在执行前安全停止。",
            )
            _attach_operation_facts(
                result,
                request,
                status="not_started",
                action="store_unavailable",
                diagnostic="missing_operation_store_contract",
            )
            return apply_tool_execution_facts(
                result,
                failure_stage=ToolFailureStage.PERSISTENCE,
                handler_executed=False,
            )
        return request.invoke()
    attempt = _claim_operation(request)
    if isinstance(attempt, ToolHandlerOutcome):
        return attempt
    if attempt.claim.action == "in_flight" and attempt.claim.record.operation_id != request.operation_id:
        # 同参并发只阻止新执行，不把两个独立请求改签成同一操作。原占位
        # 作为阻塞依据单列；保存失败遗留的 RUNNING 仍不能被新 call 绕过。
        result = _operation_error(request.tool_name, "TOOL_OPERATION_IN_FLIGHT",
            "同参数操作仍在执行或等待原终态，本次请求未执行，请先核对原操作。")
        result.result_envelope["blocking_operation"] = {
            "operation_id": attempt.claim.record.operation_id,
            "attempt_id": attempt.claim.record.attempt_id,
            "run_id": attempt.claim.record.run_id,
        }
        _attach_operation_facts(result, request, status="not_started", action="wait")
        return apply_tool_execution_facts(result, failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False)
    request = fast_replace(request, operation_attempt_id=attempt.claim.record.attempt_id or request.attempt_id)
    if attempt.claim.record.operation_id != request.operation_id:
        request = fast_replace(request, operation_id=attempt.claim.record.operation_id,
            idempotency_key=attempt.claim.record.idempotency_key)
    resolved = _resolve_claim(request, attempt)
    if isinstance(resolved, ToolHandlerOutcome):
        return resolved
    return _execute_claimed_operation(request, resolved)


def _operation_store_available(store: object | None) -> bool:
    return bool(
        store is not None
        and hasattr(store, "claim_tool_operation")
        and hasattr(store, "finish_tool_operation")
    )


# LLM: 原store可能已部分领取再丢回执；四类实际来源错误须先抛，不得重试或补not_started，普通冲突保持原预算。
# 函数用途: 通过唯一操作账本领取执行权并保留原holder/generation；来源未知由宿主收口。
def _claim_operation(
    request: ToolOperationExecutionRequest,
) -> _ToolOperationClaimAttempt | ToolHandlerOutcome:
    holder = new_tool_operation_holder()
    lease_seconds = max(
        _MINIMUM_LEASE_SECONDS,
        max(0, int(request.timeout_seconds or 0)) + _LEASE_GRACE_SECONDS,
    )
    lease_expires_at = time.time() + lease_seconds
    conflict_error: RuntimeConflictError | None = None
    for attempt in range(_BUSY_RETRY_ATTEMPT_COUNT + 1):
        try:
            claim = request.store.claim_tool_operation(
                ToolOperationClaimRequest(
                    owner_id=request.owner_id,
                    run_id=request.run_id,
                    task_id=request.task_id,
                    operation_id=request.operation_id,
                    tool=request.tool_name,
                    args_hash=request.args_hash,
                    idempotency_key=request.idempotency_key,
                    idempotency_scope=request.idempotency_scope,
                    idempotency_namespace=request.idempotency_namespace,
                    holder=holder,
                    lease_expires_at=lease_expires_at,
                    resource_scopes=request.resource_scopes,
                    attempt_id=request.attempt_id,
                )
            )
            conflict_error = None  # 重试成功：清除之前记录的冲突
            break
        except RuntimeStopFenced as exc:
            result = _operation_error(request.tool_name, exc.error_code, str(exc))
            _attach_operation_facts(result, request, status="not_started", action="cancelled")
            return apply_tool_execution_facts(result, failure_stage=ToolFailureStage.RUNTIME_GATE, handler_executed=False)
        except RuntimeConflictError as exc:
            raise_if_transport_uncertain(exc)
            if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
                raise
            # S-D1: 锁冲突是瞬态并发语义——有界短重试（0.5s/1s/2s），
            # 重试耗尽才映射为 BUSY_CONFLICT（高频派工不再整批失败）。
            conflict_error = exc
            if attempt >= _BUSY_RETRY_ATTEMPT_COUNT:
                break
            time.sleep(_BUSY_RETRY_DELAYS[attempt])
        except Exception as exc:  # noqa: BLE001 - authoritative store failures fail closed
            raise_if_transport_uncertain(exc)
            if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
                raise
            authority_missing = isinstance(exc, AuthorityContextMissing)
            result = _operation_error(
                request.tool_name,
                "TOOL_AUTHORITY_CONTEXT_MISSING"
                if authority_missing
                else "TOOL_OPERATION_STORE_UNAVAILABLE",
                "MANAGED 权威链缺失，无法建立执行占位，工具没有运行。"
                if authority_missing
                else "副作用操作账本无法建立执行占位，工具没有运行。",
            )
            _attach_operation_facts(
                result,
                request,
                status="not_started",
                action="authority_missing" if authority_missing else "store_unavailable",
                diagnostic=type(exc).__name__,
                storage_error=exc,
            )
            return apply_tool_execution_facts(
                result,
                failure_stage=ToolFailureStage.PERSISTENCE,
                handler_executed=False,
            )
    if conflict_error is not None:
        # WRITE-03(2026-08-15 真机): 执行权/资源锁冲突是可预期并发语义(另一执行者
        # 持有锁/attempt 已换代), 不是"账本不可用"——映射为可重试冲突码, 避免把
        # 并发冲突误报成存储故障(子代理场景真机 UNAVAILABLE 掩盖了真实语义)。
        # S-D1 延伸：已做有界短重试仍冲突才到这里。
        exc = conflict_error
        result = _operation_error(
            request.tool_name,
            "TOOL_OPERATION_BUSY_CONFLICT",
            f"工具执行冲突（另一执行者正在处理同一操作，已重试 {_BUSY_RETRY_ATTEMPT_COUNT} 次仍冲突）: {exc}",
            reported_error_code="TOOL_OPERATION_BUSY_CONFLICT",
        )
        _attach_operation_facts(
            result,
            request,
            status="not_started",
            action="busy_conflict",
            diagnostic=type(exc).__name__,
        )
        return apply_tool_execution_facts(
            result,
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    return _ToolOperationClaimAttempt(
        claim=claim,
        holder=holder,
        lease_expires_at=lease_expires_at,
    )


# LLM: 重放与宿主终态查询共用纯投影；只有此已领取分支发送原结算通知，不能重新执行 handler。
# 函数用途: 按原操作领取结果选择执行、只读重放或未知核对。
def _resolve_claim(
    request: ToolOperationExecutionRequest,
    attempt: _ToolOperationClaimAttempt,
) -> ToolOperationClaim | ToolHandlerOutcome:
    claim = attempt.claim
    if claim.action == "replay":
        result = replay_completed_tool_operation(claim.record)
        if result.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN":
            _attach_operation_facts(
                result,
                request,
                status="unknown",
                action="reconcile",
                diagnostic="terminal_result_unreadable",
            )
            return apply_tool_execution_facts(
                result,
                failure_stage=ToolFailureStage.EFFECT_RECONCILIATION,
                handler_executed=False,
            )
        _attach_operation_facts(
            result,
            fast_replace(request, run_id=claim.record.run_id, task_id=claim.record.task_id,
                    operation_attempt_id=claim.record.attempt_id, operation_id=claim.record.operation_id),
            status=claim.record.status,
            action="replay",
            replayed=True,
        )
        # 仅重放历史终态，本轮没有触发或结算原操作。
        _notify_operation_settled(
            request,
            status=claim.record.status,
            source_ref=result.effect_source_ref,
            replayed=True,
        )
        return result
    if claim.action == "execute":
        return claim
    if claim.action == "unknown":
        if (request.idempotency_scope == 'business' and claim.record.run_id != request.run_id
                and request.reconcile is None):
            # 新执行轮没有原unknown的结算权；仅保留原操作引用，禁止借新attempt重开。
            return _unknown_claim_result(fast_replace(request, run_id=claim.record.run_id,
                task_id=claim.record.task_id, operation_attempt_id=claim.record.attempt_id,
                operation_id=claim.record.operation_id, reconcile=None), claim,
                diagnostic='business_item_original_outcome_unknown')
        return _reconcile_unknown_operation(request, attempt)
    code, message, action = _claim_block_contract(claim.action)
    result = _operation_error(request.tool_name, code, message)
    _attach_operation_facts(
        result,
        request,
        status=claim.record.status,
        action=action,
        diagnostic=claim.reason if claim.reason else claim.action,
    )
    return apply_tool_execution_facts(
        result,
        failure_stage=ToolFailureStage.EFFECT_RECONCILIATION,
        handler_executed=False,
    )


# LLM: 核对在原独占claim中执行；跨attempt只读标记禁止safe_to_retry重开，只有带证据的终态可结算。
# 函数用途: 调用原工具有界核对并CAS保存终态，UNKNOWN和失败核对不触发重执行。
# LLM: 原claim内核对，reconciliation_only仍禁重做；实际来源错误先抛并保UNKNOWN/核对租约，不按异常码推断安全。
# 函数用途: 按原证据核对未知操作，来源未核实时不释放后偷偷重开。
def _reconcile_unknown_operation(
    request: ToolOperationExecutionRequest,
    attempt: _ToolOperationClaimAttempt,
) -> ToolOperationClaim | ToolHandlerOutcome:
    claim = attempt.claim
    if request.reconcile is None:
        return _unknown_claim_result(request, claim, diagnostic=claim.reason or "no_reconciler")
    claimed = _claim_unknown_reconciliation(request, attempt)
    if isinstance(claimed, ToolHandlerOutcome):
        return claimed
    attempt = claimed
    claim = attempt.claim
    try:
        # 核对只能在原核对 holder/generation 内补收据，不能首次发送或重发。
        # 异常前已经耐久追加的事实仍留在原操作，不因核对失败丢掉。
        with _operation_dispatch_scope(request, claim, allow_dispatch=False) as dispatch:
            try:
                reconciliation = request.reconcile(claim.record)
            finally:
                claim = replace(claim, record=dispatch.record)
                attempt = fast_replace(attempt, claim=claim)
    except Exception as exc:  # noqa: BLE001 - reconciliation is read-only and must fail closed
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
            raise
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(
            request,
            claim,
            diagnostic=f"reconciler_failed:{type(exc).__name__}",
        )
    outcome = str(reconciliation.outcome or "").strip().lower()
    source_ref = str(reconciliation.source_ref or "").strip()
    if outcome not in {
        "succeeded",
        "failed",
        "not_started",
        "safe_to_retry",
        "unknown",
    }:
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(
            request,
            claim,
            diagnostic=f"invalid_reconciliation_outcome:{outcome or 'empty'}",
        )
    if outcome == "unknown":
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(
            request,
            claim,
            diagnostic=str(reconciliation.reason or claim.reason or "still_unknown"),
            source_ref=source_ref,
        )
    if not source_ref:
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(
            request,
            claim,
            diagnostic="reconciliation_source_ref_missing",
        )
    if outcome in {"not_started", "safe_to_retry"}:
        if claim.record.reconciliation_only:
            _release_unknown_reconciliation(request, attempt)
            return _unknown_claim_result(request, claim, diagnostic="reconciliation_only_no_reexecute", source_ref=source_ref)
        return _reopen_unknown_operation(
            request,
            attempt,
            source_ref=source_ref,
            reconciliation_outcome=outcome,
        )
    return _settle_reconciled_operation(
        request,
        attempt,
        reconciliation,
        source_ref=source_ref,
    )


# LLM: A terminal reconciliation result becomes authoritative only after the same exact
# reconciliation holder/generation settles the operation store. Persistence failure stays UNKNOWN.
# 函数用途: 校验核对结果并把已证明的成功或失败终态写回权威操作账本。
# LLM: 终态仍由原holder/generation CAS决定；实际typed来源故障不能被普通失败清理或回退回执掩盖。
# 函数用途: 将有证据的核对终态写入原账本，未结传播且不伪造结算。
def _settle_reconciled_operation(
    request: ToolOperationExecutionRequest,
    attempt: _ToolOperationClaimAttempt,
    reconciliation: ToolOperationReconciliation,
    *,
    source_ref: str,
) -> ToolHandlerOutcome:
    claim = attempt.claim
    outcome = str(reconciliation.outcome or "").strip().lower()
    reconciled_result = reconciliation.result
    if reconciled_result is None or reconciled_result.ok != (outcome == "succeeded"):
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(
            request,
            claim,
            diagnostic="reconciliation_result_mismatch",
        )
    if not reconciled_result.ok and not reconciled_result.effect_outcome:
        # 终态核对自带权威来源引用，明确的 failed 核对即为已知失败。
        reconciled_result.effect_outcome = "failed"
    terminal_status = _operation_status_for_result(reconciled_result)
    if terminal_status == TOOL_OPERATION_UNKNOWN:
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(request, claim, diagnostic="reconciliation_effect_unconfirmed", source_ref=source_ref)
    reconciled_result.effect_source_ref = (
        reconciled_result.effect_source_ref or source_ref
    )
    if not isinstance(getattr(reconciled_result, "result_envelope", None), dict):
        reconciled_result.result_envelope = {}
    reconciled_result.result_envelope.update(first_dispatch_at=claim.record.first_dispatch_at,
        component_receipts=clone_json_value(claim.record.component_receipts))
    apply_tool_execution_facts(reconciled_result, handler_executed=False)
    if not reconciled_result.ok:
        apply_tool_execution_facts(
            reconciled_result,
            failure_stage=ToolFailureStage.EFFECT_RECONCILIATION,
        )
    _attach_operation_facts(
        reconciled_result,
        request,
        status=terminal_status,
        action="reconciled",
        replayed=True,
        source_ref=source_ref,
    )
    try:
        settled = request.store.finish_tool_operation(
            ToolOperationCompletionRequest(
                owner_id=claim.record.owner_id,
                run_id=claim.record.run_id,
                operation_id=claim.record.operation_id,
                holder_id=claim.record.holder_id,
                generation=claim.record.generation,
                status=terminal_status,
                result=_result_payload(reconciled_result, request.settled_effect_outcome, redacted_input=request.redacted_input),
                error_code=reconciled_result.error_code,
            )
        )
    except Exception as exc:  # noqa: BLE001 - unknown remains authoritative on any store race
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
            raise
        _release_unknown_reconciliation(request, attempt)
        return _unknown_claim_result(
            request,
            claim,
            diagnostic=f"reconciliation_persistence_failed:{type(exc).__name__}",
            source_ref=source_ref,
        )
    reconciled_result.settled_at = getattr(settled, "completed_at", None) or None
    _notify_operation_settled(
        request,
        status=terminal_status,
        source_ref=source_ref,
        replayed=True,
    )
    return reconciled_result


# LLM: Reconciliation handlers may persist receipts, so UNKNOWN inspection is itself an exclusive
# operation. A store without this atomic contract must fail closed instead of falling back to an
# in-process mutex that cannot protect two Gateways/TUIs.
# 函数用途: 通过权威 operation store 原子领取未知副作用的核对权。
# LLM: 沿原独占核对claim携authority_attempt/task/tool/args；实际typed失败保原对象和未知，不新造回执或授权。
# 函数用途: 用原账本领取UNKNOWN的只读核对权，不以进程锁替代跨进程事实。
def _claim_unknown_reconciliation(
    request: ToolOperationExecutionRequest,
    attempt: _ToolOperationClaimAttempt,
) -> _ToolOperationClaimAttempt | ToolHandlerOutcome:
    claim_reconciliation = getattr(
        request.store,
        "claim_tool_operation_reconciliation",
        None,
    )
    if not callable(claim_reconciliation):
        return _unknown_claim_result(
            request,
            attempt.claim,
            diagnostic="operation_store_reconciliation_claim_missing",
        )
    claim_request = _reconciliation_claim_request(attempt, request)
    try:
        claimed = claim_reconciliation(claim_request)
    except Exception as exc:  # noqa: BLE001 - claim authority failure leaves UNKNOWN unchanged
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
            raise
        return _unknown_claim_result(
            request,
            attempt.claim,
            diagnostic=f"reconciliation_claim_failed:{type(exc).__name__}",
        )
    if claimed.action != "reconcile":
        return _unknown_claim_result(
            request,
            claimed,
            diagnostic=claimed.reason or f"reconciliation_claim_{claimed.action}",
        )
    return _ToolOperationClaimAttempt(
        claim=ToolOperationClaim("unknown", claimed.record, attempt.claim.reason),
        holder=attempt.holder,
        lease_expires_at=attempt.lease_expires_at,
    )


# LLM: Only the exact reconciliation holder/generation may release. A release race is diagnostic;
# it never grants execution and never replaces a terminal fact written by another process.
# 函数用途: 核对仍无终态或异常时尽力释放权威核对租约。
# LLM: 普通释放故障仍尽力记录；实际四类来源拒绝直接上抛，保原UNKNOWN和真实租约，不伪称已释放。
# 函数用途: 按原holder/generation释放核对权，来源未结交由原宿主处理。
def _release_unknown_reconciliation(
    request: ToolOperationExecutionRequest,
    attempt: _ToolOperationClaimAttempt,
) -> None:
    release = getattr(request.store, "release_tool_operation_reconciliation", None)
    if not callable(release):
        return
    try:
        release(_reconciliation_claim_request(attempt, request))
    except Exception as exc:  # noqa: BLE001 - UNKNOWN and lease expiry remain the safe fallback
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
            raise
        logger.warning("tool operation reconciliation release failed", exc_info=True)


# LLM: claim/release携同一holder/generation/lease及真实当前attempt；跨attempt只读接管不能据此重执行。
# 函数用途: 从当前 UNKNOWN claim 构造核对租约请求。
def _reconciliation_claim_request(
    attempt: _ToolOperationClaimAttempt,
    request: ToolOperationExecutionRequest,
) -> ToolOperationReconciliationClaimRequest:
    record = attempt.claim.record
    return ToolOperationReconciliationClaimRequest(
        owner_id=record.owner_id,
        run_id=record.run_id,
        operation_id=record.operation_id,
        expected_generation=record.generation,
        holder=attempt.holder,
        lease_expires_at=attempt.lease_expires_at,
        authority_attempt_id=request.attempt_id, task_id=request.task_id,
        tool_name=request.tool_name, args_hash=request.args_hash,
    )


# LLM: 仅原证据和CAS可重开；来源typed异常不能包装为普通失败再诱发重试，reconciliation_only上界仍在调用方。
# 函数用途: 依原核对结论尝试重开同一业务操作，不为未知补新权限。
def _reopen_unknown_operation(
    request: ToolOperationExecutionRequest,
    attempt: _ToolOperationClaimAttempt,
    *,
    source_ref: str,
    reconciliation_outcome: str,
) -> ToolOperationClaim | ToolHandlerOutcome:
    record = attempt.claim.record
    reopen = getattr(request.store, "reopen_tool_operation_after_reconciliation", None)
    if not callable(reopen):
        return _unknown_claim_result(
            request,
            attempt.claim,
            diagnostic="operation_store_reopen_contract_missing",
        )
    reconciliation_result = _reopened_operation_result(
        request,
        source_ref=source_ref,
        reconciliation_outcome=reconciliation_outcome,
    )
    try:
        reopened = reopen(
            ToolOperationReopenRequest(
                owner_id=record.owner_id,
                run_id=record.run_id,
                operation_id=record.operation_id,
                expected_generation=record.generation,
                holder=attempt.holder,
                lease_expires_at=attempt.lease_expires_at,
                source_ref=source_ref,
                reconciliation_result=_result_payload(reconciliation_result, request.settled_effect_outcome, redacted_input=request.redacted_input),
            )
        )
    except Exception as exc:  # noqa: BLE001 - a competing reconciliation must win atomically
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
            raise
        return _unknown_claim_result(
            request,
            attempt.claim,
            diagnostic=f"operation_reopen_failed:{type(exc).__name__}",
        )
    return ToolOperationClaim("execute", reopened, source_ref)


def _reopened_operation_result(
    request: ToolOperationExecutionRequest,
    *,
    source_ref: str,
    reconciliation_outcome: str,
) -> ToolHandlerOutcome:
    retry_safe = reconciliation_outcome == "safe_to_retry"
    result = ToolHandlerOutcome(
        request.tool_name,
        False,
        hot_json.dumps(
            {
                "ok": False,
                "error": (
                    "目标系统声明同一幂等键可安全重放；同一操作已原子重开。"
                    if retry_safe
                    else "目标系统已证明此前操作未开始；同一操作已原子重开。"
                ),
                "error_code": "TOOL_OPERATION_OUTCOME_UNKNOWN",
            },
            ensure_ascii=False,
        ),
        error_code="TOOL_OPERATION_OUTCOME_UNKNOWN",
        effect_outcome="unknown",
        effect_source_ref=source_ref,
        failure_stage=ToolFailureStage.EFFECT_RECONCILIATION.value,
    )
    _attach_operation_facts(
        result,
        request,
        status="running",
        action=(
            "reopened_after_safe_retry_reconciliation"
            if retry_safe
            else "reopened_after_reconciliation"
        ),
        source_ref=source_ref,
    )
    return result


# LLM: 本次调用被未知记录拦下、handler 没有执行（effect_outcome=not_started），错误码保持 TOOL_OPERATION_OUTCOME_UNKNOWN
#   防重做；reported_error_code 必须带出上一次的原始结论（第一个不是通用未知码的码），不能被通用码覆盖。
# 函数用途: 生成"上次结果未知、本次不重做"的结构化回执，并保留上次的原始错误结论供排障。
def _unknown_claim_result(
    request: ToolOperationExecutionRequest,
    claim: ToolOperationClaim,
    *,
    diagnostic: str,
    source_ref: str = "",
) -> ToolHandlerOutcome:
    prior = _result_from_record(claim.record)
    # 原始结论优先：按"上一次提供方回报的 reported_error_code → 上一次的 error_code → 记录上的 error_code"取第一个
    # 不是通用未知码的值；都没有才用通用未知码。旧逻辑在上一次已是未知码时直接取记录码，把原始结论覆盖掉了。
    reported = next(
        (code for code in (prior.reported_error_code, prior.error_code, claim.record.error_code)
         if code and code != "TOOL_OPERATION_OUTCOME_UNKNOWN"),
        "TOOL_OPERATION_OUTCOME_UNKNOWN",
    )
    # 本次未执行(claim 拦截,handler 没被调用)是明确事实——不能算「本次结果未知」。
    # effect_outcome=not_started 让 executor 的最终归档(status=failed)与模型看到的
    # 语义一致:「上次执行可能已生效,本次没跑且不重做」;错误码保持 OUTCOME_UNKNOWN
    # 防重做契约不变。prior_effect_outcome 是上次结果的旁证,不篡改历史记录。
    result = _operation_error(
        request.tool_name,
        "TOOL_OPERATION_OUTCOME_UNKNOWN",
        "此前执行可能已经产生副作用，但目标系统尚未给出可证明的终态；本次调用未执行，系统不会自动重做，请人工核验目标系统状态。",
        reported_error_code=reported,
    )
    if prior.next_action:
        result.next_action = prior.next_action
    if not isinstance(getattr(result, "result_envelope", None), dict):
        result.result_envelope = {}
    result.source_effect = source_effect_facts(prior.source_effect)
    result.result_envelope["reported_tool_result"] = _reported_tool_result_facts(prior)
    result.result_envelope.update(first_dispatch_at=claim.record.first_dispatch_at,
        component_receipts=clone_json_value(claim.record.component_receipts))
    result.result_envelope["prior_effect_outcome"] = (
        prior.effect_outcome or claim.record.status
    )
    _attach_operation_facts(
        result,
        request,
        status="unknown",
        action="reconcile",
        diagnostic=diagnostic,
        source_ref=source_ref or prior.effect_source_ref,
    )
    return apply_tool_execution_facts(
        result,
        failure_stage=ToolFailureStage.EFFECT_RECONCILIATION,
        handler_executed=False,
    )


def _claim_block_contract(action: str) -> tuple[str, str, str]:
    contracts = {
        "in_flight": (
            "TOOL_OPERATION_IN_FLIGHT",
            "同一次副作用操作仍在执行，系统没有启动第二份。",
            "wait",
        ),
        "unknown": (
            "TOOL_OPERATION_OUTCOME_UNKNOWN",
            "此前执行可能已经产生副作用，但没有保存终态；为防止重复，系统不会自动重做。",
            "reconcile",
        ),
        "conflict": (
            "TOOL_OPERATION_IDENTITY_CONFLICT",
            "同一操作身份被用于不同的结构化调用，系统已拒绝执行。",
            "repair_identity",
        ),
    }
    return contracts.get(
        action,
        (
            "TOOL_OPERATION_STORE_UNAVAILABLE",
            "副作用操作账本返回了无法识别的执行状态，工具没有运行。",
            "invalid_claim",
        ),
    )


# LLM: invoke 后的提供方结果只有在权威 operation store 持久化终态后才可作为成功事实。
# 函数用途: 执行已占位的副作用工具、保存终态；保存失败时返回未知且不允许自动重做。
# LLM: 仅在原execute领取后运输request/claim共同寿命，长handler不持短写门；typed未结不finish/清责任，终态仍由原store接受。
# 函数用途: 执行一次已领取工具并保存结果；原短写回调在handler返回后失效。
def _execute_claimed_operation(
    request: ToolOperationExecutionRequest,
    claim: ToolOperationClaim,
) -> ToolHandlerOutcome:
    with tool_write_claim_scope(request, claim), _operation_dispatch_scope(request, claim) as dispatch:
        result = _invoke_with_lease_renewal(request, claim)
        result.settled_at = None  # 只有原操作提交回执能确认写入的结算时刻。
    try:
        if not isinstance(getattr(result, "result_envelope", None), dict):
            result.result_envelope = {}
        result.result_envelope.update(first_dispatch_at=dispatch.record.first_dispatch_at,
            component_receipts=clone_json_value(dispatch.record.component_receipts))
        operation_status = _operation_status_for_result(result)
        unknown_reason = ""
        if operation_status == TOOL_OPERATION_UNKNOWN:
            result = _unknown_outcome_result(request, result)
            unknown_reason = (
                f"effect_outcome_unknown:{result.reported_error_code or result.error_code}"
            )
        action = (
            "executed_after_reconciliation"
            if claim.reason
            else ("reconcile" if operation_status == TOOL_OPERATION_UNKNOWN else "executed")
        )
        result.effect_source_ref = result.effect_source_ref or claim.reason
        _attach_operation_facts(
            result,
            request,
            status=operation_status,
            action=action,
            source_ref=claim.reason,
        )
        try:
            settled = request.store.finish_tool_operation(
                ToolOperationCompletionRequest(
                    owner_id=claim.record.owner_id,
                    run_id=claim.record.run_id,
                    operation_id=claim.record.operation_id,
                    holder_id=claim.record.holder_id,
                    generation=claim.record.generation,
                    status=operation_status,
                    result=_result_payload(result, request.settled_effect_outcome, redacted_input=request.redacted_input),
                    error_code=result.error_code,
                    unknown_reason=unknown_reason,
                )
            )
        except Exception as exc:  # noqa: BLE001 - effect already happened; never invite retry
            raise_if_transport_uncertain(exc)
            if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable, ToolCancelled, InterruptedError, KeyboardInterrupt)):
                raise
            # LLM: 工具返回值只是提供方报告；权威账本没有保存终态时，成功与否都必须降级为 unknown，
            # 否则模型会把“提供方说成功”误当成可恢复、可收口的机器事实。
            # 函数用途: 返回不可自动重试的未知结果，同时只保留原结果的安全结构化旁证。
            result = _completion_persistence_unknown_result(
                request,
                result,
            )
            _attach_operation_facts(
                result,
                request,
                status="unknown",
                action="completion_persistence_failed",
                diagnostic=type(exc).__name__,
                storage_error=exc,
            )
            return result
        if operation_status in TOOL_OPERATION_TERMINAL_STATUSES:
            result.settled_at = getattr(settled, "completed_at", None) or None
        if operation_status in {TOOL_OPERATION_SUCCEEDED, TOOL_OPERATION_FAILED}:
            _notify_operation_settled(
                request,
                status=operation_status,
                source_ref=result.effect_source_ref,
                replayed=False,
            )
        return result
    except Exception as exc:
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable, ToolCancelled, InterruptedError, KeyboardInterrupt)):
            raise
        diagnostic = type(exc).__name__
        fallback = ToolHandlerOutcome(
            request.tool_name,
            False,
            hot_json.dumps({"ok": False, "error": f"coordinator post-execution failed: {diagnostic}"}, ensure_ascii=False),
            error_code="INTERNAL_ERROR",
            effect_outcome="unknown",
            failure_stage=ToolFailureStage.EXECUTION.value,
            handler_executed=True,
            next_action="请核对原工具操作是否已生效，确认前不要重复执行。",
        )
        storage_error = exc
        try:
            request.store.finish_tool_operation(
                ToolOperationCompletionRequest(
                    owner_id=claim.record.owner_id,
                    run_id=claim.record.run_id,
                    operation_id=claim.record.operation_id,
                    holder_id=claim.record.holder_id,
                    generation=claim.record.generation,
                    status=TOOL_OPERATION_UNKNOWN,
                    result=_result_payload(fallback, redacted_input=request.redacted_input),
                    error_code=fallback.error_code,
                    unknown_reason=f"coordinator_post_execution_error:{diagnostic}",
                )
            )
        except Exception as persist_error:  # noqa: BLE001 - 任一已执行事实都不能因结算故障变成可重试。
            raise_if_transport_uncertain(persist_error)
            if isinstance(persist_error, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable,
                                          ToolWriteContextUnavailable, ToolCancelled, InterruptedError)):
                raise
            storage_error = persist_error
            fallback.result_envelope["persistence_exception_type"] = type(persist_error).__name__
        _attach_operation_facts(
            fallback,
            request,
            status=TOOL_OPERATION_UNKNOWN,
            action="coordinator_post_execution_failed",
            diagnostic=diagnostic,
            storage_error=storage_error,
        )
        return fallback


# LLM: Recovery cleanup is strictly downstream of authoritative terminal persistence. Hook
# failures are private maintenance debt and must never rewrite a result that is already durable.
# 函数用途: 尽力通知工具“操作账本已经结算”，用于清掉 shell 等工具的临时恢复清单。
# LLM: 只在真实终态已持久化后通知；普通清理故障尽力记录，actual来源错误可报告但绝不回滚或重复settle。
# 函数用途: 通知工具清理已结操作的恢复资料，保留原账本终态。
def _notify_operation_settled(
    request: ToolOperationExecutionRequest,
    *,
    status: str,
    source_ref: str,
    replayed: bool,
) -> None:
    if request.on_settled is None:
        return
    try:
        request.on_settled(
            ToolOperationSettlementContext(
                owner_id=request.owner_id,
                run_id=request.run_id,
                task_id=request.task_id,
                operation_id=request.operation_id,
                tool_name=request.tool_name,
                args_hash=request.args_hash,
                idempotency_key=request.idempotency_key,
                idempotency_scope=request.idempotency_scope,
                status=status,
                source_ref=source_ref,
                replayed=replayed,
            )
        )
    except Exception as exc:  # noqa: BLE001 - terminal operation authority is already persisted
        raise_if_transport_uncertain(exc)
        if isinstance(exc, (BoundedCallExitUnconfirmedError, RequestExecutionContextUnavailable, ToolWriteContextUnavailable)):
            raise
        logger.warning("tool operation settlement cleanup failed", exc_info=True)


# LLM: 权威终态写入失败后绝不能继续返回 ok=true；原工具报告只作为旁证，不能恢复执行权。
# 函数用途: 把已调用工具的结果转换为不可自动重试的 unknown，并保留最小安全报告字段。
def _completion_persistence_unknown_result(
    request: ToolOperationExecutionRequest,
    reported: ToolHandlerOutcome,
) -> ToolHandlerOutcome:
    envelope = dict(reported.result_envelope or {})
    envelope["reported_tool_result"] = _reported_tool_result_facts(reported)
    return ToolHandlerOutcome(
        tool=request.tool_name,
        ok=False,
        output=hot_json.dumps(
            {
                "ok": False,
                "error": (
                    "工具已经返回，但权威副作用账本未能保存终态；"
                    "操作可能已经生效，系统已阻止自动重做。"
                ),
                "error_code": "TOOL_OPERATION_OUTCOME_UNKNOWN",
                "reported_ok": reported.ok,
            },
            ensure_ascii=False,
        ),
        call_id=reported.call_id,
        result_envelope=envelope,
        error_code="TOOL_OPERATION_OUTCOME_UNKNOWN",
        reported_error_code=reported.reported_error_code or reported.error_code,
        effect_outcome="unknown",
        effect_source_ref=reported.effect_source_ref,
        source_effect=reported.source_effect,
        next_action=reported.next_action,
        handler_executed=reported.handler_executed,
        failure_stage=ToolFailureStage.PERSISTENCE.value,
        duration_ms=reported.duration_ms,
    )


# LLM: 续租线程只运输同一活context/claim；actual异常槽只回传原对象，不是状态账；handler已有typed优先保原物理身份，否则原join后抛槽，普通故障不改结果。
# 函数用途: 执行长handler并沿原周期续租；不因线程或来源未知清掉原操作责任。
_RENEWAL_UNCERTAIN_ERRORS = (
    RequestExecutionOutcomeUncertainError,
    BoundedCallExitUnconfirmedError,
    RequestExecutionContextUnavailable,
    ToolWriteContextUnavailable,
)


class _ToolLeaseRenewal:
    """共享时钟仅派发；真正续租仍在原操作上下文中串行执行。"""

    def __init__(self, renew, record, owner_root: Path | None) -> None:
        self.renew = renew
        self.record = record
        self.owner_key = owner_root if owner_root is not None else record.owner_id
        self.context = copy_context()
        remaining = max(0.0, float(record.lease_expires_at or 0) - time.time())
        self.interval = max(0.5, remaining / 2.0)
        self.gate = threading.Lock()
        self.pending = None
        self.active = None
        self.stopped = False
        self.retry = RenewalRetryBudget()

    def _schedule_locked(self, delay: float) -> None:
        self.pending = DeferredCall(self._submit)
        LEASE_TICKS.start(self.pending, delay)

    def start(self) -> None:
        with self.gate:
            self._schedule_locked(self.interval)

    def _submit(self) -> None:
        with self.gate:
            self.pending = None
            if self.stopped:
                return
            try:
                self.active = try_submit_renewal(
                    self.owner_key, self.context.copy().run, self._tick,
                )
            except (RuntimeError, OSError):
                logger.warning("tool operation lease renewal dispatch stopped", exc_info=True)
                return
            if self.active is None:
                self._schedule_locked(self.retry.next_delay(self.interval))

    def _tick(self) -> BaseException | None:
        from ..io.sqlite_pool import sqlite_capacity_class

        # 领取 Future 和停止可能交错，只有经过本闸门才允许访问原权威。
        with self.gate:
            if self.stopped:
                return None
        record = self.record
        try:
            # 工具恢复其原 claim Context 后再标记，避免嵌套 Context.run 覆盖共享 worker 的标记。
            with sqlite_capacity_class("renewal"):
                self.renew(
                    operation_id=record.operation_id,
                    holder_id=record.holder_id,
                    lease_expires_at=time.time() + self.interval * 2 + 5,
                    owner_id=record.owner_id,
                    run_id=record.run_id,
                )
        except _RENEWAL_UNCERTAIN_ERRORS as error:
            return error
        except Exception:  # noqa: BLE001 - 普通续租失败后让原租约自然过期
            logger.warning("tool operation lease renewal stopped", exc_info=True)
        else:
            with self.gate:
                if not self.stopped:
                    self.retry.reset()
                    self._schedule_locked(self.interval)
        return None

    def stop(self) -> BaseException | None:
        with self.gate:
            self.stopped = True
            if self.pending is not None:
                self.pending.cancel()
                self.pending = None
            active, self.active = self.active, None
        if active is None or active.cancel():
            return None
        try:
            return active.result(timeout=5)
        except FutureTimeoutError:
            logger.warning("tool operation lease renewal is still in flight after handler exit")
            return None


def _invoke_with_lease_renewal(
    request: ToolOperationExecutionRequest,
    claim: ToolOperationClaim,
) -> ToolHandlerOutcome:
    renew = getattr(request.store, "renew_tool_operation_lease", None)
    if not callable(renew):
        return request.invoke()
    renewal = _ToolLeaseRenewal(renew, claim.record, request.renewal_owner_root)
    renewal.start()
    primary_uncertain = None
    try:
        return request.invoke()
    except _RENEWAL_UNCERTAIN_ERRORS as error:
        primary_uncertain = error
        raise
    finally:
        renewal_error = renewal.stop()
        if renewal_error is not None:
            if primary_uncertain is None:
                raise renewal_error
            # 原 handler 的物理身份优先，续租未结仅补原异常链。
            if primary_uncertain.__context__ is None and renewal_error is not primary_uncertain:
                primary_uncertain.__context__ = renewal_error


def _operation_status_for_result(result: ToolHandlerOutcome) -> str:
    settlement = classify_effect_settlement(
        result.handler_executed, result.effect_outcome, "succeeded" if result.ok else "unknown",
    )
    return operation_status_for_settlement(settlement, ok=result.ok)


def _bounded_unknown_output_preview(raw: object) -> str:
    """保留失败输出头 800 字与尾 1200 字，并在长 JSON 结果中优先前置报错字段。"""
    text = str(raw or "")
    if len(text) <= 2000:
        return text
    candidate = text
    if text.lstrip().startswith("{"):
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        diagnostic_keys = (
            "ok",
            "exit_code",
            "error_code",
            "error",
            "stderr",
            "stderr_preview",
            "traceback",
            "error_message",
            "message",
            "reason",
        )
        trigger_keys = diagnostic_keys[3:]
        if isinstance(parsed, dict) and any(parsed.get(k) for k in trigger_keys):
            tail_keys = {k: v for k, v in parsed.items() if k not in diagnostic_keys}
            tail_size = len(hot_json.dumps(tail_keys, ensure_ascii=False)) if tail_keys else 0
            head_dict = {}
            for key in diagnostic_keys:
                if key not in parsed:
                    continue
                val = parsed[key]
                if isinstance(val, str) and len(val) > 700 and tail_size > 1200:
                    val = f"{val[:200]}...[omitted {len(val) - 650} chars]...{val[-450:]}"
                head_dict[key] = val
            candidate = hot_json.dumps({**head_dict, **tail_keys}, ensure_ascii=False)
            if len(candidate) <= 2000:
                return candidate
    return f"{candidate[:800]}\n...[omitted {len(candidate) - 2000} chars]...\n{candidate[-1200:]}"


def _unknown_outcome_result(
    request: ToolOperationExecutionRequest,
    reported: ToolHandlerOutcome,
) -> ToolHandlerOutcome:
    reported_code = (
        reported.reported_error_code
        or reported.error_code
        or "UNKNOWN_ERROR"
    )
    envelope = dict(reported.result_envelope or {})
    envelope["reported_tool_result"] = _reported_tool_result_facts(reported)
    # 2026-08-15 3×3 cell1 真机: COMMAND_FAILED(写命令失败, handler 真实执行
    # 过)被 UNKNOWN 包装时原始失败输出被丢弃——模型拿不到编译错误文本无法
    # 修复, 任务 failed 死路。给模型的 output 保留有界摘要(头尾截取防大正文/
    # 密钥同时保留末尾 traceback/exit code), 模型可见失败原因; 账本侧保持
    # 不含 output 的安全归档不变。
    reported_preview = _bounded_unknown_output_preview(reported.output)
    return ToolHandlerOutcome(
        tool=request.tool_name,
        ok=False,
        output=hot_json.dumps(
            {
                "ok": False,
                "error": "工具调用已结束等待，但副作用是否完成仍不确定；系统已阻止自动重做。",
                "error_code": "TOOL_OPERATION_OUTCOME_UNKNOWN",
                "reported_error_code": reported_code,
                "reported_output_preview": reported_preview,
            },
            ensure_ascii=False,
        ),
        call_id=reported.call_id,
        result_envelope=envelope,
        error_code="TOOL_OPERATION_OUTCOME_UNKNOWN",
        reported_error_code=reported_code,
        effect_outcome="unknown",
        effect_source_ref=reported.effect_source_ref,
        source_effect=reported.source_effect,
        next_action=reported.next_action,
        handler_executed=reported.handler_executed,
        failure_stage=ToolFailureStage.EFFECT_RECONCILIATION.value,
        duration_ms=reported.duration_ms,
    )


# LLM: reported_tool_result 只保存类型化旁证，不复制可能含密钥或大正文的工具 output。
# 函数用途: 为 timeout 与账本终态写入失败生成同一份安全、可归档的原始结果摘要。
def _reported_tool_result_facts(
    reported: ToolHandlerOutcome,
) -> dict[str, object]:
    return {
        "ok": reported.ok,
        **({"source_effect": source_effect_facts(reported.source_effect)} if reported.source_effect else {}),
        **({"next_action": reported.next_action} if reported.next_action else {}),
        "error_code": reported.error_code,
        "reported_error_code": reported.reported_error_code,
        "effect_outcome": reported.effect_outcome,
        "effect_source_ref": reported.effect_source_ref,
        "handler_executed": reported.handler_executed,
        "failure_stage": reported.failure_stage,
        "duration_ms": reported.duration_ms,
    }


def _tool_execution_facts(result: ToolHandlerOutcome) -> dict[str, object]:
    facts: dict[str, object] = {
        "handler_executed": result.handler_executed,
        "duration_ms": result.duration_ms,
    }
    if result.failure_stage:
        facts["failure_stage"] = result.failure_stage
    return facts


def _result_payload(
    result: ToolHandlerOutcome,
    settled_effect_outcome: str = "",
    *,
    redacted_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_redacted = {}
    if isinstance(redacted_input, dict):
        resolved_redacted = clone_json_value(redacted_input)
    elif isinstance(result.result_envelope, dict) and isinstance(result.result_envelope.get("redacted_input"), dict):
        resolved_redacted = clone_json_value(result.result_envelope["redacted_input"])
    effect_outcome = (
        settled_effect_outcome
        if (result.ok and not result.effect_outcome)
        else result.effect_outcome
    )
    return {
        "schema_version": _RESULT_SCHEMA,
        "result_ref": _operation_result_ref(result),
        "tool": result.tool,
        "ok": result.ok,
        "output": result.output,
        "call_id": result.call_id,
        "result_envelope": dict(result.result_envelope or {}),
        "error_code": result.error_code,
        "reported_error_code": result.reported_error_code,
        "host_error": host_error_facts(result.host_error),
        **({"source_effect": source_effect_facts(result.source_effect)} if result.source_effect else {}),
        **({"next_action": result.next_action} if result.next_action else {}),
        "error_category": result.error_category,
        "retryable": result.retryable,
        "recommended_action": result.recommended_action,
        "recovery_hint": result.recovery_hint,
        "effect_outcome": effect_outcome,
        "effect_source_ref": result.effect_source_ref,
        "handler_executed": result.handler_executed,
        "failure_stage": result.failure_stage,
        "duration_ms": result.duration_ms,
        "redacted_input": resolved_redacted,
    }


def _operation_result_ref(result: ToolHandlerOutcome) -> str:
    operation = result.result_envelope.get("tool_operation")
    return (
        str(operation.get("result_ref") or "").strip()
        if isinstance(operation, dict)
        else ""
    )


# LLM: 此处还用于 UNKNOWN 诊断旁证；终态授权重放另须完整性检查，嵌套展示字段必须独立复制。
# 函数用途: 将保存的工具结果还原为展示对象，保留诊断但不改变原记录。
def _result_from_record(record: ToolOperationRecord) -> ToolHandlerOutcome:
    payload = record.result if isinstance(record.result, dict) else {}
    if payload.get("schema_version") != _RESULT_SCHEMA:
        return _operation_error(
            record.tool,
            "TOOL_OPERATION_OUTCOME_UNKNOWN",
            "已有副作用操作缺少可重放的完整结果，系统不会重复执行。",
        )
    try:
        raw_effect = str(payload.get("effect_outcome") or "").strip().lower()
        runtime_effect = (
            ""
            if (payload.get("ok") is True or raw_effect in {"none", "committed"})
            else raw_effect
        )
        result = ToolHandlerOutcome(
            tool=str(payload.get("tool") or record.tool),
            ok=payload.get("ok") is True,
            output=str(payload.get("output") or ""),
            call_id=str(payload.get("call_id") or ""),
            result_envelope=(
                clone_json_value(payload.get("result_envelope") or {})
                if isinstance(payload.get("result_envelope"), dict)
                else {}
            ),
            error_code=str(payload.get("error_code") or ""),
            reported_error_code=str(payload.get("reported_error_code") or ""),
            host_error=host_error_facts(payload.get("host_error")),
            source_effect=source_effect_facts(payload.get("source_effect")),
            next_action=str(payload.get("next_action") or ""),
            effect_outcome=runtime_effect,
            effect_source_ref=str(payload.get("effect_source_ref") or ""),
            handler_executed=payload.get("handler_executed") is True,
            failure_stage=str(payload.get("failure_stage") or ""),
            duration_ms=payload.get("duration_ms") or 0,
        )
    except (TypeError, ValueError):
        return _operation_error(
            record.tool,
            "TOOL_OPERATION_OUTCOME_UNKNOWN",
            "已有副作用操作结果含无效执行诊断字段，系统不会重复执行。",
        )
    if not result.ok:
        result.error_category = str(
            payload.get("error_category") or result.error_category
        )
        result.retryable = (
            False
            if result.effect_outcome == "unknown"
            else bool(payload.get("retryable", result.retryable))
        )
        result.recommended_action = str(
            payload.get("recommended_action") or result.recommended_action
        )
        result.recovery_hint = str(
            payload.get("recovery_hint") or result.recovery_hint
        )
        if result.effect_outcome == "unknown" and result.recommended_action in {"retry", "retry_after_backoff"}:
            from ..contracts.error_taxonomy import error_contract

            unknown_contract = error_contract("TOOL_OPERATION_OUTCOME_UNKNOWN")
            result.recommended_action = unknown_contract.recommended_action
            result.recovery_hint = unknown_contract.recovery_hint
    return result


# LLM: 调用方先用原 Store 核对 owner/task/run/attempt/输入；只读终态不 claim、reopen 或调用 handler。
# 函数用途: 给已结束的宿主请求返回原结果；未决或损坏结果保留未知，不制造一次新的工具执行。
def replay_completed_tool_operation(record: ToolOperationRecord) -> ToolHandlerOutcome:
    if record.status not in TOOL_OPERATION_TERMINAL_STATUSES:
        return _operation_error(
            record.tool, "TOOL_OPERATION_OUTCOME_UNKNOWN", "原操作尚无可重放的确定结果，请核对原操作状态。",
        )
    if not _complete_terminal_result(record):
        return _operation_error(
            record.tool, "TOOL_OPERATION_OUTCOME_UNKNOWN", "原操作结果不完整或与终态不符，请核对原操作记录。",
        )
    result = _result_from_record(record)
    if result.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN":
        return _operation_error(
            record.tool, "TOOL_OPERATION_OUTCOME_UNKNOWN", "原操作没有可核对的确定结果，请检查原操作记录。",
        )
    if not result.ok:
        result.retryable = False
        if result.recommended_action in {"retry", "retry_after_backoff"}:
            result.recommended_action = "change_strategy"
            result.recovery_hint = "原副作用操作已处于终态重放，禁止原样重复提交同一写操作；请先核实当前目标状态后再换参或调整策略。"
    original = _tool_execution_facts(result)
    delivery = result.result_envelope.get("delivery_evidence")
    if isinstance(delivery, dict):
        delivery["deduplicated"] = True
    prior = result.result_envelope.get("tool_operation")
    result.result_envelope["tool_operation"] = {
        **(prior if isinstance(prior, dict) else {}),
        "schema_version": "tool_operation.v1", "action": "replay",
        "operation_id": record.operation_id, "status": record.status, "replayed": True,
        "result_ref": f"tool-operation://{record.run_id}/{record.operation_id}",
        "idempotency_scope": record.idempotency_scope, "original_tool_execution": original,
    }
    apply_tool_execution_facts(result, handler_executed=False,
                               failure_stage="" if result.ok else ToolFailureStage.EFFECT_RECONCILIATION)
    return result


# LLM: 正式结果必须保留核心字段与严格类型；只检查持久协议，不能从工具正文补齐丢失事实。
# 函数用途: 拒绝截断、错误类型和相互矛盾的终态结果，同时接纳原未启动取消回执。
def _complete_terminal_result(record: ToolOperationRecord) -> bool:
    payload = record.result
    if not isinstance(payload, dict) or payload.get("schema_version") != _RESULT_SCHEMA:
        return False
    required = {"tool": str, "ok": bool, "output": str, "handler_executed": bool}
    if any(type(payload.get(key)) is not kind for key, kind in required.items()):
        return False
    if payload["tool"] != record.tool or payload["ok"] != (record.status == TOOL_OPERATION_SUCCEEDED):
        return False
    strings = ("result_ref", "call_id", "error_code", "reported_error_code", "error_category",
               "recommended_action", "recovery_hint", "effect_outcome", "effect_source_ref",
               "failure_stage", "next_action")
    if any(key in payload and not isinstance(payload[key], str) for key in strings):
        return False
    if "next_action" in payload and len(payload["next_action"]) > 2048:
        return False
    if "result_envelope" in payload and not isinstance(payload["result_envelope"], dict):
        return False
    if "source_effect" in payload and (not isinstance(payload["source_effect"], dict)
            or source_effect_facts(payload["source_effect"]) != payload["source_effect"]):
        return False
    if "host_error" in payload and (not isinstance(payload["host_error"], dict)
            or host_error_facts(payload["host_error"]) != payload["host_error"]):
        return False
    if "retryable" in payload and type(payload["retryable"]) is not bool:
        return False
    if "duration_ms" in payload and type(payload["duration_ms"]) not in (int, float):
        return False
    allowed_effects = (
        {"", "none", "committed"}
        if record.status == TOOL_OPERATION_SUCCEEDED
        else {"", "not_started", "failed"}
    )
    if payload.get("effect_outcome", "") not in allowed_effects:
        return False
    if record.status == "cancelled" and (
        payload.get("effect_outcome") != "not_started" or payload["handler_executed"]
    ):
        return False
    return True


def _operation_error(
    tool_name: str,
    error_code: str,
    message: str,
    *,
    reported_error_code: str = "",
) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        tool_name,
        False,
        hot_json.dumps(
            {"ok": False, "error": message, "error_code": error_code},
            ensure_ascii=False,
        ),
        error_code=error_code,
        reported_error_code=reported_error_code,
        effect_outcome="not_started",
    )


def _attach_operation_facts(
    result: ToolHandlerOutcome,
    request: ToolOperationExecutionRequest,
    *,
    status: str,
    action: str,
    replayed: bool = False,
    diagnostic: str = "",
    source_ref: str = "",
    storage_error: BaseException | None = None,
) -> None:
    run_id = str(getattr(request, "run_id", None) or "")
    operation_id = str(getattr(request, "operation_id", None) or "")
    facts: dict[str, object] = {
        "schema_version": "tool_operation.v1",
        "operation_id": operation_id,
        "attempt_id": getattr(request, "operation_attempt_id", None) or getattr(request, "attempt_id", None) or "",
        "run_id": run_id,
        "task_id": str(getattr(request, "task_id", None) or ""),
        "phase": result.failure_stage or ("execution" if result.handler_executed else "runtime_gate"),
        "result_ref": (
            f"tool-operation://{run_id}/{operation_id}"
        ),
        "status": status,
        "action": action,
        "replayed": replayed,
        "idempotency_scope": getattr(request, "idempotency_scope", None),
    }
    if diagnostic:
        facts["diagnostic"] = str(diagnostic)[:240]
    if source_ref:
        facts["reconciliation_source_ref"] = str(source_ref)[:240]
    if not isinstance(getattr(result, "result_envelope", None), dict):
        result.result_envelope = {}
    if storage_error is not None:
        details = sqlite_error_details(storage_error)
        if details:
            result.result_envelope["storage_error"] = details
    result.result_envelope.setdefault("tool_operation", {}).update(facts)


__all__ = [
    "ToolOperationExecutionRequest",
    "execute_tool_operation",
    "record_tool_operation_dispatch",
    "replay_completed_tool_operation",
]
