# LLM: 原审批纯退休未结只同对象传播和核收；普通同码不升级，物理未知优先，不以清理完成签发终态或释放资源。
# LLM: 本模块执行一轮 canonical ToolCall；仅将连续段判定交给 tooling 唯一纯规划器的窄查询，审批、并发、取消与 provider 顺序记账仍由原链负责。
#   每个未启动调用前的顺序屏障先读本进程模型调用准入是否已关（宿主停机，contracts.model_call_ledger）：关了就不再启动
#   任何工具，当前及后续调用记成 HOST_SHUTDOWN_TOOL_NOT_STARTED（I3：停机后才到的迟到响应里的工具不执行）；审批通过之后、
#   重新执行之前再读一次（等审批期间可能已经关门，9b 复审必须修）。
# 模块用途: 装配实时调度事实并执行工具轮，隔离线程依赖、输出配对结果，用户拒绝后阻止相同调用重复弹框。

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from operator import attrgetter
from typing import ClassVar, Literal

from ...common import cancellation
from ...common.mapping_types import is_mapping
from ...contracts import model_call_ledger
from ...conversation import agent_tool_approval
from ...gateway_parts import private_approval_control
from ...tooling import mcp_client
from ...user_space import approval_mode
from ..model import visible_response
from ..runtime import capability_refresh, guidance
from .tool_wait_input import await_tool_futures_steps, flush_resume_inputs, submit_wait_item
from .tool_wait_input import enabled as wait_input_reply_enabled

logger = logging.getLogger(__name__)

_APPROVAL_REJECTION_MESSAGES: Mapping[str, str] = {
    "APPROVAL_TIMEOUT": "确认已超时，当前操作已拒绝且未执行。",
    "APPROVAL_NONINTERACTIVE": "此操作仍需人工确认，当前群或后台任务不等待审批，已拒绝且未执行。",
    "APPROVAL_UNAVAILABLE": "没有可用的审批接收端，当前操作已拒绝且未执行。",
    "APPROVAL_TRANSPORT_FAILED": "审批卡发送失败，当前操作已拒绝且未执行。",
}


def _must_propagate_tool_exceptions() -> tuple[type[BaseException], ...]:
    exceptions: list[type[BaseException]] = [InterruptedError, KeyboardInterrupt]
    try:
        from ...common.cancellation import ToolCancelled
        exceptions.append(ToolCancelled)
    except ImportError:
        pass
    try:
        from ...common.owner_write_errors import ToolWriteContextUnavailable
        exceptions.append(ToolWriteContextUnavailable)
    except ImportError:
        pass
    try:
        from ...backends.bounded_call import BoundedCallExitUnconfirmedError
        exceptions.append(BoundedCallExitUnconfirmedError)
    except ImportError:
        pass
    return tuple(exceptions)


_MUST_PROPAGATE_TOOL_EXCEPTIONS = _must_propagate_tool_exceptions()


def _must_propagate_round_exception(exc: BaseException) -> bool:
    if isinstance(exc, _MUST_PROPAGATE_TOOL_EXCEPTIONS):
        return True
    try:
        if model_call_ledger.find_model_call_admission_error(exc) is not None:
            return True
    except ImportError:
        pass
    try:
        if agent_tool_approval.find_approval_retirement_error(exc) is not None:
            return True
    except ImportError:
        pass
    try:
        if private_approval_control.is_private_approval_transport_error(exc):
            return True
    except ImportError:
        pass
    return False

from ...backends import ModelResponse
from ...common import hot_json
from ...common.continuation import finish_immediate_steps
from ...common.fast_dataclass import fast_frozen, fast_replace
from ...common.log_redaction import redact_sensitive_text, redact_sensitive_value
from ...concurrency.interrupt import is_interrupted, register_interrupt_callback
from ...contracts.model_call_ledger import (
    MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE,
    ModelCallAdmissionClosedError,
    ModelCallAdmissionClosure,
    model_call_admission_closure,
)
from ...contracts.required_actions import required_action_assessment_failed
from ...contracts.tool_approval import (
    ToolApprovalDecision,
    ToolApprovalRequest,
    approval_deadline,
    build_tool_approval_request,
    operation_grant_key,
)
from ...conversation.authority import conversation_transcript_is_authoritative
from ...conversation.channels import INTERNAL_SIGNAL_PREFIXES
from ...conversation.user_visible_text import sanitize_user_visible_text
from ...io.sqlite_scope import release_idle_scope_connections
from ...memory_archive import estimate_tokens
from ...runtime_context import (
    RunScopeBinding,
    ThreadLocalAgentAttribute,
    bind_run_scope,
    snapshot_run_scope,
)
from ...tooling.action_policy import ActionDecision
from ...tooling.concurrency import ToolConcurrencyDescriptor, describe_tool_concurrency
from ...tooling.executor import ToolExecution, _render_validation_issues
from ...tooling.models import tool_effect_for_runtime_policy
from ...tooling.owner_tool_scheduler import (
    ToolWorkItem,
    execute_work_items,
    resolve_max_parallel_tool_calls_global,
    scheduler_for_agent,
    submit_owner_tool_call,
)
from ...tooling.plugin_gate_policy import (
    carry_gate_decisions,
    plugin_gate_approval_request,
    plugin_gate_approval_unavailable,
    plugin_gate_rejection_message,
)
from ...tooling.result_display import short_tool_invocation, tool_invocation_summary
from ...tooling.runtime_contracts import (
    AppliedToolApproval,
    ToolCall,
    ToolFailureFacts,
    ToolResult,
)
from ...tooling.segment_planning import (
    parallel_segment_end,
    parse_optional_batch_limit,
    resolve_parallel_batch_limit,
)
from .._runtime_params import ToolLoopExecuteParams
from ..model.context_pressure import should_compact_before_more_tool_output
from ..native_tool_protocol import native_tool_use_active
from ..runtime.context_compactor import runtime_compact_policy
from ..runtime.live_archive import archive_assistant_tool_round_if_enabled
from ..tool_context.call_reducer import (
    AssistantToolRoundContextRequest,
    render_assistant_tool_round_context,
)
from ..tool_context.decision_action_execute import HostAction, record_auto_execution
from ..tool_ir_history import native_tool_ir_history, open_assistant_turn_ir, record_tool_call_ir
from .display_archive import _display_rows, archive_tool_display, command_display_incomplete

# 无动作闸只由执行轮消费和计数；收口层读取原halt事实，不另设阈值副本。
# 无动作闸门停止的次数阈值。
_NO_ACTION_GATE_HALT_COUNT = 2

_STATEFUL_ORCHESTRATION_TOOLS = frozenset({
    "create_subagents",
})
_DEPENDENT_ORCHESTRATION_TOOLS = frozenset({
    "create_subagents",
    "send_guidance",
})
_CONTENT_OUTPUT_TOOLS = frozenset({
    "controlled_exec",
    "exec_command",
    "find_files",
    "list_files",
    "read_artifact",
    "read_file",
    "search_text",
    "shell",
    "shell_command",
    "web_fetch",
    "web_search",
})


# LLM: A tool record keeps the executed call and the provider-authored call separate. Host-completed
# identity/path bindings belong to execution/audit only and must never be replayed as model input.
# 类用途: 保存一次工具执行的双视图：底座实际执行参数用于账本，模型原始参数用于后续上下文回放。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolCallRecordParams:
    __test__: ClassVar[bool] = False

    params: ToolLoopExecuteParams
    tool_rounds: int
    idx: int
    call: ToolCall
    result: ToolResult
    execution_states: tuple[str, ...] = ()
    model_call: ToolCall | None = None
    # 谁发起了这次调用："model"（模型 tool_use）或 "decision"（action_candidate 自动执行）。决策发起的记录带 decision_ref，
    # 归档/工具账照记，但不进原生 IR 配对（没有对应的 assistant tool_use），在模型上下文里以 [host-action-record] 块出现。
    actor: str = "model"
    decision_ref: str = ""
    # 宿主明确延后且尚未进入handler，不作为执行失败或停滞观察。
    deferred: bool = False
    settled_at: float | None = None
    resumed_at: float | None = None

    @property
    def payload(self) -> dict[str, object]:
        """Read-only projection for adjacent reporters; execution authority is ``call``."""

        return _tool_call_payload(self.call)

    @property
    def model_visible_call(self) -> ToolCall:
        """Return only the provider-authored call for prompt/native-history replay."""

        return self.model_call or self.call

    @property
    def model_payload(self) -> dict[str, object]:
        """Project the provider-authored arguments without host-only completion fields."""

        return _tool_call_payload(self.model_visible_call)


# LLM: 本不可变请求将获准调用和宿主 actor 传入唯一执行器；审批与并行在途不得改写，模型参数不能替代 actor。
# 类用途: 固定一条即将执行的工具调用及其轮次位置，供权限、并发和执行链共用。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolCallExecuteParams:
    __test__: ClassVar[bool] = False

    params: ToolLoopExecuteParams
    tool_rounds: int
    idx: int
    call: ToolCall
    model_call: ToolCall | None = None
    actor: str = "model"


@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolRoundExecutionRequest:
    __test__: ClassVar[bool] = False

    agent: object
    params: ToolLoopExecuteParams
    tool_rounds: int
    response: ModelResponse
    calls: list[ToolCall]
    execute_one: Callable[[ToolCallExecuteParams], ToolExecution]
    record_one: Callable[[ToolCallRecordParams], None]
    current_prompt: str = ""
    # 本请求下执行的调用由谁发起（见 ToolCallRecordParams.actor）；宿主自动执行用 replace 派生一份 actor=decision 的请求，
    # 审批 binding/说明与记录都从这里读，不另开参数。
    actor: str = "model"
    decision_ref: str = ""


@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolProgressEvent:
    request: ToolRoundExecutionRequest
    idx: int
    call: ToolCall
    phase: Literal["deferred", "started", "finished", "interrupted"]
    status: str
    started_at: float | None = None
    result: ToolResult | None = None


@dataclass
class _ToolRoundProgress:
    subagent_output_written: bool = False
    stateful_orchestration_seen: bool = False
    handled_count: int = 0
    deferred_reason: str = ""
    input_wait_start: int = 0


# LLM: 每段原位绑定实时Compact/描述查询，保留provider顺序与审批；已完成工具轮末由宿主受限入口刷新方法目录。
# 函数用途: 执行一轮 canonical 工具调用，保留只读并发段和顺序屏障，为执行、拒绝、延后与取消写入配对 ToolResult。
def execute_tool_round(request: ToolRoundExecutionRequest) -> bool:
    return finish_immediate_steps(execute_tool_round_steps(request, park=False))


def execute_tool_round_steps(request: ToolRoundExecutionRequest, *, park=True):
    request = fast_replace(request, params=capability_refresh.refresh_subagent_capabilities(request.agent, request.params))
    before_context_count = len(getattr(request.params, "tool_context", []) or [])
    _append_assistant_tool_round_context(request)
    calls = list(request.calls)
    # no-action 结构化闸(复核 seq 339):评估判 informational(requires_action=False)
    # 时模型仍提出的 ToolCall 一律不进 handler——全部转结构化拦截结果
    # (TOOL_ACTION_NOT_REQUIRED, handler_executed=False),并做有界计数。
    if _no_action_gate_active(request.params):
        return _gate_all_calls_for_no_action(request, calls)
    if getattr(request.params, "no_action_gate_halt", False):
        object.__setattr__(request.params, "no_action_gate_halt", False)
        object.__setattr__(request.params, "_no_action_gate_streak", 0)
    progress = _ToolRoundProgress()
    position = 0
    while position < len(calls):
        if _defer_unstarted_calls_if_needed(request, calls, position, progress):
            break
        parallel_end = parallel_segment_end(
            calls,
            position,
            batch_limit=_effective_parallel_batch_limit(request),
            defer_for_compact=partial(_should_defer_for_compact, request),
            describe_call=partial(_describe_round_call_concurrency, request),
        )
        if parallel_end - position >= 2:
            position = yield from _execute_parallel_step(
                request,
                calls,
                position,
                parallel_end,
                before_context_count,
                progress,
                park=park,
            )
            if progress.deferred_reason:
                break
            continue
        yield from _execute_serial_step(
            request,
            calls,
            position,
            before_context_count,
            progress,
            park=park,
        )
        if progress.deferred_reason:
            break
        position += 1
    _append_deferred_tool_call_notice(
        request,
        handled_count=progress.handled_count,
        reason=progress.deferred_reason,
    )
    flush_resume_inputs(request.params)
    _enforce_turn_context_budget(request.params, before_context_count)
    refresh_fn = getattr(request.agent, "refresh_current_skill_snapshot_if_needed", None)
    if callable(refresh_fn):
        refresh_fn()
    return progress.subagent_output_written


# no-action 闸激活条件:与 tool_choice_for_required_actions 的 informational 分支
# 完全一致(无 actions + 评估非 failed + source=model_structured + requires_action=False),
# 纯结构化信号判定,不解析模型话术。actions 存在(open 或 settled)时闸不激活——
# settled 场景模型仍需自主调用验证(修完文件后跑测试等),不能被误拦。
def _no_action_gate_active(params: ToolLoopExecuteParams) -> bool:
    snapshot = getattr(params, "effective_contract_snapshot", None)
    if snapshot is None:
        return False
    if tuple(getattr(snapshot, "required_actions", ()) or ()):
        return False
    if required_action_assessment_failed(snapshot):
        return False
    assessment = getattr(snapshot, "required_action_assessment", None)
    return (
        isinstance(assessment, dict)
        and assessment.get("source") == "model_structured"
        and assessment.get("requires_action") is False
    )


def _no_action_gated_result(call: ToolCall) -> ToolResult:
    payload = hot_json.dumps(
        {
            "error": "本条消息被宿主评估为信息性陈述(requires_action=false),不执行任何操作。",
            "hint": "如需执行操作,请由用户明确指示后重新发起。",
        },
        ensure_ascii=False,
    )
    return ToolResult.failed(
        call,
        payload,
        error_code="TOOL_ACTION_NOT_REQUIRED",
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(status="failed"),
    )


# LLM: 无动作闸的计数和阈值唯一归执行轮；只读结构化assessment，保留逐调用失败记录、halt时机及零handler执行。
# 函数用途: informational 轮对模型提出的全部调用做有界结构化拦截——handler 不执行、
# 每调用一条拦截结果(模型可读),连续 _NO_ACTION_GATE_HALT_COUNT 轮拦截后设
# no_action_gate_halt,由 _tool_step_or_limit 收口轮接管(剥工具调用,等用户明确指示)。
def _gate_all_calls_for_no_action(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
) -> bool:
    streak = 0
    try:
        streak = int(getattr(request.params, "_no_action_gate_streak", 0) or 0)
    except (TypeError, ValueError):
        streak = 0
    streak += 1
    object.__setattr__(request.params, "_no_action_gate_streak", streak)
    for idx, call in enumerate(calls, start=1):
        result = _no_action_gated_result(call)
        _emit_tool_progress(
            ToolProgressEvent(request, idx, call, "deferred", "未执行", result=result)
        )
        request.record_one(
            ToolCallRecordParams(
                request.params,
                request.tool_rounds,
                idx,
                call,
                result,
                ("received", "gated", "persisted", "projected"),
                model_call=_model_visible_call(request, idx, call),
            )
        )
    if streak >= _NO_ACTION_GATE_HALT_COUNT:
        object.__setattr__(request.params, "no_action_gate_halt", True)
    request.params.tool_context.append(
        "[tool-system:no-action-gate]\n"
        "本条用户消息被评估为信息性陈述(requires_action=false)，"
        f"系统已拦截本轮 {len(calls)} 个工具调用（TOOL_ACTION_NOT_REQUIRED，未执行）。"
        "请不要为这条消息执行任何操作或写入任何文件；直接如实回答即可，"
        "如需执行操作请等用户明确指示。"
    )
    return False


# LLM: 每个未启动调用（串行步或并行段开头）前的顺序屏障，按优先级：宿主停机关门 → 任务取消 → compact 延后；命中就把当前
#   及后续未启动调用各配一条宿主结果并结束本轮，不留孤儿 ToolCall。停机只读结构化事实 model_call_admission_closure()，
#   不看文本；关门发生在本轮中途时，已启动的调用照常收尾，只拦还没启动的。改动同步 test_late_response_tool_fence.py。
# 函数用途: 判断从这个位置起的工具调用还能不能启动；不能就记好未执行结果并返回 True。
def _defer_unstarted_calls_if_needed(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
    position: int,
    progress: _ToolRoundProgress,
) -> bool:
    idx = position + 1
    call = calls[position]
    closure = model_call_admission_closure()
    if closure is not None:
        _record_unstarted_calls(
            request,
            calls,
            start_idx=idx,
            result_factory=partial(_host_shutdown_result, closure=closure, cancelled=_round_cancelled(request)),
            phase="interrupted",
            status="停机中断",
        )
        progress.deferred_reason = "宿主正在停机，本进程已不再接新的模型调用和工具调用"
        return True
    # 取消是顺序屏障：当前及后续未启动调用都得到 cancelled 结果，不能留下孤儿 ToolCall。
    if _round_cancelled(request):
        _record_unstarted_calls(
            request,
            calls,
            start_idx=idx,
            result_factory=_interrupted_result,
            phase="interrupted",
            status="中断",
        )
        progress.deferred_reason = "任务已被取消"
        return True
    # 已执行段的结果先保留；新输入到达后，不再启动按旧模型上下文计划的下一段。
    # 本段已启动的并行调用仍正常结清，下一模型安全点才消费输入。
    if position > 0 and getattr(request.params, "consume_pending_turn_input", True):

        try:
            pending = guidance.has_pending_turn_input(request.agent, request.params)
        except BaseException as error:
            # 输入失源/取消仍交原宿主处理；先配对已获准但尚未启动的后缀，绝不重做已完成前缀。
            _record_unstarted_calls(request, calls, start_idx=idx,
                result_factory=partial(_input_probe_failed_result, error=error),
                phase="interrupted", status="输入核验中断", primary_error=error)
            raise
        if pending:
            _record_unstarted_calls(request, calls, start_idx=idx,
                result_factory=_input_pending_deferred_result, phase="deferred", status="等待处理新输入")
            progress.deferred_reason = "新输入等待模型消费，剩余调用未启动"
            return True
    if not _should_defer_for_compact(request, call.tool_name):
        return False
    _record_unstarted_calls(
        request,
        calls,
        start_idx=idx,
        result_factory=_compact_deferred_result,
        phase="deferred",
        status="延后",
    )
    _append_compact_deferred_notice(request, call.tool_name, idx)
    progress.deferred_reason = "上下文需要先 compact/resume"
    return True


def _execute_parallel_step(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
    position: int,
    parallel_end: int,
    before_context_count: int,
    progress: _ToolRoundProgress,
    *,
    park: bool,
):
    outcomes = yield from _execute_parallel_segment_steps(
        request,
        calls[position:parallel_end],
        start_idx=position + 1,
        bulkhead=True,
        park=park,
    )
    resumed_at = time.time()
    transition_index = 0
    for outcome_idx, outcome_call, started_at, execution in outcomes:
        approval_tracker = [False]
        try:
            execution = yield from _resolve_tool_approval_steps(
                request, outcome_idx, outcome_call, execution, park=park,
                handler_state=approval_tracker,
            )
        except _MUST_PROPAGATE_TOOL_EXCEPTIONS:
            raise
        except Exception as exc:
            if _must_propagate_round_exception(exc):
                raise
            logger.error(
                "unexpected tool pipeline error for %s",
                getattr(outcome_call, "tool_name", getattr(outcome_call, "name", "tool")),
                exc_info=True,
            )
            effect_outcome, handler_executed = _bulkhead_effect_and_executed(
                request,
                outcome_call,
                exc,
                handler_entered=approval_tracker[0],
                execution=execution,
            )
            wrote_output, transition = _record_bulkhead_fallback(
                request,
                outcome_idx,
                outcome_call,
                started_at,
                exc,
                started_emitted=True,
                effect_outcome=effect_outcome,
                handler_executed=handler_executed,
            )
        else:
            wrote_output, transition = _record_execution(
                request,
                outcome_idx,
                started_at,
                execution,
                resumed_at=resumed_at,
            )
        progress.subagent_output_written |= wrote_output
        if transition and not transition_index:
            _remember_runtime_transition(
                request,
                transition,
                tool_name=outcome_call.tool_name,
                idx=outcome_idx,
            )
            transition_index = outcome_idx
    progress.handled_count = parallel_end
    if transition_index:
        _record_runtime_transition_deferred_calls(
            request,
            calls,
            start_idx=parallel_end + 1,
        )
        progress.deferred_reason = "前一个工具改变了耐久运行上下文"
    elif _round_cancelled(request):
        _record_unstarted_calls(
            request,
            calls,
            start_idx=parallel_end + 1,
            result_factory=_interrupted_result,
            phase="interrupted",
            status="中断",
        )
        progress.deferred_reason = "任务已被取消"
    elif _round_context_over_compact_budget(request, before_context_count):
        _record_remaining_content_calls_as_deferred(
            request,
            calls,
            start_idx=parallel_end + 1,
        )
        progress.deferred_reason = "上下文需要先 compact/resume"
    return parallel_end


# LLM: 串行步骤同样遵守owner额度/单项SQLite；审批在许可外等待，精确批准后重入同一原执行器。
# 函数用途: 执行、审批并记录一条顺序工具调用。
def _execute_serial_step(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
    position: int,
    before_context_count: int,
    progress: _ToolRoundProgress,
    *,
    park: bool,
):
    idx = position + 1
    call = calls[position]
    started_at = time.monotonic()
    started_emitted = False
    handler_state = [False]
    execution = None
    try:
        if (progress.input_wait_start
                and idx - progress.input_wait_start >= agent_tool_approval.AGENT_TOOL_APPROVAL_MAX_PENDING_COUNT):
            # 即使用户边发边填，单次采样也不能无限申请。真正的剩余容量仍在原任务锁内逐项核验。
            code = "TASK_INPUT_CAPACITY_EXCEEDED"
            message = "本轮输入申请已达上限，本项未发送。请先填写或取消已有输入，再分批申请剩余项。"
            execution = _synthetic_execution(call, ToolResult.failed(
                call, message, error_code=code, failure_stage="runtime_gate",
                facts=ToolFailureFacts(metadata={"input_request_error": message}),
            ), code)
        elif _should_defer_orchestration(progress.stateful_orchestration_seen, call.tool_name):
            _emit_tool_progress(ToolProgressEvent(request, idx, call, "started", "开始"))
            started_emitted = True
            execution = _synthetic_execution(
                call,
                _deferred_orchestration_result(call),
                "ORCHESTRATION_CALL_DEFERRED",
            )
        else:
            started_emitted = True
            execution = yield from _execute_owned_serial_steps(request,
                ToolCallExecuteParams(
                    request.params,
                    request.tool_rounds,
                    idx,
                    call,
                    model_call=_model_visible_call(request, idx, call),
                ), emit_started=True, park=park, handler_state=handler_state,
            )
            if getattr(getattr(execution, "decision", None), "status", "") == "ask":
                # 首次仅命中审批询问，尚未执行实际 handler。
                handler_state[0] = False
            execution = yield from _resolve_tool_approval_steps(
                request, idx, call, execution, park=park, handler_state=handler_state,
            )
    except _MUST_PROPAGATE_TOOL_EXCEPTIONS:
        raise
    except Exception as exc:
        if _must_propagate_round_exception(exc):
            raise
        logger.error(
            "unexpected tool pipeline error for %s",
            getattr(call, "tool_name", getattr(call, "name", "tool")),
            exc_info=True,
        )
        effect_outcome, handler_executed = _bulkhead_effect_and_executed(
            request,
            call,
            exc,
            handler_entered=handler_state[0],
            execution=execution,
        )
        wrote_output, transition = _record_bulkhead_fallback(
            request,
            idx,
            call,
            started_at,
            exc,
            started_emitted=started_emitted,
            effect_outcome=effect_outcome,
            handler_executed=handler_executed,
        )
    else:
        wrote_output, transition = _record_execution(request, idx, started_at, execution)
        if not execution.result.ok:
            _record_input_request_failure(request, call, idx, execution.result)
    progress.handled_count = idx
    progress.subagent_output_written |= wrote_output
    progress.stateful_orchestration_seen |= call.tool_name in _STATEFUL_ORCHESTRATION_TOOLS
    if transition:
        _remember_runtime_transition(
            request,
            transition,
            tool_name=call.tool_name,
            idx=idx,
        )
        if transition["kind"] == "input_wait" and not progress.input_wait_start:
            progress.input_wait_start = idx
    # 等待屏障一直保留到本段结束，中途拒绝一张也不能放行后面的无关写入。
    unknown_input = (execution is not None and execution.result.effect_outcome == "unknown"
                     and _independent_input_request(request, call) is not None)
    if unknown_input or ((transition or progress.input_wait_start)
                         and not _continues_input_wait(request, calls, idx, execution, transition)):
        _record_runtime_transition_deferred_calls(request, calls, start_idx=idx + 1, unknown_input=unknown_input)
        progress.deferred_reason = "前一项输入申请结果未知，须先核对" if unknown_input else "前一个工具改变了耐久运行上下文"
    elif _round_context_over_compact_budget(request, before_context_count):
        _record_remaining_content_calls_as_deferred(request, calls, start_idx=idx + 1)
        progress.deferred_reason = "上下文需要先 compact/resume"


def _continues_input_wait(request, calls, idx, execution, transition):
    if transition and transition["kind"] != "input_wait":
        return False
    if idx >= len(calls) or execution is None:
        return False
    current, following = calls[idx - 1], calls[idx]
    return (current.tool_name == following.tool_name and current.call_id != following.call_id
            and _independent_input_request(request, current) is not None
            and _independent_input_request(request, following) is not None)


def _independent_input_request(request, call):
    """只认本轮冻结工具的显式声明。空字典表示无需公开标识的独立申请。"""
    snapshot = getattr(request.params, "tool_runtime_snapshot", None)
    runtime = snapshot.runtime(call.tool_name) if callable(getattr(snapshot, "runtime", None)) else None
    describe = getattr(getattr(runtime, "handler", None), "independent_input_request", None)
    if not callable(describe) or call.schema_hash != runtime.model_spec.schema_hash:
        return None
    item = describe(call.arguments)
    return item if isinstance(item, dict) else None


def _record_input_request_failure(request, call, idx, result):
    # 等待表达没有工具历史。仅传公开标识和宿主诊断，不能复制调用参数或整份工具输出。
    item = _independent_input_request(request, call)
    state = getattr(request.params, "live_archive_state", None)
    if item is None or not isinstance(state, dict):
        return
    failures = state.setdefault("input_request_failures", [])
    if len(failures) >= agent_tool_approval.AGENT_TOOL_APPROVAL_MAX_PENDING_COUNT:
        return
    details = result.metadata.get("handler_details") or result.metadata
    issues = (result.metadata.get("error_details") or {}).get("issues")
    diagnostic = _render_validation_issues(issues)
    message = f"未发出，请修正参数。{diagnostic}" if diagnostic else details.get("input_request_error")
    failures.append({**item, "index": idx, "error_code": result.reported_error_code,
                     "effect_outcome": result.effect_outcome, "message": message or result.recovery_hint})


# LLM: 操作授权键只来自本次 tool_runtime_snapshot 里该工具 runtime policy 的 owner_grant_parameters 声明与结构化参数；
#   快照缺失、工具未声明或参数值不在声明列表都返回空串，审批面板就保持原三个选项。
# 函数用途: 算出这次调用属于哪一类可长期授权的操作，供审批请求追加"长期允许"选项和自主模式判定。
def _owner_grant_key(request: ToolRoundExecutionRequest, call: ToolCall) -> str:
    snapshot = getattr(request.params, "tool_runtime_snapshot", None)
    try:
        runtime = snapshot.runtime(call.tool_name) if snapshot is not None else None
    except (AttributeError, KeyError, TypeError, ValueError):
        return ""
    policy = getattr(getattr(runtime, "runtime_policy", None), "approval_policy", None)
    return operation_grant_key(call.tool_name, call.arguments, getattr(policy, "owner_grant_parameters", ()))


# LLM: 原 ToolCall 生成 binding，宿主 capability 配置只附绝对截止，坏配置使 consumer 不可用；actor/plugin 引用仍来自原宿主事实。
# 函数用途: 构造有界审批请求及配置有效标志，不发布 pending、不写授权账。
def _build_runtime_approval_request(
    request: ToolRoundExecutionRequest, idx: int, execution: ToolExecution,
) -> tuple[ToolApprovalRequest, bool]:
    approval_request = build_tool_approval_request(
        execution.call,
        request_id=request.params.request_id,
        round_number=request.tool_rounds,
        call_index=idx,
        description=_approval_description(request, idx, execution.call,
            require_human=execution.decision.evidence.get("human_confirmation_required") is True),
        grant_key=_owner_grant_key(request, execution.call),
        require_human=execution.decision.evidence.get("human_confirmation_required") is True,
        owner_id=getattr(getattr(request.agent, "home_paths", None), "owner_id", ""),
    )
    valid = True
    try:
        home = getattr(request.agent, "home_paths", None)
        if home is not None:
            timeout = approval_mode.deployment_approval_config(home).tool_approval_timeout_seconds
            approval_request = fast_replace(approval_request, expires_at=approval_request.requested_at + timeout)
    except (OSError, ValueError):
        valid = False
    approval_request = _with_request_actor(approval_request, request)
    approval_request = plugin_gate_approval_request(execution, approval_request)
    return approval_request, valid


# LLM: 插件引用来自执行器，算好旧ID后附加同源前缀/两选项；无 consumer/unavailable 明确拒绝，插件保留无人审批事实，普通调用不再返回 APPROVAL_REQUIRED。
#   本进程准入读两次（_closed_admission_execution）：发审批请求前已关门的不再询问，免得停机后在 TUI/IM 多弹一张没用的审批卡
#   （9b 复核）；批准之后、重新执行之前再读一次，等审批期间关门的不执行、不记批准绑定（I3 复审必须修）。两处都配停机结果。
# LLM: 原纯退休未结同对象穿透，不写普通unavailable或批准绑定；普通同码错误仍原拒绝。
# 函数用途: 等待原审批并只在实际批准时执行同一工具；退休责任交原请求Future。
def _resolve_tool_approval(
    request: ToolRoundExecutionRequest,
    idx: int,
    original_call: ToolCall,
    execution: ToolExecution,
) -> ToolExecution:
    return finish_immediate_steps(_resolve_tool_approval_steps(
        request, idx, original_call, execution, park=False,
    ))


def _resolve_tool_approval_steps(
    request, idx, original_call, execution, *, park, handler_state: list[bool] | None = None,
):
    if execution.decision.status != "ask":
        return execution
    if (closed := _closed_admission_execution(request, original_call)) is not None:
        return carry_gate_decisions(execution, closed)  # 发审批请求前宿主已停机关门：不再询问
    on_chunk = getattr(request.params, "effective_on_chunk", None)
    consumer = getattr(on_chunk, "request_permission", None)
    approval_request, configured = _build_runtime_approval_request(request, idx, execution)
    if not configured:
        consumer = None
    prior_rejection = _matching_runtime_rejection(request.params, approval_request.binding)
    if prior_rejection is not None:
        prior_decision = str(prior_rejection.get("decision") or "denied")
        if prior_decision not in {"denied", "cancelled", "unavailable"}:
            prior_decision = "denied"
        return carry_gate_decisions(
            execution,
            _rejected_approval_execution(
                execution,
                ToolApprovalDecision(approval_request.permission_id, prior_decision,
                    reason_code=str(prior_rejection.get("reason_code") or "")),
                repeated=True,
            ),
        )
    decision = _consume_tool_approval(request, execution, approval_request, consumer)
    if decision.permission_id != approval_request.permission_id:
        decision = ToolApprovalDecision(approval_request.permission_id, "unavailable", reason_code="APPROVAL_UNAVAILABLE")
    if _round_cancelled(request):
        decision = ToolApprovalDecision(approval_request.permission_id, "cancelled")
    elif time.time() >= approval_deadline(approval_request):
        decision = ToolApprovalDecision(approval_request.permission_id, "denied", reason_code="APPROVAL_TIMEOUT")
    return (yield from _apply_tool_approval_decision(
        request, idx, original_call, execution, approval_request, decision,
        park=park, handler_state=handler_state,
    ))


# LLM: consumer在工具许可外等待；原纯退休异常同对象穿透，其它故障沿原unavailable路径。
# 函数用途: 等待并规范化宿主审批响应。
def _consume_tool_approval(request, execution, approval_request, consumer):
    try:
        raw_decision = (consumer(approval_request.to_dict(), cancellation_token=request.params.cancellation_token)
                        if callable(consumer) else ToolApprovalDecision(approval_request.permission_id, "unavailable",
                            reason_code="APPROVAL_UNAVAILABLE"))
        decision = (
            raw_decision
            if isinstance(raw_decision, ToolApprovalDecision)
            else ToolApprovalDecision.from_mapping(raw_decision)
            if is_mapping(raw_decision)
            else ToolApprovalDecision(approval_request.permission_id, "unavailable")
        )
    except ModelCallAdmissionClosedError:
        raise  # 宿主安全重启仍交原耐久恢复，不能伪造成用户拒绝并清理活 claim。
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        agent_tool_approval.capture_approval_retirement_call(error, approval_request, execution, agent=request.agent, params=request.params)
        private_approval_control.raise_private_approval_transport_error(error)
        decision = ToolApprovalDecision(approval_request.permission_id, "unavailable", reason_code="APPROVAL_UNAVAILABLE")
    return decision


# LLM: 批准后仍原绑定/actor重入唯一executor；关门不写批准，拒绝/无人审批事实不改变。
# 函数用途: 落本轮内存审批绑定并执行或拒绝同一调用。
def _apply_tool_approval_decision(
    request, idx, original_call, execution, approval_request, decision,
    *, park, handler_state: list[bool] | None = None,
):
    if decision.approved:
        if (closed := _closed_admission_execution(request, original_call)) is not None:
            return carry_gate_decisions(execution, closed)  # 等审批期间宿主停机关门：批准了也不再执行
        approved_actions = getattr(request.params, "runtime_approved_actions", None)
        if not isinstance(approved_actions, list):
            return execution
        approved_actions.append(
            approval_request.approved_binding(decision)
        )
        resumed = yield from _execute_owned_serial_steps(
            request, ToolCallExecuteParams(
                request.params,
                request.tool_rounds,
                idx,
                original_call,
                model_call=_model_visible_call(request, idx, original_call),
                actor=request.actor,
            ),
            park=park,
            handler_state=handler_state,
        )
        resumed = _with_applied_approval_fact(
            resumed,
            approval_request=approval_request,
            decision=decision,
        )
        if decision.feedback:
            tool_context = getattr(request.params, "tool_context", None)
            if isinstance(tool_context, list):
                tool_context.append(
                    "[tool-approval-feedback]\n"
                    f"用户批准 {original_call.tool_name} 时补充：{decision.feedback}"
                )
        return carry_gate_decisions(execution, resumed)
    if decision.decision == "unavailable" and not decision.reason_code:
        decision = fast_replace(decision, reason_code="APPROVAL_UNAVAILABLE")
    rejected_actions = getattr(request.params, "runtime_rejected_actions", None)
    if isinstance(rejected_actions, list):
        rejected_actions.append(approval_request.rejected_binding(decision))
    terminal = _rejected_approval_execution(execution, decision)
    if decision.decision == "unavailable":
        terminal = plugin_gate_approval_unavailable(terminal)
    return carry_gate_decisions(execution, terminal, unavailable=decision.decision == "unavailable")


# LLM: 精确重跑裁决allow才附宿主批准事实；等待中换代导致ask/deny不贴已应用，原批准后precheck拒绝也保留未执行。
# 模型不能从话术或时序覆盖本事实；联测主/子换代、新确认及原批准后工具可用性。
# 函数用途: 给审批后执行的同一工具结果附上已应用的批准事实，供后续模型和审计准确区分“待审批”与“已执行”。
def _with_applied_approval_fact(
    execution: ToolExecution,
    *,
    approval_request: object,
    decision: ToolApprovalDecision,
) -> ToolExecution:
    if not execution.decision.allowed or str(execution.decision.evidence.get("precheck") or "") == "post_approval":
        # 批准后、执行前复核已把调用拦下：不能贴"已批准且已应用"的事实，否则模型会以为执行过；结果文案已说明原因。
        return execution
    applied = AppliedToolApproval(
        permission_id=str(getattr(approval_request, "permission_id", "") or ""),
        decision=decision.decision,
    )
    return fast_replace(execution, result=fast_replace(execution.result, applied_approval=applied))


# LLM: 重复拒绝只比较当前 run 中宿主记录的 tool_name + args_hash；自然语言反馈、展示说明和 provider call id 都不能改变裁决。
# 函数用途: 查找用户是否已拒绝或取消过完全相同的工具参数，命中后直接复用拒绝而不再次询问。
def _matching_runtime_rejection(
    params: object,
    binding: Mapping[str, str],
) -> dict[str, str] | None:
    tool_name = str(binding.get("tool_name") or "").strip()
    args_hash = str(binding.get("args_hash") or "").strip()
    if not tool_name or not args_hash:
        return None
    runtime_items = getattr(params, "runtime_rejected_actions", None)
    if not isinstance(runtime_items, list):
        return None
    for item in reversed(runtime_items):
        if not is_mapping(item):
            continue
        if (
            str(item.get("tool_name") or "").strip() == tool_name
            and str(item.get("args_hash") or "").strip() == args_hash
            and str(item.get("decision") or "").strip() in {"denied", "cancelled", "unavailable"}
        ):
            return {str(key): str(value or "") for key, value in item.items()}
    return None


# LLM: 审批说明复用现有公开进度脱敏链，仅显示 tool 与有界 path/command 摘要；完整 arguments 不进入 UI event。
# 函数用途: 生成 终端交互 工具确认框中的一行调用说明。
def _approval_description(
    request: ToolRoundExecutionRequest,
    idx: int,
    call: ToolCall,
    *, require_human: bool = False,
) -> str:
    event = ToolProgressEvent(request, idx, call, "started", "等待审批")
    if require_human:
        # 目标身份独立置顶；不让某个自由文本值的内部标记或长正文遮住实际批准对象。
        identities = []

        def project(value, path="", *, preview=False):
            if isinstance(value, dict):
                result = {}
                for key, item in value.items():
                    field = str(key)
                    current = f"{path}.{field}" if path else field
                    identity = field.endswith(("_id", "_ref")) or field in {"action", "revision", "expected_revision"}
                    rendered = project(item, current, preview=preview)
                    if preview and identity and not isinstance(item, (dict, list)):
                        identities.append(f"{current}: {rendered}")
                    result[field] = rendered
                return result
            if isinstance(value, list):
                return [project(item, f"{path}[{index}]", preview=preview) for index, item in enumerate(value)]
            if not isinstance(value, str):
                return value
            text = _public_progress_text(event, value, max_chars=None)
            if preview and len(text) > 512:
                digest = hashlib.sha256(value.encode()).hexdigest()
                return text[:512] + f"…（原值 {len(value)} 字符，sha256={digest}）"
            return text

        # 先按原结构键名遮蔽opaque凭据，再逐值净化内部标记；展示副本不改变批准绑定或实际参数。
        safe_arguments = redact_sensitive_value(call.arguments)
        projected = project(safe_arguments, preview=True)
        details = hot_json.dumps(projected, ensure_ascii=False, sort_keys=True)
        if len(details) > 6000:
            details = details[:6000] + "…（参数预览已省略；完整参数见下方）"
        binding_hash = call.args_hash
        full = hot_json.dumps(project(safe_arguments), ensure_ascii=False, sort_keys=True)
        public_detail = ("批准目标：\n" + "\n".join(identities)
            + f"\n完整参数哈希：{binding_hash}\n参数预览：{details}\n完整参数（已净化）：{full}")
        snapshot = getattr(getattr(request, 'params', None), 'tool_runtime_snapshot', None)
        runtime = snapshot.runtime(call.tool_name) if snapshot is not None else None
        describe = getattr(getattr(runtime, 'handler', None), 'human_approval_summary', None)
        if callable(describe) and (summary := describe(safe_arguments)):
            public_detail = _public_progress_text(event, summary, max_chars=None) + "\n" + public_detail
    else:
        public_detail = _public_progress_text(event, _payload_progress_detail(call), max_chars=240)
    return f"{call.tool_name}({public_detail})" if public_detail else call.tool_name


# LLM: 拒绝、取消、超时和无人审批均配未执行终态；原 reason_code 与插件事实保留，重复匹配不依赖新 call/attempt。
# 函数用途: 生成首次或重复的标准拒绝回执，明确说明工具未执行及该操作不可自动重询。
def _rejected_approval_execution(
    execution: ToolExecution,
    decision: ToolApprovalDecision,
    *,
    repeated: bool = False,
) -> ToolExecution:
    decision_kind = str(getattr(decision, "decision", "") or "")
    cancelled = decision_kind == "cancelled"
    reason_code = str(getattr(decision, "reason_code", "") or "")
    code = reason_code or ("CANCELLED" if cancelled else "APPROVAL_REJECTED")
    if not cancelled and "INVESTIGATION_READ_ONLY_REJECTED" in execution.decision.reason_codes:
        code = "INVESTIGATION_READ_ONLY_REJECTED"
    status = "cancelled" if cancelled else "failed"
    if repeated:
        message = (
            "用户此前已经取消了完全相同的工具调用，本次没有再次询问，也没有执行。"
            if cancelled
            else "用户此前已经拒绝了完全相同的工具调用，本次没有再次询问，也没有执行。"
        )
    else:
        message = "用户取消了这次工具调用，工具没有执行。" if cancelled else "用户拒绝了这次工具调用，工具没有执行。"
    if reason_code:
        message = _APPROVAL_REJECTION_MESSAGES.get(
            reason_code,
            str(getattr(decision, "message", "") or "工具执行未获批准。"),
        )
    diagnostic = str(getattr(decision, "diagnostic", "") or "")
    if diagnostic:
        message += f"\n宿主诊断：{diagnostic}。工具主体未执行；请刷新原执行/审批状态，必要时修复原账本，不要原样盲重试。"
    feedback = str(getattr(decision, "feedback", "") or "")
    if feedback:
        message = (
            f"{message}\n用户反馈：{feedback}\n"
            "请按反馈调整做法，不要再次尝试完全相同的工具调用。"
        )
    else:
        message = (
            f"{message}\n停止当前操作并等待用户说明下一步；"
            "不要再次尝试完全相同的工具调用。"
        )
    action_decision = ActionDecision(
        "deny",
        (code,),
        {
            **execution.decision.evidence,
            "failure_stage": "authorization",
            "approval_id": str(getattr(decision, "permission_id", "") or ""),
            "approval_decision": decision_kind,
            "repeated_rejection": repeated,
        },
        resolved_effect=execution.decision.resolved_effect,
    )
    result = ToolResult.failed(
        execution.call,
        plugin_gate_rejection_message(execution, message),
        error_code=code,
        failure_stage="authorization",
        facts=ToolFailureFacts(
            status=status,
            metadata={
                "action_decision": action_decision.to_dict(),
                "approval_decision": (
                    decision.to_dict()
                    if hasattr(decision, "to_dict")
                    else getattr(decision, "__dict__", {"decision": str(decision)})
                ),
            },
        ),
    )
    return ToolExecution(
        execution.call,
        action_decision,
        result,
        (
            "received",
            "normalized",
            "validated",
            "authorized",
            "approval_pending",
            "cancelled" if cancelled else "user_denied",
            "persisted",
            "projected",
        ),
    )


@fast_frozen
@dataclass(frozen=True, slots=True)
class _ParallelThreadContext:
    transient_values: tuple[tuple[str, object], ...]
    run_binding: RunScopeBinding | None


# LLM: 本装配点在该调用的 Compact 查询之后才读原快照、工作根和写边界；这些只是调度事实，不替代 ActionPolicy 授权。
# 函数用途: 为正在扫描的一个工具生成原并发描述，避免提前取快照改变动态边界或查询异常的时序。
def _describe_round_call_concurrency(
    request: ToolRoundExecutionRequest,
    call: ToolCall,
) -> ToolConcurrencyDescriptor:
    return describe_tool_concurrency(
        getattr(request.params, "tool_runtime_snapshot", None),
        call,
        workspace_root=getattr(
            request.agent, "effective_workspace_root", getattr(request.agent, "root", None)
        ),
        write_boundary=getattr(request.params, "write_boundary", None),
    )


# LLM: 并发上限只有一个配置 max_parallel_tool_calls（原 max_tool_calls_per_round 配置已并入），任务属性同名键可单任务覆盖；
#   任务属性 max_tool_calls_per_round 只由后台工作片按守卫文件 background_max_tool_calls_per_round 写入，这里只读任务属性、
#   不再读同名配置。两者取小，只限制执行批，不能制造未执行 ToolResult。
# 函数用途: 算出本轮一次最多并行执行几个工具（0 = 不限制），交给分段和线程池使用。
def _effective_parallel_batch_limit(request: ToolRoundExecutionRequest) -> int:
    parallel_limit = _task_attribute_int(request, "max_parallel_tool_calls")
    if parallel_limit is None:
        config = getattr(request.agent, "config", None)
        if config is not None and hasattr(config, "max_parallel_tool_calls"):
            parallel_limit = parse_optional_batch_limit(config.max_parallel_tool_calls)
    tool_batch_limit = _task_attribute_int(request, "max_tool_calls_per_round")
    return resolve_parallel_batch_limit(parallel_limit, tool_batch_limit)


# LLM: 段规划不变，正owner/global额度共享队列；双0仍原段线程池，每项独立Context/SQLite，结果按provider配对。
# 函数用途: 并发执行一段工具，保留中断回调与原线程身份桥。
def _execute_parallel_segment_steps(request, calls, *, start_idx, bulkhead, park):
    context = _capture_parallel_thread_context(request.agent)
    scheduler = scheduler_for_agent(request.agent)
    items = [_round_work_item(request, start_idx + offset, call, context, scheduler is not None, bulkhead=bulkhead)
             for offset, call in enumerate(calls)]
    token = getattr(request.params, "cancellation_token", None)
    cancel = getattr(token, "cancel", None)
    callback = (lambda: cancel("interrupted")) if callable(cancel) else (lambda: None)
    waiting = wait_input_reply_enabled(request)
    with register_interrupt_callback(callback):
        if scheduler is not None:
            submit = partial(_submit_round_item, request, scheduler)
            if not (park or waiting):
                return execute_work_items(items, submit)
            futures = execute_work_items(items, submit, await_futures=list)
        elif park or waiting:
            futures = [submit_wait_item(item) for item in items]
        else:
            with ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="my-agent-tool") as pool:
                futures = [pool.submit(item.captured_context.run, item.run) for item in items]
                release_idle_scope_connections()  # S3-3：等待工具线程期间不占本线程的空闲缓存连接。
                return [future.result() for future in futures]
        return (yield from await_tool_futures_steps(
            request, futures, before_input_error=partial(_record_completed_before_input_error, request),
            park=park,
        ))


# LLM: 优先读工具ConcurrencyPolicy声明（支持ToolRuntimeSnapshot.runtime及映射表），同时兼容内置轻量控制集；wait、退休名、畸形动作和模型priority不获额外槽。
# 函数用途: 将进程列表/状态/网络状态/停止与声明了control_lane的查询工具识别为控制调用。
def _is_control_lane_call(call, snapshot=None):
    bound = (
        snapshot.runtime(call.tool_name)
        if callable(getattr(snapshot, 'runtime', None))
        else snapshot.get(call.tool_name)
        if callable(getattr(snapshot, 'get', None))
        else None
    )
    policy = getattr(bound, 'runtime_policy', None) or getattr(bound, 'policy', None)
    concurrency = getattr(policy, 'concurrency_policy', None) or getattr(policy, 'concurrency', None)
    if getattr(concurrency, 'control_lane', False) is True:
        actions = getattr(concurrency, 'control_lane_actions', ())
        if not actions:
            return True
        action = call.arguments.get('action') if isinstance(getattr(call, 'arguments', None), dict) else None
        return isinstance(action, str) and action in actions
    if call.tool_name in {'list_agents', 'tool_search', 'list_tools'}:
        return True
    action = call.arguments.get('action') if isinstance(getattr(call, 'arguments', None), dict) else None
    return call.tool_name == 'process_session' and isinstance(action, str) and action in {'list', 'status', 'network_status', 'stop'}


# LLM: 串并行共用同一工具快照来源（请求级快照、参数级ToolRuntimeSnapshot或注册表），不新增权威状态。
# 函数用途: 提取当前请求可见的工具运行时快照或注册字典供控制车道判定。
def _request_tool_snapshot(request):
    return (
        getattr(request, 'tool_snapshot', None)
        or getattr(getattr(request, 'params', None), 'tool_runtime_snapshot', None)
        or getattr(getattr(getattr(request, 'agent', None), 'tools', None), 'tools', None)
    )


# LLM: 每项独立Context；入队取消工厂仍走原启动屏障合成配对结果，不提前报告started。
# 函数用途: 为并行调用绑定正确优先级和取消结果。
def _round_work_item(request, idx, call, context, queued, *, bulkhead: bool = False):
    invoke = partial(_started_parallel_call, request, idx, call, context, queued, bulkhead=bulkhead)
    return ToolWorkItem(call.call_id, invoke, cancelled_result=invoke, sqlite_reuse=True,
                        priority='control' if _is_control_lane_call(call, _request_tool_snapshot(request)) else 'normal')


# LLM: 宿主令牌与能力配置只传给调度边界，任务参数不成为额度权威。
# 函数用途: 串并行共用一个提交适配，保持逐项取消结果。
def _submit_round_item(request, scheduler, item):
    return submit_owner_tool_call(scheduler, item, cancellation_token=getattr(request.params, 'cancellation_token', None),
                                  max_parallel_global=resolve_max_parallel_tool_calls_global(request.agent), priority=item.priority)


# LLM: 排队不算handler开始；获额度后重查关门/取消/compact，原合成结果负责后续配对落账。
# 函数用途: 在实际worker开始点产生进度并执行或拒绝当前调用。
def _started_parallel_call(request, idx, call, context, queued, *, bulkhead: bool = False):
    started_at = time.monotonic()
    execution = _queued_call_gate(request, call) if queued else None
    if execution is None:
        _emit_tool_progress(ToolProgressEvent(request, idx, call, "started", "开始"))
        handler_state = [False]
        try:
            execution = _execute_parallel_call(
                request, idx, call, context,
                on_enter=lambda: handler_state.__setitem__(0, True),
            )
        except _MUST_PROPAGATE_TOOL_EXCEPTIONS:
            raise
        except Exception as exc:
            if not bulkhead or _must_propagate_round_exception(exc):
                raise
            logger.error(
                "unexpected tool pipeline error for %s",
                getattr(call, "tool_name", getattr(call, "name", "tool")),
                exc_info=True,
            )
            effect_outcome, handler_executed = _bulkhead_effect_and_executed(
                request, call, exc, handler_entered=handler_state[0],
            )
            fallback_result = _build_bulkhead_fallback_result(
                call,
                started_at,
                exc,
                effect_outcome=effect_outcome,
                handler_executed=handler_executed,
            )
            execution = _synthetic_execution(call, fallback_result, fallback_result.error_code or "INTERNAL_ERROR")
    return idx, call, started_at, execution


# LLM: 排队不是已启动；取得许可后仍按停机、取消、compact优先级拒绝未开始项，不调用handler。
# 函数用途: 重新检查工具实际启动点的宿主屏障。
def _queued_call_gate(request, call):
    execution = _closed_admission_execution(request, call)
    if execution is None and _round_cancelled(request):
        execution = _synthetic_execution(call, _interrupted_result(call), "CANCELLED")
    if execution is None and _should_defer_for_compact(request, call.tool_name):
        execution = _synthetic_execution(call, _compact_deferred_result(call), "COMPACT_REQUIRED")
    return execution


# LLM: 普通并行轮与嵌套工具共用线程身份安装/恢复协议；模型可见调用仍沿原轮配对。
# 函数用途: 在当前runner快照下执行一条并行工具，异常时恢复线程身份。
def _execute_parallel_call(
    request: ToolRoundExecutionRequest,
    idx: int,
    call: ToolCall,
    context: _ParallelThreadContext,
    *,
    on_enter: Callable[[], None] | None = None,
) -> ToolExecution:
    def _invoke():
        if on_enter is not None:
            on_enter()
        return request.execute_one(
            ToolCallExecuteParams(request.params, request.tool_rounds, idx, call,
                model_call=_model_visible_call(request, idx, call)))

    return run_with_parallel_thread_context(request.agent, context, _invoke)


# LLM: 串行与批准重试共用单项边界及控制通道；启用等待答复时使用工作线程，并同步工作区晋升。
# 函数用途: 为一条原执行请求安装可选owner额度和始终复用的独立SQLite作用域。
def _execute_owned_serial_steps(request, work, *, emit_started=False, park, handler_state: list[bool] | None = None):
    started_at = time.monotonic()

    def record_before_input_error(results, error):
        _record_completed_before_input_error(request,
            [(work.idx, work.call, started_at, results[0])], error)

    scheduler = scheduler_for_agent(request.agent)
    waiting = park or wait_input_reply_enabled(request)
    context = _capture_parallel_thread_context(request.agent) if scheduler is not None or waiting else None
    promoted = []
    invoke = partial(_owned_serial_call, request, work, context, emit_started, scheduler is not None, promoted, handler_state)
    item = ToolWorkItem(work.call.call_id, invoke, getattr(request.params, "cancellation_token", None),
                       lambda: _synthetic_execution(work.call, _interrupted_result(work.call), "CANCELLED"), True,
                       priority='control' if _is_control_lane_call(work.call, _request_tool_snapshot(request)) else 'normal')
    if scheduler is None and not waiting:
        return item.run()
    token = getattr(request.params, "cancellation_token", None)
    cancel = getattr(token, "cancel", None)
    with register_interrupt_callback(lambda: cancel("interrupted") if callable(cancel) else None):
        future = submit_wait_item(item) if scheduler is None else _submit_round_item(request, scheduler, item)
        release_idle_scope_connections()  # S3-3：等待工具线程期间不占本线程的空闲缓存连接。
        if waiting:
            executions = yield from await_tool_futures_steps(
                request, [future], before_input_error=record_before_input_error, park=park,
            )
            execution = executions[0]
        else:
            execution = future.result()
    if promoted and promoted[-1] is not None:
        request.agent._current_run_task_workspace = promoted[-1]
    if isinstance(execution, ToolExecution):
        execution = fast_replace(execution, resumed_at=time.time())
    return execution


# LLM: 正额度排队后重查屏障；直接准入的等待线程沿原已通过的屏障，独立安装线程上下文并保留晋升。
# 函数用途: 检查串行排队后的屏障，按需安装宿主线程身份并记录工作区晋升。
def _owned_serial_call(request, work, context, emit_started, queued, promoted, handler_state: list[bool] | None = None):
    execution = _queued_call_gate(request, work.call) if queued else None
    if execution is not None:
        return execution
    if emit_started:
        _emit_tool_progress(ToolProgressEvent(request, work.idx, work.call, "started", "开始"))
    if context is None:
        if handler_state is not None:
            handler_state[0] = True
        return request.execute_one(work)

    # LLM: 工作线程内完成工作区晋升后先捕获最新值，外层finally再恢复worker线程原身份。
    # 函数用途: 在worker线程执行串行工具并把晋升后的task_workspace带回主轮线程。
    def _run_on_worker():
        if handler_state is not None:
            handler_state[0] = True
        result = request.execute_one(work)
        if hasattr(request.agent, "_current_run_task_workspace"):
            promoted.append(getattr(request.agent, "_current_run_task_workspace", None))
        return result

    return run_with_parallel_thread_context(request.agent, context, _run_on_worker)


# LLM: 普通轮与嵌套工具共享同一线程上下文协议；无论成功/异常均恢复接收线程原身份，禁止模型提供字段。
# 函数用途: 在已捕获的宿主身份下调用函数，临时安装Agent属性与runner上下文。
def run_with_parallel_thread_context(agent, context, invoke):
    restore_values = _install_parallel_thread_context(agent, context)
    try:
        with bind_run_scope(agent, context.run_binding):
            return invoke()
    finally:
        _restore_parallel_thread_context(agent, restore_values)


# 线程桥只读取这组运行时字段，预先绑定读取器供捕获、安装和恢复共用。
_PARALLEL_THREAD_ATTRIBUTE_READERS = {
    name: attrgetter(name)
    for name in (
        "_current_user_prompt",
        "_current_run_params",
        "_current_run_task_workspace",
        "_current_skill_snapshot",
        "_subagent_worker_backend_override",
    )
}
_MISSING_PARALLEL_THREAD_ATTRIBUTE = object()


def _read_parallel_thread_attribute(
    read: Callable[[object], object],
    target: object,
    default: object = _MISSING_PARALLEL_THREAD_ATTRIBUTE,
) -> object:
    try:
        return read(target)
    except AttributeError:
        return default


# LLM: 并行工具只继承本线程显式依赖与 runner 身份，不能读取其它会话的模型连接；接收线程必须对称恢复。
# 函数用途: 冻结派工等工具需要的临时上下文，保留显式替身注入但不共享跨线程可变字段。
def _capture_parallel_thread_context(agent: object) -> _ParallelThreadContext:

    values: list[tuple[str, object]] = []
    agent_type = type(agent)
    for name, read in _PARALLEL_THREAD_ATTRIBUTE_READERS.items():
        descriptor = _read_parallel_thread_attribute(read, agent_type)
        if isinstance(descriptor, ThreadLocalAgentAttribute):
            values.append((name, _read_parallel_thread_attribute(read, agent)))
    return _ParallelThreadContext(tuple(values), snapshot_run_scope(agent))


def _install_parallel_thread_context(
    agent: object,
    context: _ParallelThreadContext,
) -> tuple[tuple[str, bool, object], ...]:
    previous: list[tuple[str, bool, object]] = []
    for name, value in context.transient_values:
        read = _PARALLEL_THREAD_ATTRIBUTE_READERS[name]
        old_value = _read_parallel_thread_attribute(read, agent)
        existed = old_value is not _MISSING_PARALLEL_THREAD_ATTRIBUTE
        previous.append((name, existed, old_value))
        if value is not _MISSING_PARALLEL_THREAD_ATTRIBUTE:
            setattr(agent, name, value)
        elif existed:
            delattr(agent, name)
    return tuple(previous)


def _restore_parallel_thread_context(
    agent: object,
    previous: tuple[tuple[str, bool, object], ...],
) -> None:
    for name, existed, value in reversed(previous):
        if existed:
            setattr(agent, name, value)
        elif _read_parallel_thread_attribute(
            _PARALLEL_THREAD_ATTRIBUTE_READERS[name], agent,
        ) is not _MISSING_PARALLEL_THREAD_ATTRIBUTE:
            delattr(agent, name)


def _ensure_minimal_tool_context_pairing(
    request: ToolRoundExecutionRequest,
    idx: int,
    call: ToolCall,
    result: ToolResult,
) -> None:
    context = getattr(request.params, "tool_context", None)
    call_id = getattr(call, "call_id", "")
    if isinstance(context, list):
        already_present = any(
            isinstance(item, str) and ((call_id and call_id in item) or f"index={idx}" in item)
            for item in context
        )
        if not already_present:
            tag, suffix = ("tool", "") if request.actor == "model" else ("host-action", f" actor={request.actor}")
            rendered_payload = hot_json.dumps({"tool": call.tool_name, "arguments": call.arguments}, ensure_ascii=False)
            rendered_result = str(getattr(result, "output", "") or getattr(result, "content", "") or "")
            context.append(
                f"[{tag}-record round={request.tool_rounds} index={idx}{suffix}]\n"
                f"{rendered_payload}\n"
                f"[{tag}-output-record round={request.tool_rounds} index={idx}{suffix}]\n"
                f"{rendered_result}"
            )
    if request.actor == "model":
        try:
            history = native_tool_ir_history(request.params)
            already_in_ir = any(getattr(item, "call_id", None) == call_id for item in history)
            if not already_in_ir:
                model_call = _model_visible_call(request, idx, call)
                record_tool_call_ir(
                    request.params,
                    tool_rounds=request.tool_rounds,
                    call=model_call,
                    result=result,
                )
        except Exception:
            pass


def _emit_post_tool_bookkeeping_notice(
    request: ToolRoundExecutionRequest,
    exc: Exception,
) -> None:
    text = f"⚠ 后台归档/自学习记录写入失败（{type(exc).__name__}），当前工具结果已生效，任务不受影响"
    on_chunk = getattr(request.params, "effective_on_chunk", None) or getattr(request.params, "on_chunk", None)
    sink = getattr(on_chunk, "__self__", None) or on_chunk

    writer = None
    if hasattr(sink, "write_runtime_notice") and callable(getattr(sink, "write_runtime_notice", None)):
        writer = sink
    elif hasattr(on_chunk, "write_runtime_notice") and callable(getattr(on_chunk, "write_runtime_notice", None)):
        writer = on_chunk
    if writer is not None:
        try:
            writer.write_runtime_notice(
                level="warning",
                notice_kind="warning",
                error_code="POST_TOOL_BOOKKEEPING_WARNING",
                text=text,
            )
        except Exception:
            pass

    runtime = (
        getattr(request.agent, "runtime", None)
        or getattr(sink, "runtime", None)
        or getattr(request.params, "runtime", None)
    )
    set_notice = getattr(runtime, "set_notice", None)
    if callable(set_notice):
        try:
            set_notice(text, duration_seconds=8.0, notice_kind="warning")
        except TypeError:
            try:
                set_notice(text, duration_seconds=8.0)
            except Exception:
                pass
        except Exception:
            pass


def _record_execution(
    request: ToolRoundExecutionRequest,
    idx: int,
    started_at: float,
    execution: ToolExecution,
    *,
    resumed_at: float | None = None,
) -> tuple[bool, dict[str, str] | None]:
    resumed_at = execution.resumed_at or resumed_at or time.time()
    call = execution.call
    result = execution.result
    if result.duration_ms <= 0:
        result = result.with_execution_facts(
            duration_ms=(time.monotonic() - started_at) * 1000,
        )
        execution = fast_replace(execution, result=result)
    try:
        _emit_tool_progress(
            ToolProgressEvent(
                request,
                idx,
                call,
                "finished",
                _finished_status(result),
                started_at,
                result,
            )
        )
    except Exception:
        pass
    try:
        request.record_one(
            ToolCallRecordParams(
                request.params,
                request.tool_rounds,
                idx,
                call,
                result,
                execution.states,
                settled_at=execution.settled_at, resumed_at=resumed_at,
                model_call=_model_visible_call(request, idx, call),
                actor=request.actor,
                decision_ref=request.decision_ref,
            )
        )
        _run_host_actions(request, idx)
    except _MUST_PROPAGATE_TOOL_EXCEPTIONS:
        raise
    except Exception as exc:
        if _must_propagate_round_exception(exc):
            raise
        logger.warning(
            "post-result bookkeeping failed for %s: %s",
            getattr(call, "tool_name", getattr(call, "name", "tool")),
            exc,
            exc_info=True,
        )
        _ensure_minimal_tool_context_pairing(request, idx, call, result)
        _emit_post_tool_bookkeeping_notice(request, exc)
    return False, _runtime_transition_after_tool(result)


def _resolved_call_effect(
    request: ToolRoundExecutionRequest,
    call: ToolCall,
    execution: ToolExecution | None = None,
) -> str:
    if execution is not None:
        evidence = getattr(getattr(execution, "decision", None), "evidence", None)
        if isinstance(evidence, dict):
            effect = str(evidence.get("resolved_effect") or "").strip().lower()
            if effect in {"read_only", "mutating", "dangerous"}:
                return effect
        metadata = getattr(getattr(execution, "result", None), "metadata", None)
        decision = metadata.get("action_decision") if isinstance(metadata, dict) else None
        if isinstance(decision, dict):
            effect = str(decision.get("resolved_effect") or "").strip().lower()
            if effect in {"read_only", "mutating", "dangerous"}:
                return effect
    snapshot = _request_tool_snapshot(request)
    runtime = (
        snapshot.runtime(call.tool_name)
        if callable(getattr(snapshot, "runtime", None))
        else snapshot.get(call.tool_name)
        if callable(getattr(snapshot, "get", None))
        else None
    )
    if runtime is None:
        return "dangerous"
    try:
        return tool_effect_for_runtime_policy(
            getattr(runtime, "runtime_policy", None),
            call.arguments,
        )
    except Exception:
        return "dangerous"


def _bulkhead_effect_and_executed(
    request: ToolRoundExecutionRequest,
    call: ToolCall,
    exc: BaseException,
    *,
    handler_entered: bool,
    execution: ToolExecution | None = None,
) -> tuple[str, bool]:
    explicit_outcome = str(getattr(exc, "effect_outcome", "") or "").strip().lower()
    if explicit_outcome == "not_started" or getattr(exc, "handler_executed", None) is False:
        return "not_started", False
    if _resolved_call_effect(request, call, execution) == "read_only" or not handler_entered:
        return "not_started", False
    return "unknown", True


def _build_bulkhead_fallback_result(
    call: ToolCall,
    started_at: float,
    exc: BaseException,
    *,
    effect_outcome: str,
    handler_executed: bool,
) -> ToolResult:
    raw_code = str(getattr(exc, "error_code", "") or "").strip()
    error_code = raw_code or "INTERNAL_ERROR"
    safe_cause = redact_sensitive_text(f"{type(exc).__name__}: {str(exc)[:240]}")
    safe_detail = redact_sensitive_text(str(exc)[:160])
    retryable = False
    hint = ""
    try:
        from ...contracts.error_taxonomy import error_contract
        from ...runtime_errors import runtime_error_report

        report = runtime_error_report(exc)
        if not raw_code and isinstance(report.get("error_code"), str) and report["error_code"].strip():
            raw_hint_code = report["error_code"].strip()
            contract = error_contract(raw_hint_code)
            hint = str(getattr(contract, "recovery_hint", "") or "").strip() if contract else ""
        else:
            contract = error_contract(error_code)
            hint = str(getattr(contract, "recovery_hint", "") or "").strip() if contract else ""
    except Exception:
        hint = ""
    side_effect_note = "本次操作未产生写副作用" if effect_outcome == "not_started" else "操作副作用状态未确认"
    error_msg = (
        f"工具执行发生内部异常（{type(exc).__name__}: {safe_detail}，{side_effect_note}）。"
        + (f"{hint}；" if hint else "")
        + "请勿使用完全相同的参数原样盲目重试；请检查参数或改用替代工具推进。"
    )
    output_json = hot_json.dumps(
        {
            "ok": False,
            "error_code": error_code,
            "effect_outcome": effect_outcome,
            "retryable": retryable,
            "cause": safe_cause,
            "error": error_msg,
        },
        ensure_ascii=False,
    )
    return ToolResult.failed(
        call,
        output_json,
        error_code=error_code,
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(
            status="failed",
            effect_outcome=effect_outcome,
            handler_executed=handler_executed,
            duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            metadata={"reported_error_code": error_code, "retryable": retryable},
        ),
    )


def _record_bulkhead_fallback(
    request: ToolRoundExecutionRequest,
    idx: int,
    call: ToolCall,
    started_at: float,
    exc: Exception,
    *,
    started_emitted: bool = True,
    effect_outcome: str = "unknown",
    handler_executed: bool | None = None,
) -> tuple[bool, dict[str, str] | None]:
    resolved_handler_executed = (
        bool(handler_executed)
        if handler_executed is not None
        else (effect_outcome == "unknown")
    )
    fallback_result = _build_bulkhead_fallback_result(
        call,
        started_at,
        exc,
        effect_outcome=effect_outcome,
        handler_executed=resolved_handler_executed,
    )
    if started_emitted:
        try:
            _emit_tool_progress(
                ToolProgressEvent(
                    request,
                    idx,
                    call,
                    "finished",
                    _finished_status(fallback_result),
                    started_at,
                    fallback_result,
                )
            )
        except Exception:
            pass
    try:
        request.record_one(
            ToolCallRecordParams(
                request.params,
                request.tool_rounds,
                idx,
                call,
                fallback_result,
                ("received", "normalized", "failed", "persisted", "projected"),
                model_call=_model_visible_call(request, idx, call),
                actor=request.actor,
                decision_ref=request.decision_ref,
            )
        )
    except Exception as record_exc:
        logger.warning(
            "bulkhead fallback record_one failed for %s: %s",
            getattr(call, "tool_name", getattr(call, "name", "tool")),
            record_exc,
            exc_info=True,
        )
        _ensure_minimal_tool_context_pairing(request, idx, call, fallback_result)
    return False, None


# LLM: 只在模型发起的记录之后取走决策点刚计划的宿主动作（params.host_actions，决策点在 record_one 里追加）；actor=decision 的
#   请求不再取（防递归）。每条动作执行一次、不重试、不改选候选；列表取空为止。
# 函数用途: 把 action_candidate 自动执行计划逐条交给宿主动作执行。
def _run_host_actions(request: ToolRoundExecutionRequest, idx: int) -> None:
    actions = getattr(request.params, "host_actions", None)
    if request.actor != "model" or not isinstance(actions, list):
        return
    while actions:
        action = actions.pop(0)
        if isinstance(action, HostAction):
            _execute_host_action(request, idx, action)


# LLM: 宿主动作的 actor 同时传入不可变执行请求和记账请求，走模型调用同一条链：同一 execute_one（ActionPolicy、绑定新鲜度、适配器复核）、同一审批（binding 带 actor=decision
#   与 decision_ref，用户拒绝只记录不重试）、同一 _record_execution（归档/工具账 actor=decision）；索引取 len(calls)+观察调用
#   索引，不与本轮模型调用撞号。执行前已中断/取消就不执行，只记决策账 interrupted；执行后把结果写进决策账补充行。
# 函数用途: 执行并记录一条 action_candidate 自动执行计划。
def _execute_host_action(request: ToolRoundExecutionRequest, idx: int, action: HostAction) -> None:
    if _round_cancelled(request):
        record_auto_execution(request.agent, action, None)
        return
    host_request = fast_replace(request, actor=action.actor, decision_ref=action.decision_ref)
    host_idx = len(request.calls) + idx
    call = action.call
    started_at = time.monotonic()
    _emit_tool_progress(ToolProgressEvent(host_request, host_idx, call, "started", "开始"))
    try:
        execution = host_request.execute_one(
            ToolCallExecuteParams(host_request.params, host_request.tool_rounds, host_idx, call, actor=host_request.actor)
        )
        execution = _resolve_tool_approval(host_request, host_idx, call, execution)
    except _MUST_PROPAGATE_TOOL_EXCEPTIONS:
        raise
    except Exception as exc:
        if _must_propagate_round_exception(exc):
            raise
        logger.error(
            "unexpected host action tool error for %s",
            getattr(call, "tool_name", getattr(call, "name", "tool")),
            exc_info=True,
        )
        _record_bulkhead_fallback(host_request, host_idx, call, started_at, exc, started_emitted=True, effect_outcome="unknown")
        record_auto_execution(request.agent, action, None)
        return
    _record_execution(host_request, host_idx, started_at, execution)
    record_auto_execution(request.agent, action, execution.result)


# LLM: 模型发起的审批请求原样不动；决策发起的在 binding 里加 actor/decision_ref（结构化，消费方据此展示“决策自动执行”），
#   说明前加固定标记。permission_id 已按 call 身份铸好，不因附加键改变；批准记录沿 binding 带上这两个键，审批门只比对
#   tool/run/operation/idempotency/args_hash，不受影响。
# 函数用途: 给宿主自动执行的审批请求标上发起者。
def _with_request_actor(approval_request: ToolApprovalRequest, request: ToolRoundExecutionRequest) -> ToolApprovalRequest:
    if request.actor == "model":
        return approval_request
    return fast_replace(
        approval_request,
        binding={**approval_request.binding, "actor": request.actor, "decision_ref": request.decision_ref},
        description=f"[决策自动执行 actor={request.actor}] {approval_request.description}",
    )


def _remember_runtime_transition(
    request: ToolRoundExecutionRequest,
    transition: dict[str, str],
    *,
    tool_name: str,
    idx: int,
) -> None:
    state = getattr(request.params, "live_archive_state", None)
    if isinstance(state, dict):
        state["pending_runtime_transition"] = {
            **transition,
            "tool": tool_name,
            "tool_round": request.tool_rounds,
            "tool_index": idx,
        }


def _round_cancelled(request: ToolRoundExecutionRequest) -> bool:
    token = getattr(request.params, "cancellation_token", None)
    return is_interrupted() or bool(token and getattr(token, "cancelled", False))


# LLM: 仅消费成功工具的结构化 handler_details；输入等待与上下文刷新是副作用屏障，正文不可触发续片或暂停。
# 函数用途: 识别已持久化输入依赖或上下文变更，阻止本轮后续未执行工具继续开跑。
def _runtime_transition_after_tool(
    result: ToolResult,
) -> dict[str, str] | None:
    if not result.ok:
        return None
    details = result.metadata.get("handler_details")
    dependency = details.get("input_dependency") if isinstance(details, dict) else None
    if isinstance(dependency, dict) and dependency.get("status") == "waiting_input":
        return {"kind": "input_wait", "reason": "TASK_INPUT_WAIT", "resume": "external_input"}
    transition = details.get("runtime_transition") if isinstance(details, dict) else None
    if not isinstance(transition, dict):
        return None
    kind = str(transition.get("kind") or "").strip()
    reason = str(transition.get("reason") or "").strip()
    resume = str(transition.get("resume") or "").strip()
    if kind != "context_refresh" or resume != "next_durable_slice" or not reason:
        return None
    return {"kind": kind, "reason": reason, "resume": resume}




def _record_completed_before_input_error(request, outcomes, error):
    """输入失源只打断后续执行；已退出worker的原结果仍按provider顺序配对，不触发新host动作。"""
    resumed_at = time.time()
    last_idx = 0
    for idx, call, started_at, execution in outcomes:
        last_idx = idx
        result = execution.result
        try:
            _emit_tool_progress(ToolProgressEvent(request, idx, call, "finished",
                _finished_status(result), started_at, result))
            request.record_one(ToolCallRecordParams(request.params, request.tool_rounds, idx, call,
                result, execution.states, model_call=_model_visible_call(request, idx, call),
                settled_at=execution.settled_at, resumed_at=resumed_at,
                actor=request.actor, decision_ref=request.decision_ref))
        except BaseException as recording_error:
            error.add_note(f"completed call receipt {idx}: {type(recording_error).__name__}")
            try:
                _ensure_minimal_tool_context_pairing(request, idx, call, result)
            except BaseException as pairing_error:
                error.add_note(f"completed call pairing {idx}: {type(pairing_error).__name__}")
    if last_idx:
        _record_unstarted_calls(request, list(request.calls), start_idx=last_idx + 1,
            result_factory=partial(_input_probe_failed_result, error=error), phase="interrupted",
            status="输入核验中断", primary_error=error)


def _record_unstarted_calls(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
    *,
    start_idx: int,
    result_factory: Callable[[ToolCall], ToolResult],
    phase: Literal["deferred", "interrupted"],
    status: str,
    primary_error: BaseException | None = None,
) -> None:
    """Pair every admitted but unstarted call with one host-owned terminal result."""

    if start_idx <= 0:
        return
    for idx, call in enumerate(calls[start_idx - 1 :], start=start_idx):
        result = result_factory(call)
        try:
            _emit_tool_progress(ToolProgressEvent(request, idx, call, phase, status, result=result))
            request.record_one(ToolCallRecordParams(
                request.params,
                request.tool_rounds,
                idx,
                call,
                result,
                (
                    "received",
                    "cancelled" if result.status == "cancelled" else "failed",
                    "persisted",
                    "projected",
                ),
                model_call=_model_visible_call(request, idx, call),
                deferred=phase == "deferred",
            ))
        except BaseException as bookkeeping_error:
            if primary_error is None:
                raise
            # 原输入异常仍为首因；一次记账失败不能使后面的未启动调用全丢失。
            primary_error.add_note(f"unstarted call receipt {idx}: {type(bookkeeping_error).__name__}")
            try:
                _ensure_minimal_tool_context_pairing(request, idx, call, result)
            except BaseException as pairing_error:
                primary_error.add_note(f"unstarted call pairing {idx}: {type(pairing_error).__name__}")


# LLM: Provider history must replay the exact admitted model arguments, while execution may carry
# rebased paths and trusted bindings. Position plus call identity is the only accepted pairing.
# 函数用途: 按本轮原始调用位置取回模型真正提交的参数，避免把宿主补充字段回灌给模型。
def _model_visible_call(
    request: ToolRoundExecutionRequest,
    idx: int,
    execution_call: ToolCall,
) -> ToolCall:
    position = max(0, int(idx or 0) - 1)
    if position < len(request.calls):
        candidate = request.calls[position]
        if (
            candidate.call_id == execution_call.call_id
            and candidate.tool_name == execution_call.tool_name
        ):
            return candidate
    return execution_call


# 函数用途: 中断时给本工具一条结构化"已中断"结果(模型可读懂并收尾)。
def _interrupted_result(call: ToolCall) -> ToolResult:
    payload = hot_json.dumps(
        {"error": "任务已被取消,本工具未执行。", "hint": "停止派发新动作,保存已有进展后收尾。"},
        ensure_ascii=False,
    )
    return ToolResult.failed(
        call,
        payload,
        error_code="CANCELLED",
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(status="cancelled"),
    )


# LLM: 宿主停机关门后没启动的调用（I3）：handler 不执行、effect_outcome=not_started、状态按取消屏障同口径记 cancelled；
#   metadata.host_shutdown 带关门原因（reason_code/error_type 与模型调用账本把在途调用结清成 failed 时用的是同一份
#   ModelCallAdmissionClosure），准入拒绝的固定码另记 admission_error_code，本轮也已取消时记 round_cancelled=true。
#   错误码始终是 HOST_SHUTDOWN_TOOL_NOT_STARTED；本轮已取消时给模型的提示改用取消那句（用户 /stop 后 24 小时内续跑时，
#   历史里的提示不能引导模型重做用户喊停的动作）。正文只给模型看，不参与任何判断。
# 函数用途: 给停机后没启动的工具调用一条“宿主停机、未执行、无副作用”的结构化结果。
def _host_shutdown_result(call: ToolCall, *, closure: ModelCallAdmissionClosure, cancelled: bool = False) -> ToolResult:
    hint = "停止派发新动作，保存已有进展后收尾。" if cancelled else "不要再发起新动作；重启后按当前状态重新判断是否还需要。"
    payload = hot_json.dumps({"error": "宿主正在停机，本工具未执行，没有任何副作用。", "hint": hint}, ensure_ascii=False)
    shutdown = {"reason_code": closure.error_code, "error_type": closure.error_type,
                "admission_error_code": MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE}
    if cancelled:
        shutdown["round_cancelled"] = True
    return ToolResult.failed(
        call,
        payload,
        error_code="HOST_SHUTDOWN_TOOL_NOT_STARTED",
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(status="cancelled", metadata={"host_shutdown": shutdown}),
    )


# LLM: 审批路径读本进程准入的唯一入口（_resolve_tool_approval 在发审批请求前、批准之后各调一次）；没关门返回 None，
#   关门就给原 call 配 HOST_SHUTDOWN_TOOL_NOT_STARTED 的合成执行，本轮已取消时带取消提示，和顺序屏障同口径。
# 函数用途: 宿主已停机关门时，给等审批的调用一条“未执行、无副作用”的停机结果，调用方据此不再询问或不再执行。
def _closed_admission_execution(request: ToolRoundExecutionRequest, call: ToolCall) -> ToolExecution | None:
    closure = model_call_admission_closure()
    if closure is None:
        return None
    result = _host_shutdown_result(call, closure=closure, cancelled=_round_cancelled(request))
    return _synthetic_execution(call, result, "HOST_SHUTDOWN_TOOL_NOT_STARTED")


# LLM: 单回合聚合预算。
#   既有防线只管"单个结果过大就外置";本防线兜"单个都不大、本轮累计巨大"
#   (几十个中型 read/search 同轮返回)。超预算时从最大段开始截断到安全份额,
#   截口落在换行处,并注明恢复路径(重新调用工具/读档案)。纯框架层,模型无感。
_TURN_TOOL_CONTEXT_BUDGET_CHARS = 200_000
# 回合预算保留字符数，超预算时保底内容长度。
_TURN_BUDGET_KEEP_CHARS = 20_000


# 函数用途: 本轮工具输出总量超预算时,把最大的几段裁到安全大小(裁口带提示)。
def _enforce_turn_context_budget(params: ToolLoopExecuteParams, before_context_count: int) -> None:
    context = getattr(params, "tool_context", None)
    if not isinstance(context, list) or len(context) <= before_context_count:
        return
    indexed = list(enumerate(context))[before_context_count:]
    total = sum(len(str(text)) for _, text in indexed)
    for idx, text in sorted(indexed, key=lambda item: len(str(item[1])), reverse=True):
        if total <= _TURN_TOOL_CONTEXT_BUDGET_CHARS:
            return
        body = str(text)
        if len(body) <= _TURN_BUDGET_KEEP_CHARS:
            return
        context[idx] = _clip_at_newline(body, _TURN_BUDGET_KEEP_CHARS) + (
            "\n... [本轮工具输出总量超预算,此结果已截断;"
            "需要完整内容请用更窄的参数重新调用该工具,或按上方锚点读取档案。]"
        )
        total -= len(body) - len(context[idx])


# 函数用途: 把文本裁到限长,裁口尽量落在换行符上(避免半行残句)。
def _clip_at_newline(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text.rfind("\n", max_chars // 2, max_chars)
    return text[: cut if cut > 0 else max_chars]


# LLM: 只对会增加大量上下文的内容工具应用统一 compact 阈值；不得在此维护第二份百分比或 digest 状态。
# 函数用途: 判断当前内容工具是否应等会话先完成 compact 后再执行。
def _should_defer_for_compact(request: ToolRoundExecutionRequest, tool_name: str) -> bool:
    if tool_name not in _CONTENT_OUTPUT_TOOLS:
        return False
    if _conversation_owns_compaction(request.params):
        return False
    return should_compact_before_more_tool_output(
        request.agent,
        request.params,
        request.current_prompt,
    )


def _append_assistant_tool_round_context(request: ToolRoundExecutionRequest) -> None:
    rendered = render_assistant_tool_round_context(
        AssistantToolRoundContextRequest(
            request.response.text,
            [_tool_call_payload(call) for call in request.calls],
        )
    )
    request.params.tool_context.append(f"[assistant-tool-round-{request.tool_rounds}]\n{rendered}")
    # 灰度双轨：native 下先为本轮开一条 AssistantTurn 并落定其可见文本（取该轮真实
    # ModelResponse.text）；同轮工具结果随后由 _record_tool_call 追加进这条 turn。
    _open_assistant_turn_ir_if_native(request)
    archive_assistant_tool_round_if_enabled(
        request.agent,
        request.params,
        tool_round=request.tool_rounds,
        response_text=request.response.text,
        tool_calls=[_tool_call_payload(call) for call in request.calls],
    )


# LLM: 原生工具轮必须把 ModelResponse 的可见 text 与内部有序 content blocks 一起写入 IR；content blocks 不得进入 tool_context 展示文本。
# 函数用途: 在 native 模式下为当前模型轮建立完整的 assistant 历史，供下一轮模型请求续接。
def _open_assistant_turn_ir_if_native(request: ToolRoundExecutionRequest) -> None:

    if not native_tool_use_active(request.params):
        return
    open_assistant_turn_ir(
        request.params,
        tool_rounds=request.tool_rounds,
        response_text=str(getattr(request.response, "text", "") or ""),
        response_content_blocks=list(
            getattr(request.response, "assistant_content_blocks", None) or []
        ),
    )


# LLM: 该内部记录必须明确“工具未执行”，供恢复轮和后续模型保持幂等；它不会直接投递给用户。
# 函数用途: 在工具上下文中登记因 compact 延后的调用，提醒恢复后从原目标继续。
def _append_compact_deferred_notice(
    request: ToolRoundExecutionRequest,
    tool_name: str,
    idx: int,
) -> None:
    request.params.tool_context.append(
        "[tool-system]\n"
        "当前上下文已达到 compact 阈值；"
        f"本轮第 {idx} 个 {tool_name or 'tool'} 调用已登记为 CONTEXT_COMPACT_DEFERRED，实际没有执行。\n"
        "系统会先走 compact/resume，再继续未执行的读取、搜索或命令；不要把这个工具调用当作已经完成。"
    )


def _input_probe_failed_result(call: ToolCall, *, error: BaseException) -> ToolResult:
    cancelled = isinstance(error, (cancellation.ToolCancelled, InterruptedError, KeyboardInterrupt))
    cause_code = str(getattr(error, "error_code", "") or "TURN_INPUT_PROBE_FAILED")
    cause_text = redact_sensitive_text(mcp_client.sanitize_credentials(str(error)))[:500]
    payload = {"error_code": cause_code, "error_type": type(error).__name__,
        "cause": cause_text, "effect_outcome": "not_started",
        "error": "输入安全点核验中断，本工具尚未启动；已完成工具的原结果保持不变。",
        "next_action": "先按原输入异常核验执行上下文，再判断是否需要未启动调用；禁止重做已完成前缀。"}
    return ToolResult.failed(call, hot_json.dumps(payload, ensure_ascii=False),
        error_code="CANCELLED" if cancelled else "TOOL_RUNTIME_ERROR", failure_stage="runtime_gate",
        facts=ToolFailureFacts(status="cancelled" if cancelled else "failed",
            effect_outcome="not_started", handler_executed=False,
            metadata={"reported_error_code": cause_code, "input_probe_error_type": type(error).__name__}))


def _input_pending_deferred_result(call: ToolCall) -> ToolResult:
    return ToolResult.failed(
        call,
        "TURN_INPUT_PENDING: 新输入已到达；本调用未启动。请先结合新输入判断是否仍需该调用，勿原样盲目重试。",
        error_code="TURN_INPUT_PENDING",
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(
            status="failed",
            effect_outcome="not_started",
            handler_executed=False,
            metadata={"reported_error_code": "TURN_INPUT_PENDING", "retryable": True},
        ),
    )


def _compact_deferred_result(call: ToolCall) -> ToolResult:
    return ToolResult.failed(
        call,
        "CONTEXT_COMPACT_DEFERRED: 当前上下文需要先 compact/resume；本次工具调用未执行，恢复后从同一目标继续。",
        error_code="CONTEXT_COMPACT_DEFERRED",
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(
            status="failed",
            effect_outcome="not_started",
            handler_executed=False,
            metadata={"reported_error_code": "CONTEXT_COMPACT_DEFERRED", "retryable": True},
        ),
    )


def _record_remaining_content_calls_as_deferred(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
    *,
    start_idx: int,
) -> None:
    deferred = max(0, len(calls) - start_idx + 1)
    _record_unstarted_calls(
        request,
        calls,
        start_idx=start_idx,
        result_factory=_compact_deferred_result,
        phase="deferred",
        status="延后",
    )
    if deferred:
        request.params.tool_context.append(
            "[tool-system]\n"
            f"本轮剩余 {deferred} 个工具已登记为 CONTEXT_COMPACT_DEFERRED；"
            "compact/resume 后系统会按这些结构化记录继续，不需要凭记忆重造调用。"
        )


def _record_runtime_transition_deferred_calls(
    request: ToolRoundExecutionRequest,
    calls: list[ToolCall],
    *,
    start_idx: int,
    unknown_input: bool = False,
) -> None:
    _record_unstarted_calls(
        request,
        calls,
        start_idx=start_idx,
        result_factory=partial(_runtime_transition_deferred_result, unknown_input=unknown_input),
        phase="deferred",
        status="等待上下文刷新",
    )


def _runtime_transition_deferred_result(call: ToolCall, *, unknown_input: bool = False) -> ToolResult:
    return ToolResult.failed(
        call,
        "前一项输入申请结果未知，本项未执行。请先核对原操作，不要重复申请。" if unknown_input else
        "RUNTIME_TRANSITION_DEFERRED: 前一调用改变了耐久运行上下文；本调用未执行，必须从新快照重新发起。",
        error_code="RUNTIME_TRANSITION_DEFERRED",
        failure_stage="runtime_gate",
        facts=ToolFailureFacts(
            status="failed",
            effect_outcome="not_started",
            handler_executed=False,
            metadata={"reported_error_code": "RUNTIME_TRANSITION_DEFERRED", "retryable": True},
        ),
    )


# LLM: 只读取任务属性中被请求的批大小字段，转换合同由 segment_planning 统一维护。
# 函数用途: 读取任务对某一批上限的覆盖值，无有效覆盖时让装配点继续读取配置。
def _task_attribute_int(request: ToolRoundExecutionRequest, key: str) -> int | None:
    attrs = getattr(request.params, "task_attributes", None)
    if not isinstance(attrs, dict) or key not in attrs:
        return None
    return parse_optional_batch_limit(attrs.get(key))


def _append_deferred_tool_call_notice(
    request: ToolRoundExecutionRequest,
    *,
    handled_count: int,
    reason: str,
) -> None:
    total = len(request.calls)
    if handled_count >= total:
        return
    deferred_count = total - handled_count
    request.params.tool_context.append(
        "[tool-system]\n"
        f"本轮模型请求了 {total} 个工具调用；由于{reason or '运行时边界要求分轮处理'}，"
        f"只处理到前 {handled_count} 个，剩余 {deferred_count} 个没有执行。\n"
        "这些工具已有结构化的未执行回执；回执只用于审计和恢复，不代表工具已经执行。\n"
        "下一轮请继续处理未完成的读取、写入或检查；不要把未执行的工具调用当作已经完成。"
    )


def _round_context_over_compact_budget(
    request: ToolRoundExecutionRequest, before_context_count: int
) -> bool:
    if _conversation_owns_compaction(request.params):
        return False
    if not str(request.current_prompt or ""):
        return False
    if not _persistent_compact_enabled(request.agent, request.params):
        return False
    policy = runtime_compact_policy(
        request.agent,
        save=True,
        context_scope=str(getattr(request.params, "context_scope", "default") or "default"),
    )
    threshold = int(policy.trigger_tokens or 0)
    if threshold <= 0:
        return False
    tool_context = list(getattr(request.params, "tool_context", []) or [])
    new_context = tool_context[before_context_count:]
    prompt_tokens = estimate_tokens(request.current_prompt) + estimate_tokens(new_context)
    return prompt_tokens >= threshold


# LLM: Structured transcript authority, not the presentation scope string, selects the one
# durable Compact owner for both foreground and delegated agent threads.
# 函数用途: 判断工具轮是否应把持久压缩交给 ConversationStore，避免重复归档续跑。
def _conversation_owns_compaction(params: ToolLoopExecuteParams) -> bool:
    return conversation_transcript_is_authoritative(
        getattr(params, "task_attributes", None)
    )


def _persistent_compact_enabled(agent: object, params: object) -> bool:
    save = getattr(params, "save", None)
    if save is not None:
        return bool(save)
    return bool(getattr(getattr(agent, "config", None), "auto_save_memory", True))


# LLM: Typed sink methods are the primary progress protocol; plain callable text
# callbacks are legacy fallback only. Display failures must never fail tool execution.
# 函数用途: 将一次工具阶段发送给结构化 TUI/子代理事件接收器，旧文本 callback 仅作兼容。
# LLM: started来自原工具准入边界；先提交同次已验response再发布工具状态，取消/延后不确认候选，联测nonstream与来源。
# 函数用途: 在原工具进度出口顺序显示模型说明和工具状态，不改变工具执行与计数。
def _emit_tool_progress(event: ToolProgressEvent) -> None:
    if event.phase == "started":

        visible_response.commit_visible_response(event.request.params, event.request.response, boundary="tools")
    on_chunk = getattr(event.request.params, "effective_on_chunk", None)
    tool_name = getattr(event.call, "tool_name", None) or getattr(event.call, "name", None) or "unknown"
    detail = _payload_progress_detail(event.call)
    elapsed = ""
    if event.started_at is not None:
        elapsed = f" {max(0.0, time.monotonic() - event.started_at):.2f}s"
    suffix = f": {detail}" if detail else ""
    legacy_text = (
        f"\n[工具] round={event.request.tool_rounds} "
        f"#{event.idx} {tool_name} {event.status}{elapsed}{suffix}\n"
    )
    progress_writer = getattr(on_chunk, "write_progress", None)
    if callable(progress_writer):
        try:
            progress_writer(_structured_tool_progress(event, tool_name, detail), legacy_text)
        except Exception:
            return
        return
    if not callable(on_chunk):
        return
    try:
        on_chunk(legacy_text)
    except Exception:
        return


# LLM: A successful tool may explicitly return a canonical task-progress
# snapshot either directly or under task_progress_seed; no prose is parsed.
# 函数用途: 从 task_progress 或 create_subagents 的结构化输出提取清单，供 TUI 固定 Todo 区展示。
def _task_progress_items_from_output(output: object) -> list[dict[str, object]] | None:
    text = str(output or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    return _task_progress_items_from_mapping(payload) if is_mapping(payload) else None


# LLM: Handler envelopes survive output externalization, so this scalar/list
# parser is the canonical way to recover an explicit Todo snapshot from them.
# 函数用途: 从工具结果对象或 task_progress_seed 中提取有界 Todo 项。
def _task_progress_items_from_mapping(
    payload: Mapping[str, object],
) -> list[dict[str, object]] | None:
    projection = _task_progress_projection_from_mapping(payload)
    items = projection.get("items") if projection is not None else None
    if not isinstance(items, list):
        return None
    clean: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        clean.append(
            {
                "id": str(item.get("id") or ""),
                "title": str(item.get("title") or item.get("summary") or ""),
                "status": str(item.get("status") or "pending"),
            }
        )
    return clean if clean else None


# LLM: A task_progress handler envelope and a create_subagents seed use two
# named containers but the same bounded display contract. The explicit current
# projection wins over full model-visible ledger items; prose is never parsed.
# 函数用途: 从工具结果中找到当前回合的 Todo 展示快照。
def _task_progress_projection_from_mapping(
    payload: Mapping[str, object],
) -> Mapping[str, object] | None:
    projection = payload.get("task_progress_projection")
    if is_mapping(projection):
        return projection
    seed = payload.get("task_progress_seed")
    if is_mapping(seed):
        return seed
    return payload if isinstance(payload.get("items"), list) else None


# LLM: 事件仅含公开预览/ref和typed事实；归档先于事件裁剪，缺失只认handler字段，不能改变工具或Todo终态。
# 函数用途: 把工具进度整理成有界显示，完成时保存原文并如实说明采集不完整。
def _structured_tool_progress(
    event: ToolProgressEvent,
    tool_name: str,
    detail: str,
    *,
    max_input_chars: int = 16384,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "round": event.request.tool_rounds,
        "call_index": event.idx,
        "tool": tool_name,
        "phase": event.phase,
        "status": event.status,
    }
    # 展示兼容仅有旧 id 或省略身份的事件；没有 ID 时仍由下游按原回合坐标投影。
    call_id = str(getattr(event.call, "call_id", None) or getattr(event.call, "id", None) or "").strip()
    if call_id:
        payload["call_id"] = call_id
    if detail:
        payload["detail"] = short_tool_invocation(_public_progress_text(event, detail, max_chars=None), limit=100)
    inputs, truncated = _tool_progress_input(event, max_input_chars=max_input_chars)
    if inputs:
        payload["input"] = inputs
    if truncated:
        payload["input_truncated"] = True
    if event.result is not None:
        payload["ok"] = bool(event.result.ok)
        payload["handler_executed"] = bool(event.result.handler_executed)
        payload["duration_ms"] = max(0, int(event.result.duration_ms or 0))
        if event.result.failure_stage:
            payload["failure_stage"] = event.result.failure_stage
        if event.result.error_code:
            payload["error_code"] = event.result.error_code
        handler_details = event.result.metadata.get("handler_details")
        raw_display = (
            handler_details.get("display")
            if isinstance(handler_details, dict)
            else None
        )
        if event.phase == "finished":
            output, display, prepared_rows = _finished_tool_progress_projection(
                event, raw_display
            )
        else:
            output = _tool_progress_output(event)
            display = _public_progress_display(event, raw_display)
            prepared_rows = None
        if output:
            payload["output"] = output
        if display:
            payload["display"] = display
        if event.phase == "finished":
            reference = archive_tool_display(
                event, raw_display, prepared_rows=prepared_rows
            )
            if reference:
                payload["display_archive_ref"] = reference
            if command_display_incomplete(raw_display):
                payload["history_incomplete"] = True
        if bool(event.result.ok):
            items = _task_progress_items_from_result(event.result)
            if items is not None:
                payload["task_progress_items"] = items
            generation_id, plan_revision = _task_progress_identity_from_result(
                event.result
            )
            if generation_id:
                payload["task_progress_generation_id"] = generation_id
                payload["task_progress_plan_revision"] = plan_revision
    if event.started_at is not None:
        payload["elapsed_seconds"] = round(
            max(0.0, time.monotonic() - event.started_at),
            3,
        )
    return payload


# LLM: 只投影 detail 使用的参数键；脱敏先于单字段截断，writer 再按本轮 full 档位决定是否公开。
# 函数用途: 保存完整安全执行输入，不把其它参数或完整输出塞进进度。
def _tool_progress_input(event: ToolProgressEvent, *, max_input_chars: int = 16384) -> tuple[dict[str, str], bool]:

    arguments = getattr(event.call, "arguments", None)
    if not is_mapping(arguments):
        return {}, False
    inputs, truncated = {}, False
    for key in ("path", "url", "query", "artifact_ref", "root_id", "run_id", "status", "scope", "command"):
        value = arguments.get(key)
        if value is None or value == "":
            continue
        # 输入必须保留命令结构和空白；面向回复正文的净化器会连参数名也删掉，不能用于完整输入合同。
        clean = redact_sensitive_value(str(value))
        owner_home = str(getattr(getattr(event.request.agent, "home_paths", None), "owner_home_dir", "") or "")
        if owner_home:
            clean = clean.replace(owner_home, "~/.my-agent/owner")
        limit = max(1, int(max_input_chars))
        if len(clean) > limit:
            clean, truncated = clean[:limit], True
        inputs[key] = clean
    return inputs, truncated


# LLM: 外置输出展示既有安全 preview 或 typed inline text，不读取 blob、不展开 refs；正文仍经统一公开脱敏和大小预算。
# 函数用途: 为主/子工具卡保留真实结果预览，避免 Read/计划等一归档就只剩操作号；归档身份和完整结果不改写。
def _tool_progress_output(event: ToolProgressEvent) -> str:
    result = event.result
    if result is None:
        return ""
    archive = result.metadata.get("archive_output_record")
    if is_mapping(archive) and archive.get("output_externalized") is True:
        preview = archive.get("output_preview")
        if not isinstance(preview, str) or not preview.strip():
            # ToolResult.output 会把 ref 物理路径也拼入正文；这里只取已经投影好的文字块。
            preview = "\n".join(block.text for block in result.content_blocks if block.type == "text")
        return _public_progress_text(event, preview, max_chars=1600) or "完整输出已归档（暂无文字预览）"
    return _public_progress_text(event, result.output, max_chars=1600)


# LLM: Result envelopes are the durable source for Todo snapshots after large
# output externalization; body parsing exists only for small legacy results.
# 函数用途: 从成功工具结果中读取实时 Todo 快照。
def _task_progress_items_from_result(
    result: ToolResult,
) -> list[dict[str, object]] | None:
    handler_details = result.metadata.get("handler_details")
    items = (
        _task_progress_items_from_mapping(handler_details)
        if is_mapping(handler_details)
        else None
    )
    return items if items is not None else _task_progress_items_from_output(result.output)


# LLM: Generation identity comes only from the handler's structured envelope;
# legacy textual output may still provide rows but cannot claim stale-plan fencing.
# 函数用途: 读取工具结果中的 Todo 回合标识与修订号。
def _task_progress_identity_from_result(result: ToolResult) -> tuple[str, int]:
    handler_details = result.metadata.get("handler_details")
    if not is_mapping(handler_details):
        return "", 0
    projection = _task_progress_projection_from_mapping(handler_details)
    if projection is None:
        return "", 0
    generation_id = str(projection.get("generation_id") or "").strip()
    try:
        revision = max(0, int(projection.get("plan_revision") or 0))
    except (TypeError, ValueError):
        revision = 0
    return generation_id, revision


# LLM: 所有工具公开文本共享凭据/内部协议净化；None只取消显示字数限制，不取消净化。
# 函数用途: 单次完成凭据遮蔽与内部协议剥离，同时产出保留原缩进的原文与去首尾空白的预览基文本。
def _project_progress_pair(
    event: ToolProgressEvent,
    value: object,
) -> tuple[str, str]:
    text = mcp_client.sanitize_credentials(str(value or ""))
    if any(marker in text for marker in INTERNAL_SIGNAL_PREFIXES):
        return "（内部运行状态已省略）", "（内部运行状态已省略）"
    owner_home = str(
        getattr(getattr(event.request.agent, "home_paths", None), "owner_home_dir", "") or ""
    )
    if owner_home:
        text = text.replace(owner_home, "~/.my-agent/owner")
    projected = sanitize_user_visible_text(text).content
    unbounded = text if projected == text.strip() else projected
    return unbounded, projected


def _clip_progress_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    keep_head = max_chars * 2 // 3
    keep_tail = max_chars - keep_head
    return f"{text[:keep_head]}\n…（内容过长，已省略）…\n{text[-keep_tail:]}"


# 函数用途: 生成安全展示文本，完整归档保留未被净化改动的原始缩进和空白。
def _public_progress_text(
    event: ToolProgressEvent,
    value: object,
    *,
    max_chars: int | None,
) -> str:
    unbounded, projected = _project_progress_pair(event, value)
    if max_chars is None:
        return unbounded
    return _clip_progress_text(projected, max_chars)


def _can_prefix_projected_line(raw_line: object, unbounded: str, projected: str) -> bool:
    if raw_line is not None and not isinstance(raw_line, str):
        return False
    body = raw_line or ""
    return (
        unbounded != "（内部运行状态已省略）"
        and not body.lstrip().startswith(("{", "["))
        and projected == unbounded.strip()
    )


def _hidden_archive_notices(raw_display: Mapping[str, object]) -> tuple[str, ...]:
    notices: list[str] = []
    for field in ("hidden_lines", "hidden_files"):
        count = raw_display.get(field)
        if count:
            notices.append(f"执行工具已省略 {count} 项，归档不能恢复未提供的原文。")
    return tuple(notices)


def _project_write_display_and_rows(
    event: ToolProgressEvent,
    value: dict[str, object],
) -> tuple[dict[str, object], Iterable[dict[str, str]]]:
    raw_path = value.get("path")
    if raw_path:
        path_unbounded, path_projected = _project_progress_pair(event, str(raw_path))
        display_path = _clip_progress_text(path_projected, 240)
    else:
        path_unbounded = None
        display_path = _public_progress_text(event, raw_path, max_chars=240)
    raw_lines = value.get("lines")
    source_lines = raw_lines if isinstance(raw_lines, list) else []
    preview_lines: list[str] = []
    head_archive_lines: list[str] = []
    for number, raw_line in enumerate(source_lines[:180], 1):
        line_unbounded, line_projected = _project_progress_pair(event, raw_line)
        preview_lines.append(_clip_progress_text(line_projected, 360))
        if isinstance(raw_line, str) and _can_prefix_projected_line(
            raw_line, line_unbounded, line_projected
        ):
            head_archive_lines.append(f"{number} {line_unbounded}")
        else:
            head_archive_lines.append(
                _public_progress_text(event, f"{number} {raw_line}", max_chars=None)
            )
    tail_lines = tuple(source_lines[180:])
    binary = value.get("binary") is True
    raw_bytes = value.get("bytes", 0)
    notices = _hidden_archive_notices(value)
    display: dict[str, object] = {
        "kind": "write",
        "path": display_path,
        "mode": str(value.get("mode") or "overwrite")[:16],
        "bytes": _nonnegative_progress_int(value.get("bytes")),
        "binary": binary,
        "total_lines": _nonnegative_progress_int(value.get("total_lines")),
        "lines": preview_lines,
        "hidden_lines": _nonnegative_progress_int(value.get("hidden_lines"))
        + max(0, len(raw_lines) - 180 if isinstance(raw_lines, list) else 0),
    }

    def _rows() -> Iterator[dict[str, str]]:
        if path_unbounded is not None:
            yield {"kind": "header", "text": path_unbounded}
        for line_text in head_archive_lines:
            yield {"kind": "text", "text": line_text}
        for number, raw_line in enumerate(tail_lines, 181):
            yield {
                "kind": "text",
                "text": _public_progress_text(
                    event, f"{number} {raw_line}", max_chars=None
                ),
            }
        if binary:
            yield {
                "kind": "text",
                "text": _public_progress_text(
                    event, f"二进制内容：{raw_bytes} 字节", max_chars=None
                ),
            }
        for notice in notices:
            yield {
                "kind": "notice",
                "text": _public_progress_text(event, notice, max_chars=None),
            }

    return display, _rows()


def _project_diff_display_and_rows(
    event: ToolProgressEvent,
    value: dict[str, object],
) -> tuple[dict[str, object], Iterable[dict[str, str]]]:
    raw_path = value.get("path")
    if raw_path:
        path_unbounded, path_projected = _project_progress_pair(event, str(raw_path))
        display_path = _clip_progress_text(path_projected, 240)
    else:
        path_unbounded = None
        display_path = _public_progress_text(event, raw_path, max_chars=240)
    raw_rows = value.get("lines")
    source_rows = raw_rows if isinstance(raw_rows, list) else []
    preview_rows: list[dict[str, object]] = []
    head_archive_rows: list[dict[str, str]] = []
    for raw in source_rows[:180]:
        if not isinstance(raw, dict):
            continue
        archive_kind = str(raw.get("kind") or "context")
        preview_kind = archive_kind.strip().lower()
        if preview_kind not in {"header", "context", "add", "remove"}:
            preview_kind = "context"
        raw_text = raw.get("text")
        text_unbounded, text_projected = _project_progress_pair(event, raw_text)
        preview_rows.append(
            {
                "kind": preview_kind,
                "old_line": _optional_progress_int(raw.get("old_line")),
                "new_line": _optional_progress_int(raw.get("new_line")),
                "text": _clip_progress_text(text_projected, 360),
            }
        )
        mark = "+" if archive_kind == "add" else "-" if archive_kind == "remove" else " "
        number = raw.get("new_line") if mark == "+" else raw.get("old_line")
        prefix = f"{number or ''} {mark} "
        if _can_prefix_projected_line(raw_text, text_unbounded, text_projected):
            row_text = f"{prefix}{text_unbounded}"
        else:
            row_text = _public_progress_text(
                event, f"{prefix}{raw_text or ''}", max_chars=None
            )
        head_archive_rows.append({"kind": archive_kind, "text": row_text})
    tail_items = tuple(
        (
            str(raw.get("kind") or "context"),
            raw.get("old_line"),
            raw.get("new_line"),
            raw.get("text"),
        )
        for raw in source_rows[180:]
        if isinstance(raw, dict)
    )
    notices = _hidden_archive_notices(value)
    display: dict[str, object] = {
        "kind": "diff",
        "path": display_path,
        "lines_added": _nonnegative_progress_int(value.get("lines_added")),
        "lines_removed": _nonnegative_progress_int(value.get("lines_removed")),
        "lines": preview_rows,
        "hidden_lines": _nonnegative_progress_int(value.get("hidden_lines"))
        + max(0, len(raw_rows) - 180 if isinstance(raw_rows, list) else 0),
    }

    def _rows() -> Iterator[dict[str, str]]:
        if path_unbounded is not None:
            yield {"kind": "header", "text": path_unbounded}
        yield from head_archive_rows
        for archive_kind, old_line, new_line, raw_text in tail_items:
            mark = "+" if archive_kind == "add" else "-" if archive_kind == "remove" else " "
            number = new_line if mark == "+" else old_line
            formatted = f"{number or ''} {mark} {raw_text or ''}"
            yield {
                "kind": archive_kind,
                "text": _public_progress_text(event, formatted, max_chars=None),
            }
        for notice in notices:
            yield {
                "kind": "notice",
                "text": _public_progress_text(event, notice, max_chars=None),
            }

    return display, _rows()


def _project_patch_display_and_rows(
    event: ToolProgressEvent,
    value: dict[str, object],
) -> tuple[dict[str, object], Iterable[dict[str, str]]]:
    raw_path = value.get("path")
    header_text = (
        _public_progress_text(event, str(raw_path), max_chars=None) if raw_path else None
    )
    raw_files = value.get("files")
    source_files = raw_files if isinstance(raw_files, list) else []
    preview_files: list[dict[str, object]] = []
    head_row_streams: list[Iterable[dict[str, str]]] = []
    for raw_file in source_files[:20]:
        if isinstance(raw_file, dict) and raw_file.get("kind") == "diff":
            projected, file_rows = _project_diff_display_and_rows(event, raw_file)
            preview_files.append(projected)
            head_row_streams.append(file_rows)
        else:
            projected = _public_progress_display(event, raw_file)
            if projected.get("kind") == "diff":
                preview_files.append(projected)
            if isinstance(raw_file, dict):
                raw_items = tuple(_display_rows(raw_file))
                head_row_streams.append(
                    {
                        "kind": item["kind"],
                        "text": _public_progress_text(
                            event, item["text"], max_chars=None
                        ),
                    }
                    for item in raw_items
                )
    tail_raw_items = tuple(
        item
        for raw_file in source_files[20:]
        if isinstance(raw_file, dict)
        for item in _display_rows(raw_file)
    )
    notices = _hidden_archive_notices(value)
    display: dict[str, object] = {
        "kind": "patch",
        "files": preview_files,
        "hidden_files": _nonnegative_progress_int(value.get("hidden_files"))
        + max(0, len(source_files) - 20),
    }

    def _rows() -> Iterator[dict[str, str]]:
        if header_text is not None:
            yield {"kind": "header", "text": header_text}
        for stream in head_row_streams:
            yield from stream
        for item in tail_raw_items:
            yield {
                "kind": item["kind"],
                "text": _public_progress_text(event, item["text"], max_chars=None),
            }
        for notice in notices:
            yield {
                "kind": "notice",
                "text": _public_progress_text(event, notice, max_chars=None),
            }

    return display, _rows()


def _project_command_display_and_rows(
    event: ToolProgressEvent,
    value: dict[str, object],
) -> tuple[dict[str, object], Iterable[dict[str, str]]]:
    raw_path = value.get("path")
    header_path = (
        _public_progress_text(event, str(raw_path), max_chars=None) if raw_path else None
    )
    incomplete = command_display_incomplete(value)
    raw_code = value.get("return_code")
    raw_stdout = str(value.get("stdout") or "")
    raw_stderr = str(value.get("stderr") or "")
    preview_streams: dict[str, str] = {}
    single_line_archive: dict[str, str] = {}
    for name, raw_stream in (("stdout", raw_stdout), ("stderr", raw_stderr)):
        if "\n" not in raw_stream:
            unbounded, projected = _project_progress_pair(event, raw_stream)
            preview_streams[name] = _clip_progress_text(projected, 8_000)
            single_line_archive[name] = unbounded
        else:
            preview_streams[name] = _public_progress_text(
                event, raw_stream, max_chars=8_000
            )
    notices = _hidden_archive_notices(value)
    display: dict[str, object] = {
        "kind": "command",
        "return_code": _optional_progress_int(raw_code),
        "stdout": preview_streams["stdout"],
        "stderr": preview_streams["stderr"],
        "stdout_lines": _nonnegative_progress_int(value.get("stdout_lines")),
        "stderr_lines": _nonnegative_progress_int(value.get("stderr_lines")),
        "stdout_truncated": value.get("stdout_truncated") is True or len(raw_stdout) > 8_000,
        "stderr_truncated": value.get("stderr_truncated") is True or len(raw_stderr) > 8_000,
        "capture_complete": value.get("capture_complete") is not False,
    }

    def _rows() -> Iterator[dict[str, str]]:
        if header_path is not None:
            yield {"kind": "header", "text": header_path}
        if incomplete:
            yield {
                "kind": "notice",
                "text": "命令输出采集不完整：以下仅为已保存内容；未保留部分无法恢复。",
            }
        code_label = f"退出码：{raw_code if raw_code is not None else '未知'}"
        yield {
            "kind": "header",
            "text": _public_progress_text(event, code_label, max_chars=None),
        }
        for name, raw_stream in (("stdout", raw_stdout), ("stderr", raw_stderr)):
            if name in single_line_archive:
                yield {"kind": name, "text": single_line_archive[name]}
            else:
                for line in raw_stream.split("\n"):
                    yield {
                        "kind": name,
                        "text": _public_progress_text(event, line, max_chars=None),
                    }
        for notice in notices:
            yield {
                "kind": "notice",
                "text": _public_progress_text(event, notice, max_chars=None),
            }

    return display, _rows()


def _finished_tool_progress_projection(
    event: ToolProgressEvent,
    raw_display: object,
) -> tuple[str, dict[str, object], Iterable[dict[str, str]] | None]:
    if isinstance(raw_display, dict):
        exact_kind = raw_display.get("kind")
        if exact_kind == "write":
            output = _tool_progress_output(event)
            display, rows = _project_write_display_and_rows(event, raw_display)
            return output, display, rows
        if exact_kind == "diff":
            output = _tool_progress_output(event)
            display, rows = _project_diff_display_and_rows(event, raw_display)
            return output, display, rows
        if exact_kind == "patch":
            output = _tool_progress_output(event)
            display, rows = _project_patch_display_and_rows(event, raw_display)
            return output, display, rows
        if exact_kind == "command":
            output = _tool_progress_output(event)
            display, rows = _project_command_display_and_rows(event, raw_display)
            return output, display, rows
    display = _public_progress_display(event, raw_display)
    result = event.result
    if result is None:
        return "", display, None
    archive = result.metadata.get("archive_output_record")
    if is_mapping(archive) and archive.get("output_externalized") is True:
        return _tool_progress_output(event), display, None
    raw_output = str(result.output or "")
    if "\n" not in raw_output:
        unbounded, projected = _project_progress_pair(event, raw_output)
        return (
            _clip_progress_text(projected, 1600),
            display,
            ({"kind": "text", "text": unbounded},),
        )
    output = _public_progress_text(event, raw_output, max_chars=1600)
    rows = (
        {"kind": "text", "text": _public_progress_text(event, line, max_chars=None)}
        for line in raw_output.split("\n")
    )
    return output, display, rows


# LLM: 富展示只白名单投影公开预览；捕获原文归archive，command的预览截断与采集完整性不得混为一谈。
# 函数用途: 对diff、patch、write、command安全限长；未知handler字段不穿透Gateway/TUI。
def _public_progress_display(
    event: ToolProgressEvent,
    value: object,
) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    kind = str(value.get("kind") or "").strip().lower()
    if kind == "diff":
        rows: list[dict[str, object]] = []
        raw_rows = value.get("lines")
        if isinstance(raw_rows, list):
            for raw in raw_rows[:180]:
                if not isinstance(raw, dict):
                    continue
                row_kind = str(raw.get("kind") or "context").strip().lower()
                if row_kind not in {"header", "context", "add", "remove"}:
                    row_kind = "context"
                rows.append(
                    {
                        "kind": row_kind,
                        "old_line": _optional_progress_int(raw.get("old_line")),
                        "new_line": _optional_progress_int(raw.get("new_line")),
                        "text": _public_progress_text(event, raw.get("text"), max_chars=360),
                    }
                )
        return {
            "kind": "diff",
            "path": _public_progress_text(event, value.get("path"), max_chars=240),
            "lines_added": _nonnegative_progress_int(value.get("lines_added")),
            "lines_removed": _nonnegative_progress_int(value.get("lines_removed")),
            "lines": rows,
            "hidden_lines": _nonnegative_progress_int(value.get("hidden_lines")) + max(0, len(raw_rows) - 180 if isinstance(raw_rows, list) else 0),
        }
    if kind == "write":
        raw_lines = value.get("lines")
        lines = [
            _public_progress_text(event, line, max_chars=360)
            for line in (raw_lines[:180] if isinstance(raw_lines, list) else [])
        ]
        return {
            "kind": "write",
            "path": _public_progress_text(event, value.get("path"), max_chars=240),
            "mode": str(value.get("mode") or "overwrite")[:16],
            "bytes": _nonnegative_progress_int(value.get("bytes")),
            "binary": value.get("binary") is True,
            "total_lines": _nonnegative_progress_int(value.get("total_lines")),
            "lines": lines,
            "hidden_lines": _nonnegative_progress_int(value.get("hidden_lines")) + max(0, len(raw_lines) - 180 if isinstance(raw_lines, list) else 0),
        }
    if kind == "patch":
        raw_files = value.get("files")
        source_files = raw_files if isinstance(raw_files, list) else []
        files: list[dict[str, object]] = []
        for raw_file in source_files[:20]:
            projected = _public_progress_display(event, raw_file)
            if projected.get("kind") == "diff":
                files.append(projected)
        return {
            "kind": "patch",
            "files": files,
            "hidden_files": (
                _nonnegative_progress_int(value.get("hidden_files"))
                + max(0, len(source_files) - 20)
            ),
        }
    if kind == "command":
        return {
            "kind": "command",
            "return_code": _optional_progress_int(value.get("return_code")),
            "stdout": _public_progress_text(event, value.get("stdout"), max_chars=8_000),
            "stderr": _public_progress_text(event, value.get("stderr"), max_chars=8_000),
            "stdout_lines": _nonnegative_progress_int(value.get("stdout_lines")),
            "stderr_lines": _nonnegative_progress_int(value.get("stderr_lines")),
            "stdout_truncated": value.get("stdout_truncated") is True or len(str(value.get("stdout") or "")) > 8_000,
            "stderr_truncated": value.get("stderr_truncated") is True or len(str(value.get("stderr") or "")) > 8_000,
            "capture_complete": value.get("capture_complete") is not False,
        }
    summary = _public_progress_text(event, value.get("summary"), max_chars=800)
    return {"kind": kind[:40] or "generic", "summary": summary} if summary else {}


# LLM: display 计数只能由结构化数值进入，畸形值归零且不能通过异常打断真实工具执行。
# 函数用途: 将展示计数规范为非负整数。
def _nonnegative_progress_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: diff 的空侧行号必须保持 None，不能用 0 冒充真实文件行；其它合法数值规范为非负整数。
# 函数用途: 安全读取可选的旧/新文件行号或命令退出码。
def _optional_progress_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _finished_status(result: ToolResult) -> str:
    return "完成" if result.ok else f"失败({result.error_code or 'ERROR'})"


# LLM: 工具卡首选模型原始公共参数做摘要，不能从输出正文或宿主补全字段反推；新增工具只加无敏感值的显式参数。
# 函数用途: 从常见工具参数中挑一个短描述，让执行中和完成后的卡片都说明正在操作什么。
def _payload_progress_detail(call: ToolCall) -> str:

    return tool_invocation_summary(getattr(call, "tool_name", None) or getattr(call, "name", None),
                                   getattr(call, "arguments", None))


def _tool_call_payload(call: ToolCall) -> dict[str, object]:
    return {
        "tool": call.tool_name,
        "call_id": call.call_id,
        **call.arguments,
    }


def _deferred_orchestration_result(call: ToolCall) -> ToolResult:
    return ToolResult.failed(
        call,
        "同一轮已经执行过会创建或改变子代理树的工具调用，"
        "后续编排工具已延后。请先读取上一条工具的真实输出，"
        "下一轮先读取上一条创建回执；已创建的下级会自动运行，不要重复创建或催跑。",
        error_code="ORCHESTRATION_CALL_DEFERRED",
        failure_stage="runtime_gate",
    )


def _synthetic_execution(
    call: ToolCall,
    result: ToolResult,
    reason_code: str,
) -> ToolExecution:
    return ToolExecution(
        call=call,
        decision=ActionDecision("deny", (reason_code,), {"failure_stage": "runtime_gate"}),
        result=result,
        states=("received", "normalized", "failed", "persisted", "projected"),
    )


def _should_defer_orchestration(stateful_orchestration_seen: bool, tool_name: str) -> bool:
    return (
        stateful_orchestration_seen
        and tool_name in _DEPENDENT_ORCHESTRATION_TOOLS
        and tool_name != "create_subagents"
    )
