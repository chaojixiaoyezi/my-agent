# LLM: 后台片如有原宿主观察，只追加同一wall-worker出生前退出观察；默认启动/超时/模型请求保持原样。
# LLM: 模型生成拥有传输守卫和每次调用的唯一原 turn_id；真实估算前捕获遥测CAS版本，保持冻结身份、中断、排队及原 IR 提交时机；瞬断重试共用原输入投递判据。
# 模块用途: 统一模型调用与流输出；临时降级仅在出站副本应用，真实IR和停止沿原线程与持久化边界。
from __future__ import annotations

import hashlib
import os
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from functools import partial
from queue import Empty, Queue
from threading import Event, Lock, local

from ..backends import ModelResponse, ProviderRequestOptions, tool_ir
from ..backends.errors import (
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUsageLimitError,
    model_call_not_sent,
    provider_error_http_status,
)
from ..backends.gateway_helpers import provider_attempt_observer
from ..backends.provider_backoff import provider_logical_call_id, register_provider_logical_success
from ..backends.reply_diagnostics import remember_model_call
from ..backends.request_budget import RequestBudgetExceeded, RequestTokenBudget
from ..backends.tool_ir import AssistantTurn, ToolResult
from ..capability import runtime_config_reload
from ..capability.config import CapabilityConfig
from ..common import hot_json
from ..common.cancellation import ToolCancelled, raise_if_cancelled
from ..common.fast_dataclass import fast_frozen, fast_replace
from ..common.mapping_types import is_mapping
from ..concurrency.interrupt import (
    continuation_interrupt_scope,
    is_interrupted,
    register_interrupt_callback,
    register_interrupt_wakeup,
)
from ..concurrency.work_item_pool import MODEL_CALL_POOL, WorkItemHandle, register_item_local_reset
from ..contracts.model_call_ledger import (
    MODEL_CALL_NOT_SENT_EVENT,
    MODEL_CALL_SUBMISSION_SKIPPED_EVENT,
)
from ..conversation import background_shutdown, input_media
from ..conversation.context_usage import capture_context_usage_binding
from ..conversation.model_metrics import publish_model_metrics
from ..conversation.tool_discovery import (
    CommittedCompactProof,
    committed_compact_proof,
    finish_compact_response,
    retire_compact_retry,
)
from ..io.sqlite_scope import release_idle_scope_connections, sqlite_connection_scope
from ..llm_scale import hot_path
from ..model_guidance import provider_system_instruction
from ..model_request_selection import _HOST as _MODEL_REQUEST_SELECTION_HOST
from ..model_request_selection import before_model_request_send, first_model_checkpoint
from ..observability.concurrency_metrics import llm_inflight, owner_model_activity_scope
from ..prompting_parts.cache_layout import prompt_cache_layout
from ..runtime_context import (
    ThreadLocalAgentAttribute,
    current_subagent_attempt_id,
    current_subagent_run_id,
)
from ..runtime_db.operations import model_read_deadline, model_transport_scope, verify_model_read
from ..scheduler.effect_scope import SchedulerEffectRejected, scheduler_effect_scope
from ..settings.defaults import config_value_or_default
from ..settings.reasoning_effort import (
    clear_next_call_reasoning_level,
    next_call_override_applies,
    next_call_override_owned,
    request_reasoning_options,
)
from ..subagents import runner_control
from ..tooling.content_transport_policy import MAX_INLINE_WRITE_CONTENT_CHARS
from ..tooling.runtime_contracts import ToolChoice
from ..user_space.managed_owner_generation import require_agent_managed_owner_generation
from . import _finalization_service, tool_ir_history
from ._runtime_params import ToolLoopExecuteParams
from .model import context_pressure, llm_metrics, response_provenance
from .model.call_runtime import (
    ModelCallTimeoutFacts,
    logical_model_call_id,
    max_output_tokens,
    model_call_ledger,
    model_request_token_budget,
    observed_chunk_filter,
    record_model_call_failed,
    record_model_call_finished,
    record_model_call_timeout,
    record_model_provider_attempt,
    start_model_call_record,
    validate_workflow_provider,
    workflow_provider_remaining,
)
from .model.call_runtime import (
    effective_model_request_timeout_seconds as _effective_model_request_timeout_seconds,
)
from .model.context_estimate_cache import estimate_memo_for
from .model.context_pressure import (
    context_pressure_response,
    is_context_window_error,
    model_visible_context_snapshot,
    preflight_context_pressure_response,
    record_provider_context_observation,
    request_budget_failure_response,
)
from .model.im_wait_activity import model_wait_activity
from .native_tool_protocol import (
    model_turn_tool_choice,
    native_schema_request_scope,
    native_tool_use_active,
    remember_native_schema_presentation,
    resolve_native_tool_surface,
    resolve_native_tools,
)
from .runner.stage_trace import (
    RunnerModelStageTraceRequest,
    RunnerModelStreamActivityTraceRequest,
    RunnerProviderRetryTraceRequest,
    trace_runner_model_request_failed,
    trace_runner_model_request_started,
    trace_runner_model_response_received,
    trace_runner_model_stream_active,
    trace_runner_provider_retry_scheduled,
)
from .runtime.guidance import (
    active_turn_input_has_unconfirmed_delivery,
    mark_injected_turn_input_submitted,
    restore_turn_input_after_failed_provider_call,
)
from .subagent import model_selection
from .tool_ir_guidance import unforwarded_runtime_guidance
from .tool_ir_history import (
    ANSWER_BEFORE_INPUT_KEY,
    DELIVERY_SEGMENTS_KEY,
    native_tool_ir_history,
    project_native_provider_messages,
    record_runtime_facts_turn_ir,
)
from .tool_loop.model_turn import (
    ModelTurnRequest,
    _stream_incomplete_retryable,
    provider_result_complete,
)
from .tool_stream import (
    LongToolContentStreamAbort,
    MalformedToolProtocolStreamAbort,
    ToolBoundaryChunkFilter,
    long_write_abort_response,
    long_write_response_abort,
    malformed_tool_protocol_abort_response,
)

# 队列结果与即时取消通知是主路径，2秒轮询仅兜底丢失的通知。
_TOOL_STREAM_POLL_SECONDS = 2.0
_INTERRUPT_WAKE_SENTINEL = object()
# 用户取消只给快清理50ms；超时路径仍保留原1秒排空，慢worker由原后台shutdown登记继续持有。
_MODEL_CANCEL_DRAIN_SECONDS = 0.05
# 模型中断后排空等待的秒数。
_MODEL_INTERRUPT_DRAIN_SECONDS = 1.0
_RUNNER_STREAM_ACTIVITY_STATE_KEY = "_runner_model_stream_activity_projection"
# 门槛5 续跑: 本轮模型调用的结构化失败事实登记在 live_archive_state 上, 只记
# 「哪个 model turn 序号发生过可恢复的供应商超时」; 消费方(response_decision)
# 按序号精确匹配, 不做时间窗/文本推断。这条事实只是续跑的必要条件之一——完整资格
# 还要求本轮确实做过工具工作(见 provider_timeout_resume_eligible)。
_PROVIDER_TIMEOUT_RESUME_STATE_KEY = "_provider_timeout_resume_turns"
# 门槛5 探针(R1 残留边界): 续跑那一枪只回答「还有没有真实工具工作」——它自己的正文是宿主
# 追问出来的, 不代表用户那一轮的终答。放行探针之前, 生成层把「被超时重试救回的那一枪的响应
# 对象」原样寄存在这里(只存对象引用, 不序列化、不复制正文), 并同时记下它**自己的来源轮次**:
#   * 探针零工具调用 = 没有任何工具工作要继续 -> 裁决层做无损交付: 把这一枪与该枪的合法正文
#     按到达顺序合成同一次交付(逐字投影、两段都保留), 交付对象仍取自当前轮;
#   * 探针带工具调用  -> 真实工作继续, 按既有工具轮路径执行, 登记被丢弃(不参与交付投影)。
#   * 本轮裁决只是 continue(截断续跑/协议修复/空正文 nudge 等) -> 登记按来源原样重新挂到当前
#     序号上, 交给下一次真正交付, 绝不能被"本轮还没交付"的中间态吞掉。
# 消费一次即 pop; 序号不紧邻(中间插了别的模型轮)一律 fail-closed 丢弃。
_PROVIDER_TIMEOUT_RESUME_PROBE_STATE_KEY = "_provider_timeout_resume_probe"
# 交付归属: 一次交付可能由多个 model turn 的合法答复段落合成(探针场景)。段落顺序与每段来源
# (turn_id + 序号 + 用量 + 是否被排除)登记在这里, 供审计与验收读取;
# 它不参与任何裁决——交付对象本身只从当前轮派生, prompt/response/usage 因此结构性同一来源。
_ASSISTANT_DELIVERY_STATE_KEY = "_assistant_delivery_segments"
# 仅用于结构化诊断(不参与任何判定): 记下是哪一档超时被重试救回来的。
_RESUMABLE_PROVIDER_FAILURE_TIMEOUT = "provider_timeout_retried"
_MODEL_WORKER_LOCAL = local()


def _reset_model_worker_scope() -> None:
    cleanup = getattr(_MODEL_WORKER_LOCAL, "cleanup", None)
    if cleanup is None:
        return
    del _MODEL_WORKER_LOCAL.cleanup
    descriptor, agent, retention = cleanup
    try:
        if descriptor is not None:
            descriptor.__delete__(agent)
    except AttributeError:
        pass  # 被调用路径也可先结束自己的线程局部绑定。
    finally:
        # 池已清除当前工作项的中断旗，在归还该线程前释放调用保留权。
        retention.release()


register_item_local_reset(_reset_model_worker_scope)


# LLM: 只携同一次请求的单调时钟起点，不以账本可注入时钟计算组装或准备时长。
# 类用途: 固定模型生成输入及纯组装/总准备计时边界。
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ModelGenerateParams:
    agent: object
    params: ToolLoopExecuteParams
    prompt: str
    tool_rounds: int
    context_assembly_started_at: float = 0.0
    request_prepare_started_at: float = 0.0
    pre_call_housekeeping_ms: float | None = None
    supervision_sweep_ms: float | None = None
    assembly_ms: float | None = None
    generate_started_at: float = 0.0
    token_budget: RequestTokenBudget | None = None
    context_snapshot: object | None = field(default=None, repr=False, compare=False)
    budget_input_identity: str = ""
    logical_call_id: str = ""
    _runner_admission: Callable[[], None] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class _BackendGenerateResult:
    response: object | None = None
    exc: BaseException | None = None
    completed_mono: float = field(default_factory=time.monotonic)
    guard_outcome: str = ""


@dataclass(frozen=True)
class _ProviderTimeoutRecord:
    request: ModelGenerateParams
    ledger: object
    call_id: str
    first_token_timeout_seconds: float
    exc: ProviderTimeoutError


# LLM: 只在 worker 线程内抛出并进入无人读取的结果队列；不是 provider 错误，不参与超时重试或模型轮重试判定。
# 类用途: 表示这次物理调用在发出前已被 guard 放弃，工作线程据此不再提交插话也不再发请求。
class ModelCallAbandonedError(RuntimeError):
    error_code = "MODEL_CALL_ABANDONED_BEFORE_SEND"
    effect_outcome = "not_started"


class _ModelCancelledBeforeSend(ToolCancelled):
    error_code = ModelCallAbandonedError.error_code
    effect_outcome = "not_started"


class _ModelStoppedBeforeSend(InterruptedError):
    error_code = ModelCallAbandonedError.error_code
    effect_outcome = "not_started"


# LLM: 每次物理模型调用一份；guard 放弃（墙钟超时、用户停止）时置位，worker 在发出前于同一把锁内复核。
#   只表达当前调用事实，不替代终态或重试；放弃时锁外收回展示观察，不等待尚未返回的模型 worker。
# 类用途: 阻止迟到调用发请求，并在 stop/timeout 时收回该调用的进度心跳。
class _CallLiveness:
    # LLM: 每物理调用独占执行标记与展示引用；不复用上一次调用的 observer，不产生 I/O。
    # 函数用途: 初始化本次调用的发出守卫和可停止进度观察。
    def __init__(self, runner_admission: Callable[[], None] | None = None) -> None:
        self._lock = Lock()
        self._runner_admission = runner_admission
        self._backend_entered = False
        self.not_sent = False
        self.abandoned = False
        self._display_waiter = None
        self._stop_fence = None
        self.fence_output = False

    def set_stop_fence(self, wake: Event, deadline: float | None, *, fence_output: bool) -> None:
        self._stop_fence = (wake, deadline)
        self.fence_output = fence_output

    def accepting(self) -> bool:
        fence = self._stop_fence
        return not self.abandoned and not self.not_sent and (
            fence is None or (not fence[0].is_set() and (fence[1] is None or time.monotonic() < fence[1]))
        )

    # LLM: 标记在原锁内提交，只发无等待 stop；原 guard 随即取消 provider，外层 finally 才有界 close。
    # 函数用途: 立即停止新展示，不用展示回调阻塞底层连接取消。
    def abandon(self) -> None:
        with self._lock:
            self.abandoned = True
            waiter = self._display_waiter
        if waiter is not None:
            waiter.stop()

    # LLM: 只绑定本物理调用的可选展示；守卫已放弃则不启动，不改变已有请求提交或取消语义。
    # 函数用途: 在实际 generate 边界登记并启动同一调用的等待观察。
    def bind_display_waiter(self, waiter: object) -> None:
        with self._lock:
            if self.accepting():
                self._display_waiter = waiter
                waiter.start()

    # LLM: close 可重入；摘引用后锁外有界 join，无法撤销在途外部回调，不宣称阻塞线程已回收。
    # 函数用途: 有界结束展示，供已取消连接的外层守卫和模型返回共用。
    def close_display_waiter(self) -> None:
        with self._lock:
            waiter, self._display_waiter = self._display_waiter, None
        if waiter is not None:
            waiter.close()

    # 复核 runner 持久资格；operation 只能发布内存状态。
    def run_if_current(self, operation, *, deadline=None, on_wait=None) -> bool:
        # 读取原执行轮的持久事实时不占名额或取消锁；成功后才在锁内确认活性。
        if self._runner_admission is not None:
            _check_runner_model_admission(self._runner_admission, deadline=deadline, on_wait=on_wait)
        return self.commit_if_current(operation)

    def mark_backend_entered(self) -> None:
        # 仅由最终 commit_if_current 在原锁内调用；交接后即使没有 HTTP 观察也不能再声称未发送。
        self._backend_entered = True

    def reject_before_send(self, ledger, call_id: str, *, stopped: bool) -> bool:
        # guard 可能先于 worker 结束，甚至 worker 从未启动。赢家只发布内存事实，锁外记指标。
        with self._lock:
            if self._backend_entered or self.not_sent:
                return False
            if ledger is not None:
                event = MODEL_CALL_SUBMISSION_SKIPPED_EVENT if stopped else MODEL_CALL_NOT_SENT_EVENT
                ledger.note_event(call_id, event)
            self.not_sent = True
            return True

    def commit_if_current(self, operation: Callable[[], None]) -> bool:
        with self._lock:
            if not self.accepting():
                return False
            operation()
            return True


# LLM: 一次物理模型调用的状态同时持有 filtered model delta 与原始 typed retry sink；两者不可互相冒充。
# 类用途: 保存单次模型调用的账本、流输出、重连显示出口和 native 工具参数。
@dataclass(frozen=True)
class _ModelGenerationState:
    agent: object
    params: ToolLoopExecuteParams
    chunk_filter: ToolBoundaryChunkFilter
    ledger: object
    call_id: str
    tool_rounds: int
    first_token_timeout_seconds: float
    on_chunk: object
    retry_sink: object
    # 原生 tool_use 协议下传给 backend.generate 的 tools schema；text 协议为 None。
    tools: list[dict] | None = None
    tool_choice: ToolChoice | None = None
    # native 下由 IR 历史翻出的厂商原生 messages；text 协议为 None（走单条 user prompt）。
    messages: list[dict] | None = None
    # 供应商真实 system/developer 通道使用的稳定宿主规则；不混入用户任务或 IR 历史。
    system_instruction: str = ""
    # 仅用于富 TUI 的人类可读耗时；不参与模型 timeout、重试或工具状态判断。
    started_at: float = 0.0
    # provider block-stop observer 已发布的 typed 展示边界；只用于抑制同一物理调用的 response fallback 重放。
    stream_observer_events: set[str] = field(default_factory=set)
    # 本次真实出站请求的未校准估算；响应返回后与 provider usage 成对，不对外展示。
    raw_context_estimate_tokens: int = 0
    # 稳定 provider 请求表面的摘要指纹；只用于拒绝跨模型/工具表面的错误校准复用。
    context_surface_fingerprint: str = ""
    # guard 与 worker 共享的"是否仍是当前调用"事实；放弃后 worker 不再提交插话或发出请求。
    liveness: _CallLiveness = field(default_factory=_CallLiveness)
    token_budget: RequestTokenBudget | None = None
    logical_call_id: str = ""
    compact_proof: CommittedCompactProof | None = field(default=None, repr=False, compare=False)
    compact_previous_call_id: str = ""
    compact_refused_reasoning: tuple[bool, str] | None = None


# LLM: 工具模型轮先按可选真实 child 范围冻结输入，再沿原 IR/preflight/调用/用量路径；冻结未知不改变有效模型。
# 函数用途: 用单调时钟补齐缺省组装起点，再沿原native预检、用量和响应链调用模型。
def generate_model_response(request: ModelGenerateParams):
    return drive_model_steps(generate_model_response_steps(request, park=False))


def generate_model_response_steps(request: ModelGenerateParams, *, park: bool = True):
    with native_schema_request_scope(request.agent, request.params):
        return (yield from _generate_model_response_steps(request, park=park))


def _generate_model_response_steps(request: ModelGenerateParams, *, park: bool):
    raise_if_cancelled()
    if is_interrupted():
        raise InterruptedError("model generation interrupted")
    if request.context_assembly_started_at <= 0.0:
        request = fast_replace(request, context_assembly_started_at=time.monotonic())
    first_model_checkpoint(request.agent, getattr(request.params, "request_id", ""), "prompt")
    model_selection.capture_first_request_input(request.agent, request.params, request.prompt)
    request = _materialize_native_prompt_facts(request)
    try:
        request = _freeze_model_request_budget(request)
        preflight = preflight_context_pressure_response(request)
    except RequestBudgetExceeded as exc:
        return request_budget_failure_response(request, exc)
    if preflight:
        return preflight
    runner_admission = _capture_runner_model_admission(request.agent)
    _check_runner_model_admission(runner_admission)
    first_model_checkpoint(request.agent, getattr(request.params, "request_id", ""), "preflight")
    _trace_model_start(request)
    # LLM: 覆盖的清除归「消费它的这次逻辑调用」：入口判定归属，结束时统一清（含异常路径），
    #   重试与自然回执轮都不再各自碰它。判定只读结构化字段，不读正文。
    owns_override = _owns_next_call_override(request.params)
    ledger = model_call_ledger(request.agent)
    scope = {"request_id": str(getattr(request.params, "request_id", "") or ""),
             "run_id": str(getattr(request.params, "run_id", "") or ""), "purpose": "main"}
    managed_call_id = provider_logical_call_id()
    logical_call_id = managed_call_id or ledger.open_logical_call(**scope, identity=logical_model_call_id(request))
    request = fast_replace(request, logical_call_id=logical_call_id, _runner_admission=runner_admission)
    close_logical_group = False
    try:
        state = _start_model_generation(request)
        # 门槛5补证(维护记录): 返回与响应配对的 final_state——重试成功后
        # 用 attempt-2 的 state 收口(其 call_id 落 finished), 不落在 attempt-1。
        response, final_state = yield from _generate_or_recover_context_pressure_steps(request, state, park=park)
        _record_run_cost(request, response)  # 审计 #19/#2:真实 USD 成本累计到 owner/run 维度
        response = _finish_model_generation(request, final_state, response)
        if committed_compact_proof(request.params) is not None:
            finish_compact_response(request.params, final_state.call_id, retry=_stream_incomplete_retryable(
                ModelTurnRequest(request.prompt, response, request.params)))
        # 外层仍可重试断流/上下文恢复；物理失败或超时本身不是逻辑组关闭证明。
        if managed_call_id:
            # 持久失败期仍可重放同一调用。只在原接纳路径确认成功后压实账本。
            if provider_result_complete(response):
                register_provider_logical_success(
                    partial(ledger.close_logical_call, **scope, logical_call_id=managed_call_id),
                )
        else:
            close_logical_group = (
                getattr(response, "runtime_status", "") != "context_overflow"
                and not _stream_incomplete_retryable(ModelTurnRequest(request.prompt, response, request.params))
            )
        return response
    finally:
        if close_logical_group:
            ledger.close_logical_call(**scope, logical_call_id=request.logical_call_id)
        if owns_override:
            _clear_next_call_reasoning_override(request.params)


# LLM: 动态事实仍进入canonical IR；降级覆盖必须从materialization副本移除，仅在实际发送时应用。
# 函数用途: 固化真实原生事实而不是临时桩，避免最终收口把模型展示替代品写成原始历史。
def _materialize_native_prompt_facts(request: ModelGenerateParams) -> ModelGenerateParams:
    if not native_tool_use_active(request.params):
        return request

    materialization_params = request.params
    if getattr(request.params, "compact_degradation_stubs", None):
        from copy import copy

        materialization_params = copy(request.params)
        object.__setattr__(materialization_params, "compact_degradation_stubs", {})
    provider_prompt, history = context_pressure.project_request_prompt_history(materialization_params, request.prompt)
    native_tool_ir_history(request.params)[:] = history
    return replace(request, prompt=provider_prompt)


# LLM: 输入身份只读真实 prompt/历史/工具/system；同一物理重试复用预算，投影变化必须重新校准计量。
# 函数用途: 生成本次冻结输入的摘要键，不读取磁盘或修改原生历史。
def _request_budget_input_identity(request: ModelGenerateParams) -> str:
    from . import native_tool_protocol

    call = logical_model_call_id(request)
    agent, params = request.agent, request.params
    memo = getattr(params, "_native_tools_memo", None)
    if resolve_native_tools is native_tool_protocol.resolve_native_tools:
        surface = resolve_native_tool_surface(agent, params)
        packed = surface.packed_budget_tools() if surface is not None else "null"
        if packed is not None:
            # Re-resolve the authorized surface first. Memoize only the last immutable
            # (surface, logical call, instruction) tuple, not provider send kwargs.
            first = hot_json.dumps(call, ensure_ascii=False, compact=True)
            last = hot_json.dumps(provider_system_instruction(agent.backend), ensure_ascii=False, compact=True)
            cached = memo.get("budget_digest") if isinstance(memo, dict) else None
            if cached is not None and cached[0] is surface and cached[1] == first and cached[2] == last:
                return cached[3]
            digest = hashlib.sha256(f"[{first},{packed},{last}]".encode()).hexdigest()
            if isinstance(memo, dict):
                memo["budget_digest"] = surface, first, last, digest
            return digest
        tools = surface.materialize() or None
    else:
        tools = resolve_native_tools(agent, params)
    value = hot_json.dumps([call, tools, provider_system_instruction(agent.backend)],
                           ensure_ascii=False, compact=True)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# LLM: 先捕获原遥测 CAS 再计量；该快照同时供预检、状态、记账，不把 raw 字符估算替代 calibrated current。
# 函数用途: 在预检前冻结本次请求预算，输入身份未变时沿用同一对象。
def _freeze_model_request_budget(request: ModelGenerateParams) -> ModelGenerateParams:
    identity = _request_budget_input_identity(request)
    if request.context_snapshot is not None and request.budget_input_identity == identity:
        return request
    binding = capture_context_usage_binding(request.agent, request.params)
    snapshot = model_visible_context_snapshot(request.agent, request.params, request.prompt, usage_binding=binding)
    budget = (model_request_token_budget(request.agent, input_tokens=snapshot.current_tokens, params=request.params)
              if max_output_tokens(request.agent) > 0 else None)
    return replace(request, token_budget=budget, context_snapshot=snapshot, budget_input_identity=identity)


def _record_run_cost(request: ModelGenerateParams, response: object) -> None:
    """采集 owner(config)/run_id(params)/model,记真实 USD 成本到全局台账(审计 #19/#2)。

    model 优先取 backend.model_name,缺则回退 config.model_name(部分后端不暴露 model_name 但 config 有)。
    """

    config = getattr(request.agent, "config", None)
    owner = str(getattr(config, "my_agent_owner_id", "") or "")
    run_id = str(getattr(request.params, "run_id", "") or "")
    backend = getattr(request.agent, "backend", None)
    backend_model = getattr(backend, "model_name", "")
    model = str(backend_model or getattr(config, "model_name", "") or "")
    llm_metrics.record_run_cost(owner, run_id, model, response, ledger=llm_metrics.cost_ledger_for_agent(request.agent),
                    api_base=str(getattr(backend, "api_base", "") or ""))


# LLM: 门槛5 重试本身一行都不放宽(fail-closed 资格判定保持原样)；本函数只在重试
# **确实发生过且拿到了响应** 时登记一条结构化事实——「这个 model turn 曾经因供应商
# 超时被重试, 而且重试这一枪是打出去了的」。它是续跑的必要条件, 不是充分条件:
# 是否放行还由 provider_timeout_resume_eligible 叠加「本轮确实做过工具工作」判定。
# 重试失败/不具资格时抛原异常, 因此正常收口的响应里绝不会有这条事实。
# 函数用途: 把当前 model turn 序号登记为「超时已被重试救回」, 供工具轮裁决层在同一
# 序号上判定是否放行至多一次轮内续跑(不解析模型正文, 不重放工具)。
def _record_provider_timeout_resume_eligibility(
    request: ModelGenerateParams,
    exc: ProviderTimeoutError,
) -> None:
    state = getattr(request.params, "live_archive_state", None)
    if not isinstance(state, dict):
        return
    sequence = _model_turn_sequence(params=request.params)
    if sequence <= 0:
        return
    turns = state.get(_PROVIDER_TIMEOUT_RESUME_STATE_KEY)
    if not isinstance(turns, dict):
        turns = {}
        state[_PROVIDER_TIMEOUT_RESUME_STATE_KEY] = turns
    turns[sequence] = {
        "reason": _RESUMABLE_PROVIDER_FAILURE_TIMEOUT,
        "timeout_stage": str(getattr(exc, "stage", "") or "provider_wall"),
        # 诊断位置随手一起留住，便于事后从事实表直接看出这次救回是握手超时还是首事件超时；
        # 读取方（provider_timeout_resume_eligible）只看 reason 与工具事实，这个键不参与放行判定。
        "timeout_wait_phase": str(getattr(exc, "wait_phase", "") or ""),
        "tool_rounds": int(getattr(request, "tool_rounds", 0) or 0),
    }


# LLM: 只读 live_archive_state 上的宿主序号字段, 不再另起一套 turn 计数源；
# 拿不到(伪 params/旧调用方)时返回 0 = 「本轮没有可续跑资格」, fail-closed。
# 函数用途: 读取当前 model turn 的宿主序号(与 _begin_model_turn_identity 同源)。
def _model_turn_sequence(params: object) -> int:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return 0
    try:
        return max(0, int(state.get("_model_turn_sequence") or 0))
    except (TypeError, ValueError):
        return 0


# LLM: 这是工具轮裁决层唯一允许读取的「本轮可恢复供应商失败」结构化事实入口；
# 判据是本次物理调用所属 model turn 序号被登记过, 与模型正文、工具名、文案无关。
# 收窄(R1 独立验收): 除「超时被重试救回」外, 还必须同时成立「本轮确实做过工作」——
# 否则纯问答轮(零工具执行)被救回后, 那一枪的完整终答会被一次多余的追问顶掉,
# 用户再也看不到它(信息丢失)。两条判据都是结构化事实, 都不读正文。
# 调用方(response_decision._no_tool_calls_decision)只按它决定是否续跑一次,
# 不得据此放宽门槛5 的重试资格, 也不得重放任何已执行工具。
# 函数用途: 查询「产出这条响应的那次模型调用之前, 本轮是否『超时被重试救回且确实做过工具工作』」。
def provider_timeout_resume_eligible(params: object) -> bool:
    sequence = _model_turn_sequence(params)
    if sequence <= 0:
        return False
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return False
    turns = state.get(_PROVIDER_TIMEOUT_RESUME_STATE_KEY)
    if not (isinstance(turns, dict) and sequence in turns):
        return False
    return _turn_has_executed_tools(params)


# LLM: 「本轮确实做过工作」的唯一权威读法 = run 级工具账本 executed_tools（只有真实执行
# 成功的工具由 _record_tool_call 写入, compact 续跑按同口径重建、不归零）。它与
# _no_tool_calls_decision 的空正文 nudge、finalization_compact_auto 的进展判定同源,
# 不另建计数源、不读 IR/正文; 拿不到该字段(伪 params)时返回 False = 不可续跑, fail-closed。
# 未采用「未闭合 required_actions」: 工具循环契约快照恒为空(见 runtime/loop_support.py
# _required_action_contract_snapshot), 拿它做判据会让续跑永不触发, 不是更权威而是失效。
# 函数用途: 判断本 run 是否已真实执行过工具, 即是否存在「未完成工作」的结构化迹象。
def _turn_has_executed_tools(params: object) -> bool:
    return bool(list(getattr(params, "executed_tools", None) or []))


# LLM: 交付归属的不可替代事实: 「这一枪正文是哪一次 request/turn 产生的」。
#   交付合并时它决定该段落记在谁名下(不能用当前序号反推——当前序号是后一枪);
#   response 只存引用, 不序列化、不复制正文。
# 类用途: 一条「已产生但还没交付」的答复段落及其来源轮次。
@dataclass(frozen=True)
class ProviderTimeoutProbeRollback:
    response: object
    turn_id: str = ""
    sequence: int = 0
    finished: bool = False


# LLM: 仅保存有可见正文、具有本轮身份的原响应；与原截断预算同上限，不改变探针登记。
# 函数用途: 在放行长度续写前追加一个有序交付候选。
def arm_output_limit_resume_segment(params: object, response: object) -> bool:
    from .tool_loop.response_decision import _TRUNCATED_OUTPUT_RESUME_COUNT

    state = getattr(params, "live_archive_state", None)
    sequence = _model_turn_sequence(params)
    if not isinstance(state, dict) or sequence <= 0 or not str(getattr(response, "text", "") or "").strip():
        return False
    entries = state.setdefault(DELIVERY_SEGMENTS_KEY, [])
    if not isinstance(entries, list) or sum(not row.get("finished") for row in entries) >= _TRUNCATED_OUTPUT_RESUME_COUNT:
        return False
    if any(isinstance(row, dict) and row.get("sequence") == sequence for row in entries):
        return False
    entries.append({"response": response, "turn_id": str(state.get("_current_model_turn_id") or ""),
                    "sequence": sequence})
    return True


# LLM: 只在模型刚返回、后到的消息还没进入本轮时登记，覆盖上一稿；None 表示这一稿不能直接交付。
# 函数用途: 记下被后到消息赶上的那一稿答复。
def note_answer_before_input(params: ToolLoopExecuteParams, response: object | None) -> None:
    state = params.live_archive_state
    if response is None:
        state.pop(ANSWER_BEFORE_INPUT_KEY, None)
        return
    state[ANSWER_BEFORE_INPUT_KEY] = {
        "response": response, "turn_id": str(state.get("_current_model_turn_id") or ""),
        "sequence": _model_turn_sequence(params), "finished": True,
    }


# LLM: pop 后不能再次交付；只接受当前模型轮之前的候选，次数上限由登记处把守，保持原产生顺序。
# 函数用途: 一次性取出长度续写候选、已写完的前一段答复及其真实来源。
def take_output_limit_resume_segments(params: object) -> tuple[ProviderTimeoutProbeRollback, ...]:

    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return ()
    entries = state.pop(DELIVERY_SEGMENTS_KEY, ())
    if not isinstance(entries, (tuple, list)):
        return ()
    current = _model_turn_sequence(params)
    return tuple(ProviderTimeoutProbeRollback(response=row["response"], turn_id=str(row.get("turn_id") or ""),
                                             sequence=row["sequence"], finished=row.get("finished") is True)
                 for row in entries
                 if isinstance(row, dict) and type(row.get("sequence")) is int
                 and 0 < row["sequence"] <= current and row.get("response") is not None)


# LLM: 探针登记/消费的唯一权威位置在生成层——这里才有 _model_turn_sequence 与超时事实表;
# 裁决层只调用 arm/take, 不自己解析 live_archive_state 的字段名或序号, 也不读模型正文。
# 返回 False = 拿不到结构化事实容器或序号: 调用方必须放弃这次追问(fail-safe)——
# 寄不出回退原文就不该买那一枪, 否则探针正文会顶掉用户本该看到的终答。
# source 语义: 重新挂载(carry)一条已经产生过的段落时必须传回它原本的来源, 否则交付账本
# 会把上一枪的正文错误地记到当前轮名下; 首次 arm 传 None = 来源就是当前轮。
# 副作用: 往 live_archive_state 写入一个只在本轮存活的登记(存的是响应对象引用, 不序列化)。
# 函数用途: 放行续跑探针之前, 把「探针之前那一枪的响应对象 + 它的来源轮次」登记为交付候选。
def arm_provider_timeout_resume_probe(
    params: object,
    response: object,
    *,
    source: ProviderTimeoutProbeRollback | None = None,
) -> bool:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict) or response is None:
        return False
    sequence = _model_turn_sequence(params)
    if sequence <= 0:
        return False
    state[_PROVIDER_TIMEOUT_RESUME_PROBE_STATE_KEY] = {
        "armed_sequence": sequence,
        "source": {
            "turn_id": (
                source.turn_id
                if source is not None
                else str(state.get("_current_model_turn_id") or "")
            ),
            "sequence": source.sequence if source is not None else sequence,
        },
        "response": response,
    }
    return True


# LLM: 消费一次的语义 = 「探针那一枪」就是登记之后紧邻的下一个 model turn。任何一次裁决都会
# pop 掉登记, 所以登记的生命周期恰好一个模型轮(需要跨多个 continue 存活时由裁决层按原来源
# 重新 arm, 见 response_decision._carry_provider_timeout_probe_segment);
# 序号不紧邻(中间插了自然语言返工/别的模型轮/陈旧登记)一律返回 None 且已清除 —— fail-closed:
# 宁可走原有语义, 也不交付陈旧正文。
# 判定只用结构化事实(登记序号 vs 当前 _model_turn_sequence), 不读 response.text、不匹配词。
# 副作用: 从 live_archive_state 删除登记(pop), 调用方每次裁决最多调用一次。
# 函数用途: 取出并清空「探针之前那一枪的响应对象与来源」; 不是紧邻探针那一枪时返回 None。
def take_provider_timeout_resume_probe(
    params: object,
) -> ProviderTimeoutProbeRollback | None:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return None
    entry = state.pop(_PROVIDER_TIMEOUT_RESUME_PROBE_STATE_KEY, None)
    if not isinstance(entry, dict):
        return None
    try:
        armed = int(entry.get("armed_sequence") or 0)
    except (TypeError, ValueError):
        return None
    if armed <= 0 or _model_turn_sequence(params) != armed + 1:
        return None
    response = entry.get("response")
    if response is None:
        return None
    raw_source = entry.get("source")
    source = raw_source if isinstance(raw_source, dict) else {}
    try:
        produced = max(0, int(source.get("sequence") or 0))
    except (TypeError, ValueError):
        produced = 0
    return ProviderTimeoutProbeRollback(
        response=response,
        turn_id=str(source.get("turn_id") or ""),
        sequence=produced,
    )


# LLM: 只读当前 model turn 的结构化来源(与 _begin_model_turn_identity 同源), 供交付账本把
# 「交付对象归谁」写成结构化事实; 不读正文、不做判定。
# 函数用途: 读取当前 model turn 的 turn_id 与序号。
def current_model_turn_source(params: object) -> dict[str, object]:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return {"turn_id": "", "sequence": 0}
    return {
        "turn_id": str(state.get("_current_model_turn_id") or ""),
        "sequence": _model_turn_sequence(params),
    }


# LLM: 交付账本是「一次交付由哪些段落合成」的唯一权威记录(段落顺序 + 每段来源 turn_id/序号 +
#   是否被投影进正文 + 排除原因), 只写叶子字段, 不存活对象。它不参与任何裁决: 交付对象本身
#   只从当前轮响应派生, 因此 prompt/response/usage 的来源同一性不依赖这份账本;
#   账本的价值是把"多段合成"这件事变成可审计、可验收的结构化事实。
# 函数用途: 登记一次合成交付的段落来源与顺序。
def record_assistant_delivery_segments(
    params: object,
    *,
    owner_turn_id: str,
    segments: list[dict[str, object]],
) -> None:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return
    state[_ASSISTANT_DELIVERY_STATE_KEY] = {
        "owner_turn_id": str(owner_turn_id or ""),
        "segments": [dict(row) for row in segments],
    }


def _generate_or_recover_context_pressure_steps(
    request: ModelGenerateParams, state: _ModelGenerationState, *, park: bool,
):
    """返回 (response, 与之配对的收口 state)。重试成功后是 attempt-2 的
    retry_state(其 call_id 由外层统一 finish 收口)——见 seq1545 补证。"""
    try:
        return (
            (yield from _generate_with_wall_timeout_steps(
                request, state, state.first_token_timeout_seconds, park=park,
            )),
            state,
        )
    except LongToolContentStreamAbort as exc:
        return (
            long_write_abort_response(
                exc,
                backend=str(getattr(request.agent.backend, "name", "") or ""),
            ),
            state,
        )
    except MalformedToolProtocolStreamAbort as exc:
        return (
            malformed_tool_protocol_abort_response(
                exc,
                backend=str(getattr(request.agent.backend, "name", "") or ""),
            ),
            state,
        )
    except ProviderTimeoutError as exc:
        _record_provider_timeout(_provider_timeout_record(request, state, exc))
        # 门槛5: 超时后按结构化 tool ledger 判定至多重试一次(只重发模型调用,
        # 不重放工具); 资格不足或重试再超时则原样上抛(无第三次)。
        retried = (
            (yield from _retry_once_after_timeout_steps(request, exc, park=True))
            if park and exc.stage != "wall_clock" else
            None if park else _retry_once_after_timeout(request, exc)
        )
        if retried is not None:
            retried_response, retried_state = retried
            return retried_response, retried_state
        raise
    except Exception as exc:
        record_model_call_failed(state.ledger, state.call_id, exc)
        publish_model_metrics(request.agent, request.params, pending=False)
        retry_request = _reload_request_for_off_list_rejection(request, state, exc)
        while retry_request is not None:
            retry_request = _freeze_model_request_budget(retry_request)
            preflight = preflight_context_pressure_response(retry_request)
            if preflight:
                return preflight, state
            retry_state = _start_model_generation(retry_request)
            try:
                response = yield from _generate_with_wall_timeout_steps(
                    retry_request, retry_state, retry_state.first_token_timeout_seconds, park=park,
                )
            except Exception as retry_exc:
                record_model_call_failed(retry_state.ledger, retry_state.call_id, retry_exc)
                publish_model_metrics(request.agent, request.params, pending=False)
                next_request = _reload_request_for_off_list_rejection(retry_request, retry_state, retry_exc)
                if next_request is None:
                    _trace_model_failure(retry_request, retry_exc)
                    raise
                retry_request = next_request
                continue
            return response, retry_state
        if is_context_window_error(exc):
            return (
                context_pressure_response(
                    request,
                    source="provider_error",
                    prompt_tokens=0,
                    detail=str(exc),
                ),
                state,
            )
        _trace_model_failure(request, exc)
        raise


def _reload_request_for_off_list_rejection(
    request: ModelGenerateParams, state: _ModelGenerationState, exc: BaseException,
) -> ModelGenerateParams | None:
    """仅对确已内联且未执行的脱表工具，各补表一次并重发模型请求。"""
    from ..backends.base import ProviderOffListToolRejected

    if not isinstance(exc, ProviderOffListToolRejected) or exc.side_effect_state != "not_started":
        return None
    live = request.params.live_archive_state
    name = exc.tool_name
    if (not isinstance(live, dict) or name not in live.get("inline_discovered_tools", ())
            or name in live.get("native_schema_reloaded_tools", ())
            or any(tool.get("name") == name for tool in state.tools or ())):
        return None
    for row in request.params.archive_tool_calls:
        if not isinstance(row, dict) or (row.get("tool_name") or row.get("tool")) != name:
            continue
        if row.get("handler_executed") is not False or row.get("effect_outcome") != "not_started":
            return None
    raise_if_cancelled()
    _check_runner_model_admission(request._runner_admission)
    if is_interrupted():
        return None

    from ..conversation.tool_discovery import record_session_discovered_tools
    from ._tool_loop_service import _activate_loop_tool_names
    from .runtime.capability_refresh import refresh_subagent_capabilities

    # 拒绝可能在临时授权撤销或到期后才回来，沿原能力入口重新核对本工具。
    params = refresh_subagent_capabilities(request.agent, request.params, tool_name=name)
    snapshot = params.tool_runtime_snapshot
    runtime = snapshot.runtime(name) if snapshot is not None else None
    allowed = params.allowed_tools
    if (runtime is None or not runtime.availability.available or not runtime.exposure.model_visible
            or (allowed is not None and name not in allowed)
            or (snapshot.allowed_tools is not None and name not in snapshot.allowed_tools)):
        return None
    record_session_discovered_tools(request.agent, (name,), params=params, native=True)
    live.setdefault("native_schema_reloaded_tools", set()).add(name)
    _activate_loop_tool_names(params, (name,))
    return replace(request, params=params) if params is not request.params else request


# LLM: 物理超时重试与模型轮共用guidance投递判据；保留当前IR配对、调用次数和原物理账本，不移动pre-I/O提交边。
# 函数用途: 没有未确认补充消息且工具回执完整时，沿原生成路径最多重试一次超时请求。
def _retry_once_after_timeout(
    request: ModelGenerateParams,
    exc: ProviderTimeoutError,
):
    """门槛5: 超时后至多重试一次, 只重发模型调用不重放工具。

    资格(fail-closed): IR 最后一条 tool_use 已确认(有配对 ToolResult)或
    无工具才可重试; 孤儿 tool_use(截断/未确认/未知)一律不重试。每 logical
    turn 全局最多一次: 同 logical 的物理尝试数 >1(本次超时已是首次)时不重试
    ——重试再超时无第三次。重试走 start_model_call_record 开 attempt-2
    新 call_id, physical_attempt 记账证明工具效果不重复。

    返回 (response, retry_state): retry_state 是 attempt-2 的收口 state,
    由外层统一 finish(seq1545 补证——attempt-2 的 call_id 必须落 finished,
    不能停留在 started/first_token)。
    """
    return drive_model_steps(_retry_once_after_timeout_steps(request, exc, park=False))


def _retry_once_after_timeout_steps(request: ModelGenerateParams, exc: ProviderTimeoutError, *, park: bool):
    # first_event/stream_idle 属于 response-stream reconnect：交给外层统一的
    # 会话运行时 退避链，确保有 1/5...5/5 可见进度，也避免这里先静默多打一枪
    # 造成总尝试数多于配置。外层仍会用同一 typed guidance guard 拒绝歧义重放。
    if exc.stage in {"first_event", "stream_idle"} or workflow_provider_remaining(request.params) == 0:
        return None
    if active_turn_input_has_unconfirmed_delivery(
        getattr(request.params, "live_archive_state", None)
    ):
        return None
    if not _ir_last_tool_use_confirmed(request):
        return None
    if _logical_physical_attempt_count(request) > 1:
        return None
    from .model.call_runtime import model_call_ledger

    request = fast_replace(request, context_assembly_started_at=float(model_call_ledger(request.agent).context.now()))
    _check_runner_model_admission(request._runner_admission)
    retry_state = _start_model_generation(request)
    try:
        response = yield from _generate_with_wall_timeout_steps(
            request, retry_state, retry_state.first_token_timeout_seconds, park=park,
        )
        # 门槛5 续跑(2026 真机): 重试已经打出去了, 但模型可能只回一句「我重新来」
        # 就结束(零工具调用) —— 那时旧行为会静默收口, 用户看到承诺 + 空提示符。
        # 这里只登记结构化事实, 决策仍归工具轮裁决层, 且只重发模型调用+一条宿主
        # 指令, 绝不重放工具。
        _record_provider_timeout_resume_eligibility(request, exc)
        return response, retry_state
    except ProviderTimeoutError as exc:
        _record_provider_timeout(_provider_timeout_record(request, retry_state, exc))
        return None  # 无第三次
    except Exception as exc:
        if retry_state.liveness.not_sent:
            record_model_call_failed(retry_state.ledger, retry_state.call_id, exc)
            publish_model_metrics(request.agent, request.params, pending=False)
            _trace_model_failure(request, exc)
        raise


def _ir_last_tool_use_confirmed(request: ModelGenerateParams) -> bool:
    """IR 最后一条 tool_use 是否已确认(有配对 ToolResult)。

    结构化 tool ledger 判定(门槛5): 重试资格不靠消息形状。无工具或最后
    tool_use 已收到配对回执 -> True(可重试); 孤儿 tool_use(截断/未确认/
    未知) -> False(fail-closed 不重试)。IR 不可得时按无工具处理(不误杀)。
    """
    try:
        history = native_tool_ir_history(request.params)
    except Exception:
        return True
    last_call_id: str | None = None
    for item in history:
        if isinstance(item, AssistantTurn):
            for call in item.tool_calls:
                last_call_id = call.call_id  # 取最后一条 tool_use 的 id
        elif isinstance(item, ToolResult):
            if last_call_id is not None and item.call_id == last_call_id:
                return True  # 最后 tool_use 已收到配对回执
    return last_call_id is None  # 无工具 -> 可重试; 有孤儿 -> fail-closed


def _logical_physical_attempt_count(request: ModelGenerateParams) -> int:
    """同 logical turn 已落账的物理尝试数(门槛5 全局最多一次判定)。

    从最近落账记录(本次超时)的 metadata.logical_call_id 取当前 logical 分组,
    与 start_model_call_record 落账同源, 不重新推导。
    """
    try:
        ledger = model_call_ledger(request.agent)
        records = list(ledger.records())
        if not records:
            return 0
        logical_id = str(records[-1].metadata.get("logical_call_id") or "")
        if not logical_id:
            return 0
        return sum(
            1
            for record in records
            if str(record.metadata.get("logical_call_id") or "") == logical_id
        )
    except Exception:
        return 0


def _provider_timeout_record(
    request: ModelGenerateParams,
    state: _ModelGenerationState,
    exc: ProviderTimeoutError,
) -> _ProviderTimeoutRecord:
    return _ProviderTimeoutRecord(
        request=request,
        ledger=state.ledger,
        call_id=state.call_id,
        first_token_timeout_seconds=state.first_token_timeout_seconds,
        exc=exc,
    )


def _capture_runner_model_admission(agent: object) -> Callable[[], None] | None:
    """从运行线程认领本轮身份；工作池和重试始终核对原宿主的同一执行轮。"""

    run_id = current_subagent_run_id(agent)
    if not run_id or not (attempt_id := current_subagent_attempt_id(agent)):
        return None
    manager = agent.subagents

    def require_current_attempt() -> None:
        if runner_control.runner_attempt_cancelled(manager, run_id, attempt_id):
            raise _ModelStoppedBeforeSend(f"子代理执行轮已停止，模型请求未发送（run={run_id}, attempt={attempt_id}）。")

    return require_current_attempt


def _check_runner_model_admission(runner_admission: Callable[[], None] | None, *, deadline=None, on_wait=None) -> None:
    raise_if_cancelled()
    if is_interrupted():
        raise InterruptedError("model generation interrupted")
    if runner_admission is not None:
        def read_runner():
            # 不并入调用方长期作用域；runner_control 自有短租在退避或排队前归还。
            with sqlite_connection_scope(enabled=False):
                runner_admission()

        verify_model_read(read_runner, model_read_deadline() if deadline is None else deadline, on_wait=on_wait)


def _trace_model_start(request: ModelGenerateParams) -> None:
    trace_runner_model_request_started(
        RunnerModelStageTraceRequest(
            agent=request.agent,
            params=request.params,
            tool_rounds=request.tool_rounds,
            prompt=request.prompt,
        )
    )


# LLM: 原账本先分配物理 call_id，再把同一编号冻结到可选 typed 流出口；估算CAS、重试、取消及工具选择沿原路径。
# 函数用途: 为一次模型请求建立调用账本，并让实时正文与最终提交使用同一个真实调用编号。
def _start_model_generation(request: ModelGenerateParams) -> _ModelGenerationState:
    _begin_model_turn_identity(request.params, request.tool_rounds)
    request = _freeze_model_request_budget(request)
    context_snapshot = request.context_snapshot
    ledger, call_id, first_token_estimate = start_model_call_record(
        request,
        context_snapshot=context_snapshot,
    )
    chunk_filter = _build_tool_boundary_chunk_filter(request, model_call_id=call_id)
    on_chunk = observed_chunk_filter(
        ledger=ledger,
        call_id=call_id,
        chunk_filter=chunk_filter,
        first_token_estimate=first_token_estimate,
        activity_callback=partial(
            _publish_runner_model_stream_activity,
            request,
            stream_kind="output",
        ),
    )
    surface = resolve_native_tool_surface(request.agent, request.params)
    tools = (surface.materialize() or None) if surface is not None else None
    remember_native_schema_presentation(request.params, surface)
    tool_choice = model_turn_tool_choice(request.params, tools)
    _remember_model_turn_tool_choice(request.params, tool_choice)
    proof = committed_compact_proof(request.params)
    previous, refused_reasoning = proof.permit.previous_send() if proof is not None else ("", None)
    return _ModelGenerationState(
        agent=request.agent,
        params=request.params,
        chunk_filter=chunk_filter,
        ledger=ledger,
        call_id=call_id,
        tool_rounds=request.tool_rounds,
        logical_call_id=request.logical_call_id,
        compact_proof=proof,
        compact_previous_call_id=previous, compact_refused_reasoning=refused_reasoning,
        first_token_timeout_seconds=first_token_estimate.timeout_seconds,
        on_chunk=on_chunk,
        retry_sink=request.params.effective_on_chunk,
        liveness=_CallLiveness(request._runner_admission),
        tools=tools,
        tool_choice=tool_choice,
        messages=_native_provider_messages(request.agent, request.params),
        system_instruction=provider_system_instruction(request.agent.backend),
        started_at=time.monotonic(),
        raw_context_estimate_tokens=context_snapshot.raw_estimated_tokens,
        context_surface_fingerprint=context_snapshot.context_surface_fingerprint,
        token_budget=getattr(request, "token_budget", None),
    )


# LLM: 原 ToolCall.turn_id 在每次模型生成前建立唯一身份；局部序号仍供超时探针时序使用，不能跨 Goal 轮或重建工作片代替身份。
# 函数用途: 更新当前模型调用的原身份和轮内序号，防止同 attempt 新工作片的工具被旧 Compact 引用误覆盖；不新增持久状态。
def _begin_model_turn_identity(params: object, tool_rounds: int) -> str:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return ""
    sequence = max(0, int(state.get("_model_turn_sequence") or 0)) + 1
    state["_model_turn_sequence"] = sequence
    repair = state.get("_first_turn_empty_repair")
    current = state.get("_current_model_turn_id")
    if isinstance(repair, dict) and current and repair.get("turn_id") == current:
        return current
    turn_id = f"{getattr(params, 'run_id', '')}:model:{sequence}:after-tools:{tool_rounds}:{uuid.uuid4().hex}"
    state["_current_model_turn_id"] = turn_id
    return turn_id


# LLM: Semantic model deltas become a throttled no-content child-state heartbeat. The exact text
# continues only to the existing TUI sink/model ledger; this projection stores phase and counts.
# 函数用途: 在慢模型持续输出时定期刷新子代理状态，避免用户把长推理误认为卡死。
def _publish_runner_model_stream_activity(
    request: ModelGenerateParams | _ModelGenerationState,
    chunk: object,
    *,
    stream_kind: str,
) -> None:
    content_chars = len(str(chunk or ""))
    if content_chars <= 0:
        return
    params = request.params
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return
    try:
        # 每块仍复核实时配置；导入留在模块级，避免流线程重复进入导入路径。
        config = runtime_config_reload.capability_config_for_agent(request.agent) or CapabilityConfig()
        if not bool(config.subagent_stream_activity_projection_enabled):
            return
        interval = max(1.0, float(config.subagent_stream_activity_interval_seconds))
    except Exception:
        interval = float(CapabilityConfig().subagent_stream_activity_interval_seconds)
    now = time.monotonic()
    turn_id = str(state.get("_current_model_turn_id") or "")
    previous = state.get(_RUNNER_STREAM_ACTIVITY_STATE_KEY)
    previous = previous if isinstance(previous, dict) else {}
    kind = str(stream_kind or "output").strip().lower()
    same_stream = (
        str(previous.get("turn_id") or "") == turn_id
        and str(previous.get("stream_kind") or "") == kind
    )
    try:
        last_emitted = float(previous.get("last_emitted_monotonic") or 0.0)
    except (TypeError, ValueError):
        last_emitted = 0.0
    try:
        previous_chars = max(0, int(previous.get("observed_chars") or 0))
    except (TypeError, ValueError):
        previous_chars = 0
    total_chars = (previous_chars if same_stream else 0) + content_chars
    state[_RUNNER_STREAM_ACTIVITY_STATE_KEY] = {
        "turn_id": turn_id,
        "stream_kind": kind,
        "last_emitted_monotonic": last_emitted,
        "observed_chars": total_chars,
    }
    if same_stream and now - last_emitted < interval:
        return
    state[_RUNNER_STREAM_ACTIVITY_STATE_KEY]["last_emitted_monotonic"] = now
    trace_runner_model_stream_active(
        RunnerModelStreamActivityTraceRequest(
            agent=request.agent,
            params=params,
            tool_rounds=request.tool_rounds,
            stream_kind=kind,
            observed_chars=total_chars,
        )
    )


# LLM: 保持原引导提交时机，转换及孤儿清扫复用纯投影；来源与普通状态分开，不能重排历史或改写用户输入。
# LLM: 每次出站按当前模型显式模态复核用户图片；换到不支持图的档案须明确失败，不能静默降为纯文。
# LLM: 临时降级覆盖只在出站历史副本应用，不能因生成或最后收口反写原始ToolResult。
# 函数用途: 将真实指引写入IR，再用独立降级视图构造出站消息，保持容量投影的相同协议字节。
def _native_provider_messages(agent: object, params: object) -> list[dict] | None:
    """native 下把 IR 历史和宿主运行时指引翻成厂商原生 messages。

    text 协议始终返回 ``None``。native 第一轮即使还没有 IR 工具历史，也必须
    返回 ``[]``，让 backend 保留“这是原生会话”的结构化事实，并从首个模型
    请求开始缓存稳定 prompt 与工具清单；不能把空 native 历史压成 text 路径。
    ``tool_context`` 有尚未转发的宿主指引时，继续返回结构化 user 消息。
    已结束会话在 provider_history_messages，本轮 user、工具往返和动态运行事实按时间顺序
    进入 IR；本函数只拼接这两段，不能重排消息或把 prompt 中的诊断副本再次发给 provider。
    """
    history = getattr(params, "tool_ir_history", None)
    _require_user_image_capability(agent, params)
    if not native_tool_use_active(params):
        return None
    seen = _forwarded_guidance_seen(params)
    guidance = unforwarded_runtime_guidance(
        getattr(params, "tool_context", None),
        seen,
    )
    if guidance:
        record_runtime_facts_turn_ir(params, "\n\n".join(guidance), source="runtime.guidance")
        history = getattr(params, "tool_ir_history", None)
    # Step 4 最后防线：发请求前再扫一遍孤儿（Step3 的整对回收漏了截断/异常中断/subagent
    # 提前结束/resume 等边界时，IR 仍可能残留「有 tool_use 无配对 tool_result」或反之）。
    # Anthropic 对孤儿一律 HTTP 400，这道 sweep 给孤儿 tool_use 补 stub、剔除孤儿
    # tool_result，保证出站永不带孤儿。
    # 非工具运行时指引已经在翻译前写入 RuntimeFactsTurn；后续请求会永久带着它，
    # 不再出现“首轮发送、下一轮因 seen 去重反而消失”的瞬态消息。
    if getattr(params, "compact_degradation_stubs", None):
        from .tool_ir_history import project_native_prompt_history

        _, history = project_native_prompt_history(params, "")
    return _with_pending_observation_screenshot(
        project_native_provider_messages(
            history, prior_messages=getattr(params, "provider_history_messages", None),
            memo=estimate_memo_for(params),
        ),
        params,
        agent,
    )


# LLM: 图片存在性读取原 IR 和携带包；仅在非原生协议或显式非空模态声明不包含 image 时拒绝；
#   未知模态（空列表）沿用原生多模态发送，与 _validate_native_input_media 保持一致。
# 函数用途: 阻止用户图片在不支持的协议或模型上被悄悄丢弃。
def _require_user_image_capability(agent, params):

    media = [ref for item in getattr(params, "tool_ir_history", ()) or () if isinstance(item, tool_ir.UserTurn)
             for ref in item.media if str(ref.get("media_type", "")).startswith("image/")]
    packets = getattr(params, "active_turn_user_inputs", ()) or ()
    media.extend(ref for packet in packets for ref in packet.get("input_media", ())
                 if str(ref.get("media_type", "")).startswith("image/"))
    attrs = getattr(params, "task_attributes", {}) or {}
    media.extend(ref for ref in attrs.get("input_media", ()) if str(ref.get("media_type", "")).startswith("image/"))
    declared = config_value_or_default(getattr(agent, "config", None), "model_input_modalities") or ()
    modalities = tuple(str(item).strip().lower() for item in declared)
    if media and (not native_tool_use_active(params)
            or bool(modalities) and "image" not in modalities):
        raise input_media.InputMediaError("当前模型或协议不支持图片，已拒绝丢图发送；请切换支持图片的模型。")


# 注入观察截图时给模型的固定说明：说明这是宿主补充的视觉材料，不是用户消息。
_OBSERVATION_SCREENSHOT_HINT = "（宿主补充：这是刚才 observe_window 的窗口截图，供辅助判断候选位置与画面状态。）"


# LLM: 观察截图是宿主补充的临时视觉事实（J16 第 9 节）：只在观察后的下一次请求注入一次，注入即消费；
#   它不在 IR、不在 provider_history、不写 transcript，历史前缀保持逐字稳定。落盘与档案判定已在
#   tool_call_archive_record 提取时完成，这里只负责把它拼成消息尾部的一条 user 消息。
#   注入前再按当前档案复核一次：落盘时支持图、注入时已换到不支持图的模型 → pending 丢弃（已 pop），不再注入。
# 函数用途: 把待注入的观察截图作为消息列表尾部的一条 user 消息附加给本次模型请求。
def _with_pending_observation_screenshot(messages: list[dict], params: object, agent: object) -> list[dict]:

    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return messages
    ref = state.pop(tool_ir_history.OBSERVATION_SCREENSHOT_PENDING_KEY, None)
    if not isinstance(ref, dict) or not str(ref.get("sha256") or ""):
        return messages
    if not input_media.model_accepts_images(agent):
        return messages
    content = [{"type": "text", "text": _OBSERVATION_SCREENSHOT_HINT}]
    content.extend(input_media.input_media_blocks([ref]))
    return [*messages, {"role": "user", "content": content}]


def _remember_model_turn_tool_choice(params: object, choice: ToolChoice) -> None:
    state = getattr(params, "live_archive_state", None)
    if isinstance(state, dict):
        state["_current_model_turn_tool_choice"] = choice
        trace = state.setdefault("tool_choice_trace", [])
        if isinstance(trace, list):
            trace.append(
                {
                    "turn_id": str(state.get("_current_model_turn_id") or ""),
                    "mode": choice.mode,
                    "tool_name": choice.tool_name,
                    "reason": choice.reason,
                }
            )


def _forwarded_guidance_seen(params: object) -> set:
    """返回跨轮持有的「已转发运行时指引」去重集合，挂在 ``live_archive_state`` 上。

    ``live_archive_state`` 是 ``ToolLoopExecuteParams`` 里 ``default_factory=dict`` 的
    可变字段，整个工具循环复用同一 params 实例，因此这个集合天然跨轮存活、无需新增
    dataclass 字段。拿不到 dict（伪 params/旧调用方）时退回一个一次性空集合——此时退化为
    单轮「全表未转发=全表」，仍不会重复，只是不跨轮记忆。
    """
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return set()
    seen = state.get("_forwarded_runtime_guidance")
    if not isinstance(seen, set):
        seen = set()
        state["_forwarded_runtime_guidance"] = seen
    return seen


# LLM: Provider full-thinking must be published before the chunk filter flushes assistant text;
# otherwise a non-streaming thinking block appears after its answer and breaks transcript order.
# 函数用途: 先收口思考与调用账，再签发同一次响应来源并刷新显示与 trace，不从后端正文恢复身份。
def _finish_model_generation(request: ModelGenerateParams, state: _ModelGenerationState, response):
    response = _recover_unclosed_long_write_response(request, response)
    if isinstance(response, ModelResponse):
        response.request_token_budget = getattr(state, "token_budget", None)
    _publish_provider_thinking(request, state, response)
    state.chunk_filter.finish()
    # 结清后本调用不再算在途：同一 owner 账本上别的会话一开新调用就可能把明细裁掉，签发来源和统计读完前须保留。
    with state.ledger.retain_call(state.call_id):
        record_model_call_finished(state.ledger, state.call_id, response)

        response_provenance.stamp_response_provenance(request.params, state.ledger, state.call_id, response)

        _finalization_service.FinalizationService(request.agent).checkpoint_model_usage(request.params)
        publish_model_metrics(request.agent, request.params, pending=False, response=response, call_id=state.call_id)
    record_provider_context_observation(
        request.agent,
        request.params,
        raw_estimated_tokens=state.raw_context_estimate_tokens,
        context_surface_fingerprint=state.context_surface_fingerprint,
        response=response,
    )
    trace_runner_model_response_received(
        RunnerModelStageTraceRequest(
            agent=request.agent,
            params=request.params,
            tool_rounds=request.tool_rounds,
            response=response,
        )
    )
    return response


# LLM: response 级完整思考只在流内 block-stop 尚未发布时兜底；仍只接受 type=thinking，禁止签名、redacted、tool_use 与普通 text。
# 函数用途: 为不支持流内思考终态的后端补发一次完整、默认折叠的模型思考。
def _publish_provider_thinking(
    request: ModelGenerateParams,
    state: _ModelGenerationState,
    response: object,
) -> None:
    if not _provider_thinking_projection_enabled(request.params):
        return
    if "thinking_completed" in getattr(state, "stream_observer_events", set()):
        return
    sink = getattr(request.params.effective_on_chunk, "write_thinking", None)
    if not callable(sink):
        return
    blocks = getattr(response, "assistant_content_blocks", None)
    if not isinstance(blocks, (list, tuple)):
        return
    parts = [
        str(block.get("thinking") or "").strip()
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "thinking"
    ]
    text = "\n\n".join(part for part in parts if part)
    if not text:
        return
    sink(
        text,
        duration_seconds=max(0.0, time.monotonic() - state.started_at),
    )


# LLM: Only backends declaring the typed thinking-completion capability may receive this keyword;
# untyped/fake/custom backends keep the historical generate call shape instead of failing at runtime.
# 函数用途: 只给明确支持思考流边界的后端组装增量/完成观察器，旧后端不接收陌生参数。
def _thinking_stream_observer(backend: object, state: object):
    params = getattr(state, "params", None)
    supports_typed_thinking = bool(
        getattr(backend, "supports_thinking_completion", False)
    )
    if not supports_typed_thinking or not _provider_thinking_projection_enabled(params):
        return None
    sink_owner = getattr(params, "effective_on_chunk", None)
    delta_sink = getattr(sink_owner, "write_thinking_delta", None)
    complete_sink = getattr(sink_owner, "write_thinking", None)
    activity_request = ModelGenerateParams(
        agent=getattr(state, "agent", None), params=params, prompt="",
        tool_rounds=int(getattr(state, "tool_rounds", 0) or 0),
    )
    call_id = getattr(state, "call_id", "")
    archive = getattr(params, "live_archive_state", None)

    def activity_sink(chunk):
        if chunk and callable(delta_sink):
            _mark_model_output_displayed(archive, call_id)
        _publish_runner_model_stream_activity(activity_request, chunk, stream_kind="thinking")

    if callable(complete_sink):
        complete = partial(_publish_streamed_thinking_completion, state, complete_sink)
        return _ThinkingStreamObserver(delta_sink, complete, activity_sink)
    if callable(delta_sink):
        return _ThinkingStreamObserver(delta_sink, None, activity_sink)
    return None


# LLM: block-stop 的完整思考是本次物理调用的显示终态；标记必须先写，再调用 sink，避免重入路径重复 fallback。
# 函数用途: 在供应商思考块结束时立即封口 TUI 块，并记录本轮无需在 response 收尾再次发布。
def _publish_streamed_thinking_completion(state: object, sink: object, text: str) -> None:
    content = str(text or "")
    if not content:
        return
    events = getattr(state, "stream_observer_events", None)
    if isinstance(events, set):
        events.add("thinking_completed")
    params = getattr(state, "params", None)
    _mark_model_output_displayed(getattr(params, "live_archive_state", None), getattr(state, "call_id", ""))
    sink(
        content,
        duration_seconds=max(
            0.0,
            time.monotonic() - float(getattr(state, "started_at", 0.0) or 0.0),
        ),
    )


# LLM: 该对象复用旧 on_thinking_delta 单参数接口并增加 typed complete 方法；不能缓存正文或参与模型历史。
# 类用途: 把思考增量与供应商块结束边界合成一个向后兼容的流观察器。
class _ThinkingStreamObserver:
    # LLM: 两个 sink 都来自同一宿主回合；complete sink 已绑定物理调用状态，不能跨调用复用。
    # 函数用途: 保存当前模型调用的思考增量和完成回调。
    def __init__(
        self,
        delta_sink: object,
        complete_sink: object,
        activity_sink: object = None,
    ) -> None:
        self._delta_sink = delta_sink
        self._complete_sink = complete_sink
        self._activity_sink = activity_sink

    # LLM: callable 形态保持旧 backend/collector 的 delta 合同；无 delta sink 时只静默等待 terminal。
    # 函数用途: 转发一段实时思考增量。
    def __call__(self, text: str) -> None:
        if callable(self._activity_sink):
            self._activity_sink(text)
        if callable(self._delta_sink):
            self._delta_sink(text)

    # LLM: 只有支持 provider block-stop 的 collector 会调用；不得在 response 收尾二次触发。
    # 函数用途: 转发当前完整思考块的结束事件。
    def complete(self, text: str) -> None:
        if callable(self._complete_sink):
            self._complete_sink(text)


# LLM: Only an actual task turn may project provider reasoning. The structured
# isolated scope marks a no-save presentation round whose private drafting must
# never appear as main-agent thinking or alter task state.
# 函数用途: 判断这次模型调用的思考是否属于用户正在观察的真实执行轮。
def _provider_thinking_projection_enabled(params: object) -> bool:
    return str(getattr(params, "context_scope", "") or "").strip().lower() != "isolated"


# LLM: 非流式回复里没闭合的长写文件按 content_transport_policy.MAX_INLINE_WRITE_CONTENT_CHARS 裁决（参数减量第 3 批起是代码常量，
#   不再读 agent.config）；native 直通不在这里裁决 text 协议标记。
# 函数用途: 完整回复收到后，把超出内联上限且没闭合的写文件调用换成结构化中止回复。
def _recover_unclosed_long_write_response(request: ModelGenerateParams, response):
    if native_tool_use_active(request.params):
        # native 直通：正文不裁决 text 协议标记（写内容走 tool_use blocks；
        # 正文提及 [TOOL_CALL] 由最终裁决 _native_prose_violation 处理）。
        return response
    text = str(getattr(response, "text", "") or "")
    abort = long_write_response_abort(
        text,
        max_inline_content_chars=MAX_INLINE_WRITE_CONTENT_CHARS,
        runtime_snapshot=request.params.tool_runtime_snapshot,
    )
    if abort is None:
        return response
    backend = str(
        getattr(response, "backend", "") or getattr(request.agent.backend, "name", "") or ""
    )
    return long_write_abort_response(abort, backend=backend)


# LLM: 沿原内联上限与 native bypass 装配过滤器；仅把当前账本编号交给 typed 流出口，不改模型 payload。
# 函数用途: 为同一次真实调用装配工具边界过滤器，保留旧调用方的缺省行为。
def _build_tool_boundary_chunk_filter(
    request: ModelGenerateParams, *, model_call_id: str = "",
) -> ToolBoundaryChunkFilter:
    # native 直通：text parser 不解析 native 正文（裁决归 _native_prose_violation，
    # 仅完整伪调用成对才拦），防止正文【提及】marker 被流式中途误杀
    # （真机 2026-08-06 MiniMax 形态）。
    return ToolBoundaryChunkFilter(
        _model_visible_chunk_callback(request.params, model_call_id),
        max_inline_content_chars=MAX_INLINE_WRITE_CONTENT_CHARS,
        bypass=native_tool_use_active(request.params),
        runtime_snapshot=request.params.tool_runtime_snapshot,
    )


def _model_visible_chunk_callback(params, model_call_id):
    writer = _model_chunk_callback(params.effective_on_chunk, model_call_id=model_call_id)
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return writer
    state["_model_display_call_id"] = model_call_id
    if not callable(writer):
        return writer

    def write(chunk):
        if chunk:
            _mark_model_output_displayed(state, model_call_id)
        return writer(chunk)

    return write


def _mark_model_output_displayed(state, model_call_id):
    if model_call_id and isinstance(state, dict) and state.get("_model_display_call_id") == model_call_id:
        state["_model_output_displayed"] = True


# LLM: 支持绑定的出口拿到冻结物理编号的闭包，迟到回调不会借用新身份；无编号或旧出口仍沿原 write_model/plain 回调。
# 函数用途: 优先绑定当前真实模型调用，同时兼容旧的文本回调接口。
def _model_chunk_callback(on_chunk: object, *, model_call_id: str = ""):
    bind = getattr(on_chunk, "bind_model_call", None)
    if model_call_id and callable(bind):
        return bind(model_call_id)
    writer = getattr(on_chunk, "write_model", None)
    return writer if callable(writer) else on_chunk


# LLM: 只用本次冻结输出预算与真实超时阶段记原账；不重发请求或修改超时策略。
# 函数用途: 保存当前物理调用的超时事实并发布原用量诊断。
def _record_provider_timeout(record: _ProviderTimeoutRecord) -> None:
    record_model_call_timeout(
        record.ledger,
        ModelCallTimeoutFacts(
            call_id=record.call_id,
            timeout_seconds=_effective_model_request_timeout_seconds(
                record.request.agent,
                record.first_token_timeout_seconds,
                token_budget=getattr(record.request, "token_budget", None),
            ),
            # 门槛2: stage 由异常携带（stream_idle/wall_clock/provider_declared），
            # getattr 兜底 provider_wall 兼容历史异常对象（门槛2 前无 stage 字段）。
            timeout_stage=str(getattr(record.exc, "stage", "") or "provider_wall"),
            # 诊断位置同理由异常携带（timeout_wait_phase=handshake 标出「握手没连上」）；
            # getattr 兜底空串，兼容历史上还没有这个字段的异常对象。不参与任何判定。
            timeout_wait_phase=str(getattr(record.exc, "wait_phase", "") or ""),
            elapsed_seconds=_provider_timeout_elapsed(record.ledger, record.call_id),
            idle_silence_seconds=_provider_timeout_idle_silence(record.ledger, record.call_id),
        ),
    )
    _trace_model_failure(record.request, record.exc)
    publish_model_metrics(record.request.agent, record.request.params, pending=False)


def _provider_timeout_idle_silence(ledger: object, call_id: str) -> float | None:
    """最后活动(last_activity_at)到掐断时刻的静默时长（门槛2 第三证据字段），
    只记秒数不混 token 延迟、不带 URL/prompt/响应内容。

    门槛2 终审边界③(seq1622-3): record 不在账或 ledger 异常时返回 None 而非
    0.0——与参数层合同一致(None=缺失/未计算, 数值含 0.0=真实计算), 不把
    fallback 与「真实零静默」合并(此前 fallback 0.0 会污染账本语义)。
    """
    try:
        item = ledger.record(call_id)
        if item is not None:
            return max(0.0, float(ledger.context.now()) - float(item.last_activity_at))
    except Exception:
        pass
    return None


def _provider_timeout_elapsed(ledger: object, call_id: str) -> float:
    """掐断时刻的真实墙钟经过（now - record.started_at），与 record 层时间戳
    双持贯通证据链；record 不在账或 ledger 异常时返回 0.0（行为不回归）。"""
    try:
        item = ledger.record(call_id)
        if item is not None:
            return max(0.0, float(ledger.context.now()) - float(item.started_at))
    except Exception:
        pass
    return 0.0


def _trace_model_failure(request: ModelGenerateParams, exc: BaseException) -> None:
    trace_runner_model_request_failed(
        RunnerModelStageTraceRequest(
            agent=request.agent,
            params=request.params,
            tool_rounds=request.tool_rounds,
            exc=exc,
        )
    )


# LLM: 一次模型请求失败（含墙钟超时、用户停止）后，这次调用的回复不会再被采纳：先按这次调用编号退回随它发出的
#   插话，再把原异常交给上层的超时重试或模型轮重试。流中止会换成合成回复、上下文超限走原恢复链，这两类不在这里退回。
#   无论守卫如何退出，都先收回本次展示 observer；底层 worker 未退出不代表请求仍是当前调用。
# 函数用途: 调用模型、结束等待展示；失败时退回可重提的补充消息并保留原异常。
def _generate_with_wall_timeout(
    request: ModelGenerateParams,
    state: _ModelGenerationState,
    first_token_timeout_seconds: float = 0.0,
):
    try:
        return _generate_through_wall_guard(request, state, first_token_timeout_seconds)
    except (LongToolContentStreamAbort, MalformedToolProtocolStreamAbort):
        raise
    except Exception as exc:
        if not is_context_window_error(exc):
            _restore_failed_call_turn_input(state)
        raise
    finally:
        closer = getattr(getattr(state, 'liveness', None), 'close_display_waiter', None)
        if callable(closer):
            closer()


def _generate_with_wall_timeout_steps(request, state, first_token_timeout_seconds, *, park):
    if not park:
        return _generate_with_wall_timeout(request, state, first_token_timeout_seconds)
    try:
        return (yield from _generate_through_wall_guard_steps(
            request, state, first_token_timeout_seconds, force_park=True,
        ))
    except (LongToolContentStreamAbort, MalformedToolProtocolStreamAbort):
        raise
    except Exception as exc:
        if not is_context_window_error(exc):
            _restore_failed_call_turn_input(state)
        raise
    finally:
        state.liveness.close_display_waiter()


# LLM: 退回失败只会让这批插话保持“提交不明”（守卫因此拒绝重试，与改动前一致），绝不能盖住原始模型异常。
# 函数用途: 尽力把失败调用带出的补充消息退回预留。
def _restore_failed_call_turn_input(state: _ModelGenerationState) -> None:
    try:
        restore_turn_input_after_failed_provider_call(
            state.agent, state.params, provider_call_id=state.call_id
        )
    except Exception:  # noqa: BLE001 - 保留原异常；退回失败按提交不明处理。
        return


class _GenerationResultQueue(Queue):
    """只属于一次guard；consumer退出后不再保留无人接收的结果或异常栈。"""

    def __init__(self) -> None:
        super().__init__()
        self._consumer_lock = Lock()
        self._consumer_exited = False

    def put(self, item, block=True, timeout=None) -> None:
        # 原队列无容量等待；此锁只线性化发表与consumer退出，不跨模型/连接关闭。
        with self._consumer_lock:
            if not self._consumer_exited:
                super().put(item, block=block, timeout=timeout)

    def close_consumer(self) -> None:
        discarded = []
        with self._consumer_lock:
            self._consumer_exited = True
            while True:
                try:
                    discarded.append(self.get_nowait())
                except Empty:
                    break
        # 释放时不持队列/consumer锁，不修改可能由provider其它持有者引用的异常。
        discarded.clear()


# LLM: Event在原中断锁下先set，向无界结果队列只放一次哨兵；不做socket清理，不反向获取中断锁。
# 类用途: 把原即时中断唤醒连接到正在阻塞的模型结果队列。
class _GenerationInterruptWake(Event):
    # LLM: 每次guard独占队列与去重锁，注册生命期由guard的上下文负责。
    # 函数用途: 绑定本次调用的轻量唤醒出口。
    def __init__(self, results: Queue) -> None:
        super().__init__()
        self._results = results
        self._send_lock = Lock()
        self._notify = None

    # LLM: 任意重复取消只入队一次，队列无界保证晚结果不会因哨兵占槽卡住。
    # 函数用途: 先通知结果等待者，不等待底层连接关闭。
    def set(self) -> None:
        with self._send_lock:
            if self.is_set():
                return
            super().set()
            self._results.put_nowait(_INTERRUPT_WAKE_SENTINEL)
            notify = self._notify
        if notify is not None:
            notify()

    def notify_when_cancelled(self, callback) -> None:
        with self._send_lock:
            if not self.is_set():
                self._notify = callback
                return
        callback()

    def close_notification(self) -> None:
        with self._send_lock:
            self._notify = None


@dataclass
class _ParkedModelCall:
    request: ModelGenerateParams
    state: _ModelGenerationState
    results: _GenerationResultQueue
    worker: WorkItemHandle
    timeout: float
    wake: _GenerationInterruptWake
    start_worker: object
    has_deadline: bool
    fence_output: bool
    deadline: float | None = None
    started: bool = False

    @property
    def model_call_id(self) -> str:
        return self.state.call_id

    def start(self) -> None:
        if not self.started:
            self.started = True
            self.deadline = time.monotonic() + self.timeout if self.has_deadline else None
            set_fence = getattr(self.state.liveness, "set_stop_fence", None)
            if callable(set_fence):
                set_fence(self.wake, self.deadline, fence_output=self.fence_output)
            try:
                self.start_worker()
            except (RuntimeError, MemoryError) as exc:
                if not self.worker.proven_not_started():
                    raise
                # 系统此刻不给新线程（进程数或内存到顶）：请求没有发出，也不会再有结果送来。把这件事作为本次调用的结果交出去，
                #   走原有的瞬时失败续跑；只抛出的话续片会一直等这个结果，这个会话从此不再回答。
                self.results.put(_BackendGenerateResult(exc=model_call_not_sent(exc)))

    def notify_when_ready(self, callback) -> None:
        self.wake.notify_when_cancelled(callback)
        self.worker.add_settled_callback(callback)

    def _deadline_expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def try_failure(self) -> _BackendGenerateResult | None:
        if self.wake.is_set():
            return _BackendGenerateResult(exc=_stop_model_call(self.state), guard_outcome="stop")
        if self._deadline_expired():
            _abandon_call(self.state)
            _interrupt_generation_worker(self.worker)
            return _BackendGenerateResult(exc=ProviderTimeoutError(
                f"模型接口请求超时: request_timeout={self.timeout:g}s", stage="wall_clock",
            ), guard_outcome="timeout")
        return None

    def try_result(self) -> _BackendGenerateResult | None:
        """消费一次结果或准确停止/到期事实，决不等候物理 worker。"""
        if self.wake.is_set():
            return self.try_failure()
        try:
            result = self.results.get_nowait()
        except Empty:
            return self.try_failure()
        if self.wake.is_set() or (self.deadline is not None and result.completed_mono >= self.deadline):
            return self.try_failure()
        return result

    def exited(self) -> bool:
        return self.worker.done() or self.worker.proven_not_started()


def _generate_through_wall_guard(
    request: ModelGenerateParams,
    state: _ModelGenerationState,
    first_token_timeout_seconds: float = 0.0,
):
    """同步调用方继续使用原中断和墙钟等待。"""
    return drive_model_steps(_generate_through_wall_guard_steps(request, state, first_token_timeout_seconds))


def drive_model_steps(steps):
    """用同一个模型等待协议驱动同步入口。"""
    outcome = None
    try:
        while True:
            try:
                parked = steps.send(outcome)
            except StopIteration as stop:
                return stop.value
            finally:
                # send 抛出的异常会保留本帧，交接后不能再从本帧持有其结果包装。
                outcome = None
            try:
                parked.start()
                response = _wait_for_generation_result(
                    parked.request, parked.state, parked.results, parked.worker, parked.timeout,
                    interrupt_registered=True,
                )
                outcome = _BackendGenerateResult(response=response)
            except Exception as exc:
                outcome = _BackendGenerateResult(exc=exc)
    finally:
        steps.close()


def _generate_through_wall_guard_steps(
    request: ModelGenerateParams,
    state: _ModelGenerationState,
    first_token_timeout_seconds: float = 0.0,
    *,
    force_park: bool = False,
):
    """仅提交一次原工作项，交出等待，直到收到该工作项的结果或停止事实。"""
    # 旧状态没有冻结预算时沿用双参数调用，不强加新字段或可选关键字。
    budget = getattr(state, "token_budget", None)
    timeout = _effective_model_request_timeout_seconds(request.agent, first_token_timeout_seconds,
        **({"token_budget": budget} if budget is not None else {}))
    timing = getattr(_MODEL_REQUEST_SELECTION_HOST.get(), "model_request_stage_timing", None)
    segment = None

    def _record_first_request() -> None:
        nonlocal segment
        mark_started = getattr(getattr(state, "ledger", None), "mark_backend_started", None)
        if mark_started is not None:
            mark_started(state.call_id)
        if timing is not None:
            segment = timing.start(request.agent, request.params.request_id)

    if timeout <= 0 and not force_park:
        _record_first_request()
        try:
            return _invoke_backend_generate(request.agent.backend, request.prompt, state)
        finally:
            if segment is not None:
                timing.finish(segment)


    results: _GenerationResultQueue = _GenerationResultQueue()
    agent = request.agent
    descriptor = getattr(type(agent), "_current_run_params", None)
    run_params_descriptor = descriptor if isinstance(descriptor, ThreadLocalAgentAttribute) else None
    run_params = getattr(agent, "_current_run_params", None) if run_params_descriptor is not None else None
    # 出生前取得准确调用的保留权；缺账、缺 call 或保留失败必须阻止真正发出模型请求。
    worker_retention = state.ledger.retain_call(state.call_id)

    def _target() -> None:
        _MODEL_WORKER_LOCAL.cleanup = (run_params_descriptor, agent, worker_retention)
        try:
            # 模型物理项只听自己的线程中断，避免继承父执行片的登记。
            with continuation_interrupt_scope(None):
                if run_params is not None:
                    run_params_descriptor.__set__(agent, run_params)
                result = _BackendGenerateResult(response=_generate_backend_response(request, state, timeout))
        except BaseException as exc:
            result = _BackendGenerateResult(exc=exc)
        finally:
            if segment is not None:
                timing.finish(segment)
        try:
            results.put(result)
        finally:
            # An exception result's traceback references this frame; dropping the local breaks that cycle,
            # so a result the caller never consumes cannot keep the request alive without the cyclic GC.
            del result

    try:
        worker = MODEL_CALL_POOL.prepare(_target, context=copy_context(),
                                         on_start=_record_first_request)
    except BaseException:
        worker_retention.release()
        raise

    def _interrupt_worker() -> None:
        try:
            _interrupt_generation_worker(worker)
        finally:
            if worker.proven_not_started():
                worker_retention.release()

    wake = _GenerationInterruptWake(results)
    try:
        with register_interrupt_wakeup(wake), register_interrupt_callback(_interrupt_worker):
            def start_worker():
                if is_interrupted():
                    _interrupt_worker()
                background_shutdown.start_background_model_work_item(worker, on_proven_not_started=worker_retention.release)

            parked = _ParkedModelCall(
                request, state, results, worker, timeout, wake, start_worker,
                has_deadline=timeout > 0 and not _transport_owns_stream_idle_timeout(agent),
                fence_output=force_park,
            )
            try:
                # S3 复审 D-P1-5：模型请求在 MODEL_CALL_POOL 的工作线程上发出，那里的归还看不到本线程的作用域；
                #   等待（或停泊）在本线程，所以交出等待之前就在本线程归还闲置的作用域连接。
                release_idle_scope_connections()
                if not force_park:
                    parked.start()
                result = yield parked
                if result.exc is not None:
                    exc = result.exc
                    del result
                    raise exc
                return result.response
            finally:
                if worker.proven_not_started():
                    worker_retention.release()
    finally:
        try:
            if worker.cancel_if_not_started():
                worker_retention.release()
        finally:
            wake.close_notification()
            results.close_consumer()


# LLM: 采纳前复核中断；显式注册的取消由外层异步转交，直接等待入口自行转交，不能在等待线程重复慢close。
# 函数用途: 共用即时队列唤醒和原墙钟期限，按本次实际注册事实选择唯一取消转交通道。
def _wait_for_generation_result(
    request: ModelGenerateParams,
    state: _ModelGenerationState,
    results: Queue[_BackendGenerateResult | object],
    worker: WorkItemHandle,
    timeout: float,
    *,
    interrupt_registered: bool = False,
):
    started = time.monotonic()
    transport_owns_timeout = _transport_owns_stream_idle_timeout(request.agent)
    # 同步工位启动前已冻结发送截止。启动和交接耗时不能在这里再领一份预算。
    fence = getattr(state.liveness, "_stop_fence", None)
    send_deadline = None if transport_owns_timeout or fence is None else fence[1]
    deadline = started + timeout
    if send_deadline is not None:
        deadline = min(deadline, send_deadline)

    def stopped():
        return is_interrupted() or (fence is not None and fence[0].is_set())

    while True:
        if stopped():
            _raise_generation_interrupted(state, worker, interrupt_registered=interrupt_registered)
        remaining = deadline - time.monotonic()
        # 启动期间期限耗尽时仍收取已排队的明确拒绝，不把它改成可重试的超时。
        result = None
        if transport_owns_timeout or remaining > 0 or send_deadline is not None:
            result = _poll_generation_result(
                results, _TOOL_STREAM_POLL_SECONDS if transport_owns_timeout else max(0.0, remaining),
            )
        if stopped():
            _raise_generation_interrupted(state, worker, interrupt_registered=interrupt_registered)
        if result is None or result is _INTERRUPT_WAKE_SENTINEL:
            if transport_owns_timeout or remaining > 0:
                continue
        elif result.exc is None:
            return result.response
        elif not (isinstance(result.exc, ModelCallAbandonedError) and send_deadline is not None
                  and result.completed_mono >= send_deadline):
            exc = result.exc
            del result
            raise exc
        # 只有原截止到期且没有结果，或工位在该截止后明确放弃本次发送，才按墙钟超时收口。
        _abandon_call(state)
        _interrupt_generation_worker(worker)
        worker.join(timeout=_MODEL_INTERRUPT_DRAIN_SECONDS)
        raise ProviderTimeoutError(
            f"模型接口请求超时: request_timeout={timeout:g}s",
            stage="wall_clock",
        )


# LLM: 先封迟到采纳；外层已有本次精确取消注册时不重复慢close，没有注册才转交；物理退出仍归原shutdown跟踪。
# 函数用途: 让用户取消经过唯一真实通道后有界等收尾，不等待展示或把逻辑返回当物理退出。
def _raise_generation_interrupted(state: _ModelGenerationState, worker: WorkItemHandle, *, interrupt_registered: bool = False) -> None:
    exc = _stop_model_call(state)
    if not interrupt_registered:
        _interrupt_generation_worker(worker)
    worker.join(timeout=_MODEL_CANCEL_DRAIN_SECONDS)
    raise exc


def _transport_owns_stream_idle_timeout(agent: object) -> bool:
    backend = getattr(agent, "backend", None)
    return bool(
        getattr(backend, "stream_enabled", False)
        and getattr(backend, "stream_timeout_is_idle", False)
    )


def _record_not_sent(state, backend, *, stopped: bool) -> bool:
    if state.liveness.reject_before_send(state.ledger, state.call_id, stopped=stopped):
        llm_metrics.record_llm_call(type(backend).__name__, 0.0, None, ok=False, not_sent=True)
    return state.liveness.not_sent


# 放弃只封住本次调用的发送资格，工作线程自行收尾尚未完成的持久提交。
def _abandon_call(state: _ModelGenerationState) -> None:
    state.liveness.abandon()
    if isinstance(state, _ModelGenerationState):
        _record_not_sent(state, state.agent.backend, stopped=True)


def _stop_model_call(state: _ModelGenerationState) -> InterruptedError:
    _abandon_call(state)
    if getattr(state.liveness, "not_sent", False):
        return _ModelStoppedBeforeSend("原执行轮已被停止，模型请求未发送。")
    return InterruptedError("模型接口请求已被用户停止")


def _interrupt_generation_worker(worker: WorkItemHandle) -> None:
    worker.interrupt()


# LLM: 每次最多等剩余请求预算或两秒，队列哨兵与正常结果均原样返回，不重置期限。
# 函数用途: 阻塞读取结果或即时取消字条，空超时返回None供原安全点复查。
def _poll_generation_result(
    results: Queue[_BackendGenerateResult | object],
    remaining: float,
) -> _BackendGenerateResult | object | None:
    try:
        return results.get(timeout=min(_TOOL_STREAM_POLL_SECONDS, remaining))
    except Empty:
        return None


# LLM: Streaming providers own request-local first-event/idle timing; non-stream providers alone may use the outer total guard.
# 函数用途: 按后端传输类型调用模型，并避免慢流通过修改共享 timeout 影响并发请求。
def _generate_backend_response(
    request: ModelGenerateParams, state: _ModelGenerationState, timeout: float
):
    backend = request.agent.backend
    # 流式传输通过 ProviderRequestOptions 获得 request-local 首包预算，并保留
    # backend.request_timeout 作为稳定的事件间 idle。共享实例不能被并发请求临时改写。
    if _transport_owns_stream_idle_timeout(request.agent):
        return _invoke_backend_generate(backend, request.prompt, state)
    original = getattr(backend, "request_timeout", None)
    if timeout <= 0 or original is None:
        return _invoke_backend_generate(backend, request.prompt, state)
    try:
        effective = max(float(original), float(timeout))
    except (TypeError, ValueError):
        effective = float(timeout)
    try:
        backend.request_timeout = effective
        return _invoke_backend_generate(backend, request.prompt, state)
    finally:
        backend.request_timeout = original


@contextmanager
def _model_generation_admission(state, profile_wait):
    """迟到 worker 不再排队；登记停止身份和复核原执行权仍在槽外。"""
    if not state.liveness.accepting():
        raise ModelCallAbandonedError(state.call_id)
    admission_options = {"wait_timeout": profile_wait} if profile_wait is not None else {}
    preflight_wait = profile_wait
    fence = state.liveness._stop_fence
    if fence is not None and fence[1] is not None:
        wall_remaining = max(0.0, fence[1] - time.monotonic())
        preflight_wait = min(wall_remaining, profile_wait) if profile_wait is not None else wall_remaining
    runner = state.liveness._runner_admission is not None

    # 首次核验、等槽后的复核及 runner 共用同一个进度出口；不计作供应商失败或模型正文。
    writer = getattr(getattr(state, "retry_sink", None), "write_runtime_wait", None)

    def on_wait(_code):
        nonlocal writer
        if not callable(writer):
            return
        emit, writer = writer, None
        try:
            emit("还在确认任务状态，正在自动处理，不用重发。")
        except Exception:
            pass  # 显示失败不改变执行资格。

    def verify_runner(deadline):
        if not state.liveness.run_if_current(lambda: None, deadline=deadline, on_wait=on_wait):
            raise ModelCallAbandonedError(state.call_id)

    with (model_transport_scope(state.agent, getattr(state.params, "attempt_id", ""),
                                runner_admission=verify_runner if runner else None, remaining=preflight_wait,
                                on_wait=on_wait) as verify,
          hot_path.global_llm_admission_slot(**admission_options, **({"after_wait": verify} if verify else {})),
          owner_model_activity_scope(state.agent)):
        yield


# LLM: 原observer/并发槽内核对宿主最终请求，再提交child/guidance；发送前拒绝HTTP为零，网络开始后不跨模型重发；owner占用随实际worker退出释放。
# 函数用途: 调用真实模型后端，记录物理尝试、耗时、并发与费用；排队事件只交当前用户显示。
def _invoke_backend_generate(backend, prompt: str, state: _ModelGenerationState):
    # LLM 热路径 RED + token + USD 成本埋点(审计 #19):计时 + 成败 + token + cost 发到默认
    # registry,/metrics 暴露。record_llm_call/record_llm_cost 内部异常隔离,绝不影响下面真实调用。
    # llm_inflight(§6-A2):在飞 LLM 并发 gauge——"1000 用户扇出成多少并发模型调用"的实测值。

    start = time.monotonic()
    label = type(backend).__name__
    model = str(getattr(backend, "model_name", "") or "")
    # 本次调用是否观察到过物理供应商尝试（started/失败/成功等非排队事件）；有过就不能把失败说成"没发出去"。
    transport_attempted = [False]

    # LLM: 排队只有本次请求的展示事实，不能写入供应商物理尝试或失败账；保留原 usage/耗时观察。
    # 函数用途: 将排队直接交给当前 typed sink，真实传输才登记模型调用账。
    def _observe_provider_attempt(event: dict[str, object]) -> None:
        if event.get("status") == "queued":
            _publish_transport_retry(state.retry_sink, event)
            return
        transport_attempted[0] = True
        record_model_provider_attempt(state.ledger, state.call_id, event)
        _trace_transport_retry(state, event)
        _publish_transport_retry(state.retry_sink, event)

    # 全局在飞 LLM 并发闸(T4 层4):默认关=nullcontext 零变化;配了 LLM_MAX_INFLIGHT 才封顶,
    # 拿槽在 llm_inflight 计数【之前】(槽满时等待期不算在飞,gauge 只反映真在飞)。
    # 请求前缀诊断始终开启：只算出站请求的不可逆摘要，不修改请求或记录正文、密钥。
    previous_message_count = _previous_request_message_count(state)
    with provider_attempt_observer(
        _observe_provider_attempt,
        cache_diagnostics=True,
        previous_message_count=previous_message_count,
        system_components=_prompt_system_components(prompt),
        components_unavailable_reason=_prompt_components_unavailable_reason(prompt),
    ):
        profile_wait, _ = _workflow_request_limits(backend, state.params)
        admitted = False
        try:
            with _model_generation_admission(state, profile_wait):
                admitted = True
                llm_inflight(1)
                try:
                    if is_interrupted():
                        raise _ModelStoppedBeforeSend("原执行轮已被停止，模型请求未发送。")
                    _workflow_request_limits(backend, state.params)
                    _register_call_before_send(backend, prompt, state)
                    response = _do_backend_generate(backend, prompt, state)
                finally:
                    llm_inflight(-1)
        except Exception as exc:
            # 注册、等槽和唤醒复核都可能拒绝。读失败保留原异常及其数据库副作用，不伪造停止。
            stopped = isinstance(exc, (InterruptedError, ToolCancelled, ModelCallAbandonedError))
            if not transport_attempted[0] and (not admitted or stopped or state.liveness.not_sent) and _record_not_sent(
                state, backend, stopped=stopped,
            ):
                if isinstance(exc, ToolCancelled):
                    raise _ModelCancelledBeforeSend("原执行轮已被停止，模型请求未发送。") from exc
                if isinstance(exc, InterruptedError) and not isinstance(exc, _ModelStoppedBeforeSend):
                    raise _ModelStoppedBeforeSend("原执行轮已被停止，模型请求未发送。") from exc
                raise
            not_sent = not transport_attempted[0] and llm_metrics.is_pre_send_rejection(exc)
            llm_metrics.record_llm_call(label, time.monotonic() - start, None, ok=False, not_sent=not_sent)
            raise
    llm_metrics.record_llm_call(label, time.monotonic() - start, response, ok=True)
    # 真实 USD 成本按 model 累计(审计 #19 残余)；自部署端点上没配单价的模型不记保守默认价。
    llm_metrics.record_llm_cost(model, response, api_base=str(getattr(backend, "api_base", "") or ""))
    return response


# 函数用途: 取出结构化提示布局上的稳定前缀组件摘要（RF-W5）；非结构化提示返回空元组。
def _prompt_system_components(prompt: object) -> tuple[tuple[str, str], ...]:
    layout = prompt_cache_layout(prompt)
    return tuple(layout.stable_components) if layout is not None else ()


# S1-6（V2-W10）：纯字符串 prompt（render_prepared_prompt 的非原生分支）没有缓存布局，逐组件摘要无从给出；
#   只返回白名单原因码，不读 prompt 正文。
# 函数用途: 说明本次请求为何没有 v3 组件摘要；有布局时返回空串，由 request_surface 自行判定。
def _prompt_components_unavailable_reason(prompt: object) -> str:
    return "text_protocol_prompt" if prompt_cache_layout(prompt) is None else ""


# LLM: 与 ModelCallLedger.provider_attempt 沿用一致的 thread_id / run_id 及同用途匹配口径，
#   只读调用账本内上一轮已登记请求面的消息条数，不写账本也不读正文。
# 函数用途: 取得同线程（或同 run）最近一次请求面的消息条数，供本次生成在精确边界处打检查点。
def _previous_request_message_count(state: _ModelGenerationState) -> int | None:
    ledger = getattr(state, "ledger", None)
    records_fn = getattr(ledger, "records", None)
    if not callable(records_fn):
        return None
    params = getattr(state, "params", None)
    attrs = getattr(params, "task_attributes", None)
    attrs = attrs if is_mapping(attrs) else {}
    thread_id = str(attrs.get("conversation_thread_id") or "")
    run_id = str(getattr(params, "run_id", "") or "")
    record_fn = getattr(ledger, "record", None)
    current = record_fn(state.call_id) if callable(record_fn) else None
    purpose = ""
    if current is not None:
        current_meta = getattr(current, "metadata", None)
        if is_mapping(current_meta) and current_meta.get("thread_id"):
            thread_id = str(current_meta["thread_id"])
        if is_mapping(current_meta):
            purpose = str(current_meta.get("purpose") or "")
        if getattr(current, "run_id", ""):
            run_id = str(current.run_id)
    try:
        records = list(records_fn())
    except Exception:
        return None
    for item in reversed(records):
        if getattr(item, "call_id", None) == state.call_id:
            continue
        meta = getattr(item, "metadata", None)
        if not is_mapping(meta):
            continue
        if thread_id:
            if meta.get("thread_id") != thread_id:
                continue
        elif str(getattr(item, "run_id", "") or "") != run_id:
            continue
        if purpose and str(meta.get("purpose") or "") != purpose:
            continue
        for key in ("request_surface", "cache_request_surface"):
            surface = meta.get(key)
            if is_mapping(surface) and surface:
                count = surface.get("message_count")
                return count if type(count) is int and count > 0 else None
        count = meta.get("current_message_count")
        if type(count) is int and count > 0:
            return count
    return None


def _register_call_before_send(backend, prompt: str, state: _ModelGenerationState) -> None:
    if not state.liveness.commit_if_current(lambda: None):
        raise ModelCallAbandonedError(state.call_id)
    _mark_call_before_send(backend, prompt, state)


def _submit_guidance_before_send(state: _ModelGenerationState, liveness: _CallLiveness) -> None:
    if not liveness.accepting():
        raise ModelCallAbandonedError(state.call_id)
    submitted = mark_injected_turn_input_submitted(
        state.agent,
        state.params,
        provider_call_id=state.call_id,
        accepting=liveness.accepting,
        commit_if_current=liveness.commit_if_current,
    )
    # 展示也可能写盘。再次复核后直接进入 backend；若展示期间停止，只退回本次调用。
    if not liveness.commit_if_current(liveness.mark_backend_entered):
        if submitted:
            _restore_failed_call_turn_input(state)
        raise ModelCallAbandonedError(state.call_id)


# Gateway 在自己的采用事务前验证候选，child 在写 submitted 前验证。两者最后仍以实际 kwargs 核验。
def _mark_call_before_send(backend, prompt: str, state: _ModelGenerationState) -> None:

    # 受管原代次在任何登记/插话提交前复核；失效时provider I/O未开始。
    require_agent_managed_owner_generation(state.agent, "model_generation")
    before_model_request_send(backend, prompt, state)
    verify_compact_before_send(backend, prompt, state)
    model_selection.mark_subagent_business_request_submitted(state.agent, state.params, provider_call_id=state.call_id)


# LLM: observer 只读结构化排队/重试字段；展示失败不得改变准入、模型或工具执行结果。
# 函数用途: 把 HTTP 层实际排队或即将执行的退避同步给客户端。
def _publish_transport_retry(sink_owner: object, event: dict[str, object]) -> None:
    if event.get("status") == "queued":
        _publish_provider_queue(sink_owner, event.get("provider_queue"))
        return
    if event.get("status") != "failed" or event.get("retry_scheduled") is not True:
        return
    sink = getattr(sink_owner, "write_provider_retry", None)
    if not callable(sink):
        return
    base_kwargs = {
        "scope": "transport",
        "attempt": int(event.get("retry_attempt") or 1),
        "total": int(event.get("retry_total") or 1),
        "delay_seconds": float(event.get("retry_wait_seconds") or 0.0),
        "error_type": str(event.get("error_type") or ""),
    }
    cause_params: dict[str, object] = {}
    http_status = event.get("http_status")
    if type(http_status) is int and 100 <= http_status <= 599:
        cause_params["http_status"] = http_status
    errno_name = event.get("socket_errno_name")
    if isinstance(errno_name, str) and errno_name.strip():
        cause_params["errno_name"] = errno_name.strip()[:40]
    try:
        if cause_params:
            sink(**base_kwargs, params=cause_params)
        else:
            sink(**base_kwargs)
    except TypeError:
        if cause_params:
            try:
                sink(**base_kwargs)
            except Exception:
                return
    except Exception:
        return


# LLM: sink 来自宿主原请求绑定，公开白名单由 writer 统一清洗；观测失败不能反噬请求。
# 函数用途: 发布排队状态，不假装已经发送或正在退避。
def _publish_provider_queue(sink_owner: object, value: object) -> None:
    sink = getattr(sink_owner, "write_provider_queue", None)
    if not callable(sink):
        return
    try:
        sink(value)
    except Exception:
        pass


# LLM: The durable retry projection reads only the transport observer's typed retry fields and
# cannot influence whether another request is attempted. Provider error bodies stay in the ledger.
# 函数用途: 在真正安排退避时更新当前子代理状态，后台任务也能看见正在第几次重连。
def _trace_transport_retry(
    state: _ModelGenerationState,
    event: dict[str, object],
) -> None:
    if event.get("status") != "failed" or event.get("retry_scheduled") is not True:
        return
    trace_runner_provider_retry_scheduled(
        RunnerProviderRetryTraceRequest(
            agent=state.agent,
            params=state.params,
            tool_rounds=state.tool_rounds,
            attempt=int(event.get("retry_attempt") or 1),
            total=int(event.get("retry_total") or 1),
            delay_seconds=float(event.get("retry_wait_seconds") or 0.0),
            error_type=str(event.get("error_type") or ""),
        )
    )


# LLM: 只有 backend 明确声明支持且当前确有原生工具 surface 时，才把工具参数 sink 传入；
# thinking block-stop 另用独立 capability，两个判断都不能靠 backend 名称或 prompt 文本。
# 函数用途: 选择本轮是否启用 provider 工具参数生成进度回调。
def _tool_input_progress_callback(backend: object, state: _ModelGenerationState):
    params = getattr(state, "params", None)
    sink = getattr(
        getattr(params, "effective_on_chunk", None),
        "write_tool_input_progress",
        None,
    )
    if (
        callable(sink)
        and bool(getattr(backend, "supports_tool_input_progress", False))
        and state.tools is not None
    ):
        return partial(_publish_tool_input_progress, state, sink)
    return None


# LLM: Tool-input progress forwards the provider's already-sanitized typed projection and emits
# the same throttled no-content runner activity used by text/reasoning streams.
# 函数用途: 同时更新工具参数生成状态并把原有进度对象交给 TUI sink。
def _publish_tool_input_progress(
    state: _ModelGenerationState,
    sink: object,
    payload: dict[str, object],
) -> None:
    # 本轮状态已经持有投影所需的身份，进度回调之间直接复用。
    _publish_runner_model_stream_activity(
        state,
        str(payload.get("received_chars") or ""),
        stream_kind="tool_input",
    )
    sink(payload)


# LLM: 强制 tool_choice(specific/required/none)必须同时关思考——部分兼容端点(如 工具运行时 zen)在思考模式下拒绝
#   强制工具选择；其余情况按本轮智能程度（request_reasoning_options，与自动选模投影同一函数）决定关思考或档位。
#   后端未声明支持 typed options 或没有任何控制项时返回 None，保持旧调用形态。
# 函数用途: 组装一次模型请求的 typed 选项（system 指令、思考开关、档位、首包预算）。
def _workflow_request_limits(backend, params):
    remaining = workflow_provider_remaining(params)
    if remaining == 0:
        raise ProviderTimeoutError("The read-only workflow deadline expired before send.", stage="wall_clock")
    limit = validate_workflow_provider(backend, params) if remaining is not None else None
    return remaining, limit


def _provider_request_options(backend, state: _ModelGenerationState, *, forced: bool) -> ProviderRequestOptions | None:
    remaining, output_limit = _workflow_request_limits(backend, getattr(state, "params", None))
    if not bool(getattr(backend, "supports_provider_request_options", False)):
        return None

    system_instruction = str(getattr(state, "system_instruction", "") or "")
    first_event_timeout = (
        max(0.0, float(state.first_token_timeout_seconds))
        if bool(getattr(backend, "stream_enabled", False))
        else None
    )
    refused = state.compact_refused_reasoning if isinstance(state, _ModelGenerationState) else None
    thinking_disabled, effort = refused or request_reasoning_options(
        getattr(state, "agent", None), getattr(state, "params", None), backend, forced=forced,
    )
    token_budget = getattr(state, "token_budget", None)
    if output_limit is not None and token_budget is not None and token_budget.output_tokens > output_limit:
        token_budget = fast_replace(token_budget, output_tokens=output_limit)
    if not (system_instruction or thinking_disabled or effort or first_event_timeout is not None
            or token_budget is not None or remaining is not None):
        return None
    return ProviderRequestOptions(
        system_instruction=system_instruction,
        thinking_disabled=thinking_disabled,
        first_event_timeout_seconds=first_event_timeout,
        reasoning_effort=effort,
        token_budget=token_budget,
        max_output_tokens=output_limit if token_budget is None else None,
        total_deadline_seconds=remaining,
    )


# LLM: 「只思考截断续跑」的一次性降档覆盖只允许活到紧邻这一次物理模型调用：请求参数在 generate
#   之前读取（_provider_request_options），无论成功、失败还是异常都在 generate 之后清除，
#   下一次调用恢复用户配置的强度。惰性导入避免模块级循环依赖；伪 params / 缺失 params 时为无操作。
# 函数用途: 清除挂在 params 上的「紧邻下一次调用」档位覆盖。
def _clear_next_call_reasoning_override(params: object) -> None:

    clear_next_call_reasoning_level(params)


# LLM: 「只思考截断续跑」的降档覆盖由消费它的那次逻辑调用负责清除（见 generate_model_response）：
#   入口判定本次调用是否拥有覆盖——非 isolated 参数视图（自然回执轮是另一用途）且序号已到武装点；
#   是则在调用结束时清。这样同一次续跑的超时重试保持降档、下一次逻辑调用自然恢复。
# 函数用途: 判断本次逻辑调用是否负责清除「紧邻下一次调用」的档位覆盖。
def _owns_next_call_override(params: object) -> bool:

    return next_call_override_owned(params)


# LLM: 仅把 backend 明确声明支持的 provider 增量/终态 callback 传给具备 typed sink
# 的宿主；fake/旧后端保持原关键字形态，流内思考终态不能在 response 收尾处重放。
#   最后业务逻辑调用的无正文诊断随本轮params留存，不能写共享backend或污染压缩辅助调用。
# 函数用途: 按当前原生工具、思考、智能程度和展示能力组装参数，调用一次模型后端并保存只读形状证据。
def _generate_with_request_options(backend, prompt: str, state: _ModelGenerationState):
    # text 协议(tools/messages 均为 None)保持原调用形态，不传新关键字，旁路/伪后端零改动。
    thinking_observer = _thinking_stream_observer(backend, state)
    tool_input_progress = _tool_input_progress_callback(backend, state)
    if state.tools is None and state.messages is None:
        kwargs: dict[str, object] = {"on_chunk": state.on_chunk}
        if (options := _provider_request_options(backend, state, forced=False)) is not None:
            kwargs["request_options"] = options
        if thinking_observer is not None:
            kwargs["on_thinking_delta"] = thinking_observer
        return _generate_and_remember(backend, prompt, state, kwargs)
    kwargs: dict[str, object] = {"on_chunk": state.on_chunk}
    forced = False
    if thinking_observer is not None:
        kwargs["on_thinking_delta"] = thinking_observer
    if tool_input_progress is not None:
        kwargs["on_tool_input_progress"] = tool_input_progress
    if state.tools is not None:
        kwargs["tools"] = state.tools
        tool_choice = state.tool_choice or ToolChoice.auto()
        kwargs["tool_choice"] = tool_choice
        forced = tool_choice.mode != "auto"
    if (options := _provider_request_options(backend, state, forced=forced)) is not None:
        kwargs["request_options"] = options
    if state.messages is not None:
        kwargs["messages"] = state.messages
    return _generate_and_remember(backend, prompt, state, kwargs)


# LLM: 两条组装路径共用的唯一发送点；诊断只读记录形状（tools 数、输出条目类型/长度），不改载荷、结果或重试。
# 函数用途: 发出一次模型请求，在原活性守卫内观察等待，结束后保存只读形状证据。
def _generate_and_remember(backend, prompt: str, state: _ModelGenerationState, kwargs: dict[str, object]):

    waiter = model_wait_activity(state)
    liveness = getattr(state, 'liveness', None)
    if waiter is not None and liveness is not None:
        liveness.bind_display_waiter(waiter)
    if isinstance(liveness, _CallLiveness) and liveness.fence_output:
        def fenced(callback):
            def emit(value):
                if liveness.accepting():
                    return callback(value)
                return None
            return emit

        for key in ("on_chunk", "on_thinking_delta", "on_tool_input_progress"):
            callback = kwargs.get(key)
            if callback is not None:
                kwargs[key] = fenced(callback)
    # S3-3：模型等待期间不占本线程作用域缓存的空闲 SQLite 连接；流式回调里的写入照常按需重开。
    release_idle_scope_connections()
    try:
        attempt = _verify_committed_compact_tool_wire(backend, prompt, state, kwargs)
        try:
            if isinstance(liveness, _CallLiveness):
                _submit_guidance_before_send(state, liveness)
            result = backend.generate(prompt, **kwargs)
        except (InterruptedError, ToolCancelled, ModelCallAbandonedError, SchedulerEffectRejected):
            if attempt is not None:
                attempt.finish(retry=False)
            raise
        except ProviderUsageLimitError as exc:
            if attempt is not None:
                # 合成 Gateway 的 429 后，单次降档被消费，重投影唯一变化是 thinking；只交接本次临时选项。
                options = kwargs.get("request_options")
                one_shot = state.compact_refused_reasoning is not None or next_call_override_applies(state.params)
                refused = provider_error_http_status(exc) == 429
                reasoning = ((options.thinking_disabled, options.reasoning_effort)
                             if refused and one_shot and options is not None else None)
                attempt.finish(retry=True, refused=refused, refused_reasoning=reasoning)
            raise
        except (ProviderRequestRejectedError, ProviderResponseError):
            # 明确拒绝或已返回的响应可沿原策略重新组装；其后的纠正请求是新的业务输入。
            if attempt is not None:
                finish_compact_response(state.params, state.call_id, retry=False)
            raise
        except Exception:
            if attempt is not None:
                attempt.finish(retry=True)
            raise
    except ProviderTimeoutError as exc:
        if exc.stage != "wall_clock" and workflow_provider_remaining(getattr(state, "params", None)) == 0:
            raise ProviderTimeoutError("The read-only workflow deadline expired during model execution.",
                                       stage="wall_clock") from exc
        raise
    finally:
        if waiter is not None:
            waiter.close()
    if workflow_provider_remaining(getattr(state, "params", None)) == 0:
        raise ProviderTimeoutError("The read-only workflow deadline expired during model execution.", stage="wall_clock")
    if not isinstance(liveness, _CallLiveness) or not liveness.fence_output or liveness.accepting():
        remember_model_call(getattr(state, "params", None), result, kwargs)
    return result


def verify_compact_before_send(backend, prompt, state, *, project_candidate=False):
    """提交首请求或采用意图前复核；最后一次物理发送仍用实际 kwargs 独立核验。"""
    proof = getattr(state, "compact_proof", None) or committed_compact_proof(state.params)
    if proof is None and not project_candidate:
        return None
    choice = (state.tool_choice or ToolChoice.auto()) if state.tools is not None else None
    options = _provider_request_options(backend, state, forced=choice is not None and choice.mode != "auto")
    if proof is None:
        from .tool_request_projection import ToolLoopRequestProjection, bind_native_request_wire

        projection = ToolLoopRequestProjection("ready", provider_prompt=prompt, system_instruction=state.system_instruction,
                                               messages=state.messages, tools=state.tools, tool_choice=choice)
        return bind_native_request_wire(state.agent, state.params, projection, request_options=options).wire_view
    return _verify_committed_compact_tool_wire(backend, prompt, state, {
        "tools": state.tools, "tool_choice": choice, "messages": state.messages, "request_options": options,
    }, consume=False)


def _verify_committed_compact_tool_wire(backend, prompt, state, kwargs, *, consume=True):
    from ..backends.base import native_request_wire_view
    from ..conversation.tool_discovery import verify_committed_compact_projection
    from .tool_request_projection import ToolLoopRequestProjection

    expected = getattr(state, "compact_proof", None)
    if expected is None and committed_compact_proof(state.params) is None:
        return None
    token = getattr(state.params, "cancellation_token", None)
    if token is not None and token.cancelled:
        retire_compact_retry(state.params)
        token.raise_if_cancelled()
    wire = native_request_wire_view(
        backend, prompt, tools=kwargs.get("tools"), tool_choice=kwargs.get("tool_choice"),
        messages=kwargs.get("messages"), request_options=kwargs.get("request_options"),
    )
    projection = ToolLoopRequestProjection("ready", provider_prompt=prompt, system_instruction=state.system_instruction,
                                           messages=kwargs.get("messages"), wire_view=wire)
    params = state.params
    identity = (state.logical_call_id, state.tool_rounds, params.run_id, params.request_id, params.task_id, params.attempt_id)
    attempt = verify_committed_compact_projection(state.agent, params, projection, consume=consume,
                                                 identity=identity, call_id=state.call_id,
                                                 host=_MODEL_REQUEST_SELECTION_HOST.get(), expected_proof=expected,
                                                 previous_call_id=state.compact_previous_call_id)
    return attempt if consume else wire


# LLM: 覆盖的清除不在物理调用层：每次物理尝试都清会让超时重试丢档、并误伤共享参数的其它用途
#   （见 generate_model_response 的逻辑调用级归属判定）。事件根须在原begin CAS获准后才进入backend，不持原store锁跨请求。
# 函数用途: 组装一次模型请求参数，取得当前事件操作资格后调用模型后端；普通任务不写scheduler。
def _do_backend_generate(backend, prompt: str, state: _ModelGenerationState):

    _generate_started = time.monotonic()
    with scheduler_effect_scope(state.agent, getattr(state.params, 'task_id', ''), state.call_id, kind='model'):
        result = _generate_with_request_options(backend, prompt, state)
    if os.environ.get("MY_AGENT_STAGE_DEBUG") == "1":
        # 诊断行走 stderr（gateway 的 nohup 2>&1 已并入日志文件）。
        print(
            "gateway run stage request_id=%s run_id=%s stage=model_generate"
            " elapsed_ms=%s"
            % (
                getattr(state.params, "request_id", "") or "",
                getattr(state.params, "run_id", "") or "",
                round((time.monotonic() - _generate_started) * 1000, 1),
            ),
            file=sys.stderr,
            flush=True,
        )
    return result
