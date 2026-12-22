# LLM: 普通与结构化辅助生成共享原模型账；观察回调只读。独立用量结算只降级普通遥测故障，原 typed 执行未知同对象交原请求收口。
# 模块用途: 记录 Compact 和结构化辅助调用，保留原载荷及统计，并返回无正文的调用观察。
"""统一记录 Compact 等非工具循环模型调用。"""

from __future__ import annotations

import inspect
import logging
import re
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from queue import Empty, Queue
from threading import Event, Lock, local
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ..agent_core.model.call_runtime import (
    compact_summary_output_reserve_tokens,
    max_output_tokens,
    model_call_ledger,
    model_name,
    record_model_call_failed,
    record_model_call_finished,
    record_model_provider_attempt,
    request_budget_supported_backend,
)
from ..agent_core.model.llm_metrics import is_pre_send_rejection, record_llm_call
from ..backends import ModelResponse, ProviderRequestOptions
from ..backends.errors import model_call_not_sent
from ..backends.gateway_helpers import provider_attempt_observer
from ..backends.provider_headers import provider_runtime_scope, provider_transport_scope
from ..backends.request_budget import RequestBudgetExceeded, RequestTokenBudget
from ..backends.response_completion import has_reasoning_content
from ..common.cancellation import (
    CancellationToken,
    current_cancellation_token,
    raise_if_cancelled,
)
from ..concurrency.interrupt import (
    continuation_interrupt_scope,
    is_interrupted,
    register_interrupt_callback,
    register_interrupt_wakeup,
)
from ..concurrency.work_item_pool import MODEL_CALL_POOL, WorkItemHandle, register_item_local_reset
from ..contracts.model_call_ledger import (
    ModelCallActivityParams,
    ModelCallFirstTokenParams,
    ModelCallStartedParams,
    ModelCallTimeoutParams,
)
from ..io.sqlite_scope import release_idle_scope_connections, sqlite_connection_scope
from ..memory_archive import estimate_tokens
from ..runtime_db.operations import model_transport_scope
from ..tooling.runtime_contracts import ToolChoice
from .compact_calibration import CompactRequestCalibration, calibrated_compact_request_tokens

if TYPE_CHECKING:
    from ..agent_core.model.call_monitor import FirstTokenTimeoutEstimate

# LLM: 辅助模型共享调用账与并发入口；精确 thread 写入 metadata，独立快照身份归原 store，不解析正文身份。
# 模块用途: 让压缩等辅助请求进入统一消耗与成本统计，原快照去重允许迟到物理事实补记。

# LLM: cabfix（2026-10-04）：辅助（压缩）调用此前没有任何可靠的调用级时限——
#   ①首事件：主模型按出站可见输入量估算动态首包预算并传给传输层，压缩没传，于是
#   大上下文的压缩会被基础读超时过早判成 first_event 超时（真机 ~1s）；
#   ②非流式：socket 读超时是"两次读之间的间隔"，不是调用总期限，慢滴流可以
#   无限期拖住一次压缩（真机可远超 request_timeout）；
#   ③流式：只要一直有有效事件就无限续期，没有总时限。
#   本模块统一给辅助调用补齐这三样，且不改变主模型/子代理路径的任何行为。
#
#   绝对期限的存在理由：压缩是在一个正在进行的用户回合里跑的辅助工作，它必须
#   有上界——否则一次卡住的压缩会把这个回合永久占住。上界取"比主模型对应总时限
#   更宽"，因为压缩通常是整段历史里最大的一次预填充，本该得到更多耐心。
#
# 字段用途: 辅助调用总时限的兜底窗口（秒），与 agent.request_timeout 取较大值。
AUXILIARY_CALL_FLOOR_SECONDS = 240.0
# LLM: 流式辅助调用的总时长上限。默认 1800 秒（30 分钟）：
#   - 比主模型对应总时限宽——主模型的 wall guard 用 max(request_timeout, 动态估算)，
#     压缩是历史里最大的一次预填充，理应有更大的预算；
#   - 但必须有上限：只要一直有有效事件就无限续期的流，会把一个用户回合永久占住，
#     这是 cabfix 要修的缺陷本身。30 分钟足够任何真实压缩完成，又不会无限。
#   - cabfix2：硬期限不能早于首包预算，否则"首包阶段"的耐心会被总时限反过来削掉；
#     实际取 max(本常量, 首包预算 + request_timeout)——这让 dynamic_timeout_max 这个
#     用户配置真的生效，而不是被一个写死的窗口静默覆盖。
#   不新增配置项：与 request_timeout / dynamic_timeout_max 同源推导，避免又多一个
#   用户需要理解、却又几乎不会调的旋钮。
AUXILIARY_STREAM_TOTAL_TIMEOUT_SECONDS = 1800.0


# LLM: 这里只投影精确 call_id 的原账；LRU 已移除该记录时次数为 None，不能编造零 HTTP。
# 类用途: 向调用者提供不含提示词、响应或凭据的辅助调用定位和传输次数。
@dataclass(frozen=True)
class AuxiliaryModelCallObservation:
    call_id: str
    provider_http_attempt_count: int | None


# LLM: 宿主提供真实身份；schema 交原 generate_structured，普通分支保留缓存面，二者都没有工具执行权。
# 类用途: 描述一次辅助调用及可选只读观察者；正文留在请求内，原账按真实任务统计。
@dataclass(frozen=True)
class AuxiliaryModelCallRequest:
    agent: object
    prompt: str
    messages: list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: ToolChoice | None = None
    system_instruction: str = ""
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""
    thread_id: str = ""
    attempt_id: str = field(default="", kw_only=True)
    purpose: str = "auxiliary"
    on_submitted: Callable[[str], None] | None = field(default=None, repr=False, compare=False, kw_only=True)
    response_schema: dict[str, Any] | None = None
    # 服务端压缩：True 时后端在历史末尾放压缩触发项而不是压缩指令（prompt 必须没有动态尾巴）；见 compact_remote。
    compaction_trigger: bool = False
    on_observation: Callable[[AuxiliaryModelCallObservation], None] | None = field(default=None, repr=False, compare=False)
    token_budget: RequestTokenBudget | None = None
    input_calibration: CompactRequestCalibration | None = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if _is_compact_purpose(self.purpose):
            from ..runtime_context import compact_attempt_id

            object.__setattr__(self, "attempt_id", compact_attempt_id(self.agent, self.attempt_id))


# LLM: 只进行一次逻辑分派，后端仍拥有内部 schema/传输重试；不把一次分派宣称成一次 HTTP，旧 generate 不改。
# 函数用途: 调用普通或结构化辅助模型并沿原账统计；失败与取消仍传播，观察者不能改变结果。
def generate_auxiliary_model_response(request: AuxiliaryModelCallRequest) -> object:
    raise_if_cancelled()
    if is_interrupted() or is_parked_call_abandoned():
        raise InterruptedError('auxiliary model interrupted')
    agent = request.agent
    if _is_compact_purpose(request.purpose) and request.token_budget is None:
        from .compact_request_budget import compact_request_tokens, freeze_compact_request_budget

        try:
            request = freeze_compact_request_budget(request, input_tokens=calibrated_compact_request_tokens(
                compact_request_tokens(request), request.input_calibration))
        except RequestBudgetExceeded as exc:
            if exc.reason != "input_overflow":
                from .compact_guard import ConversationCompactError

                raise ConversationCompactError("配置的摘要输出预算无法容纳", code="COMPACT_INVALID_OUTPUT_BUDGET") from exc
            raise
    backend = getattr(agent, "backend", None)
    method = "generate_structured" if request.response_schema is not None else "generate"
    generate = getattr(backend, method, None)
    if not callable(generate):
        raise RuntimeError("auxiliary model backend is unavailable")

    logical_call_ids: list[str] = []
    ledger, call_id, input_tokens = _start_auxiliary_call(request, backend, logical_call_ids)
    started_at = time.monotonic()
    label = type(backend).__name__
    response: object | None = None
    budget_state = [request.token_budget]
    try:
        response = _invoke_auxiliary_generate(request, generate, _AuxiliaryCallRef(
            ledger=ledger, call_id=call_id, timeouts=_auxiliary_timeout_plan(request, input_tokens),
            token_budget_state=budget_state,
        ))
        if isinstance(response, ModelResponse) and response.request_token_budget is None:
            response.request_token_budget = budget_state[0]
        raise_if_cancelled()
        if is_interrupted():
            raise InterruptedError('auxiliary model interrupted')
        record_model_call_finished(ledger, call_id, response)
    except Exception as exc:
        _record_auxiliary_failure(ledger, _AuxiliaryFailureCall(
            call_id=call_id, exc=exc, started_at=started_at, label=label,
        ))
        if _is_compact_purpose(request.purpose) and isinstance(exc, RequestBudgetExceeded) and exc.reason != "input_overflow":
            from .compact_guard import ConversationCompactError

            raise ConversationCompactError("配置的摘要输出预算无法容纳", code="COMPACT_INVALID_OUTPUT_BUDGET") from exc
        raise
    finally:
        try:
            if request.on_observation is not None:
                _report_auxiliary_observation(request, ledger, call_id)
        finally:
            for logical_call_id in logical_call_ids:
                ledger.close_logical_call(
                    request_id=str(request.request_id or ""), run_id=str(request.run_id or ""),
                    purpose="auxiliary", logical_call_id=logical_call_id,
                )
    try:
        record_llm_call(label, time.monotonic() - started_at, response, ok=True)
    except Exception:
        pass
    _record_auxiliary_cost(request, response)
    raise_if_cancelled()
    if is_interrupted():
        raise InterruptedError('auxiliary model interrupted')
    return response


# LLM: cabfix 修法②的收口要求：超时必须落成结构化的"时间到"，而不是只留一个异常类型。
#   账本层已有 timed_out 这个终态（contracts/model_call_ledger），这里按超时阶段区分——
#   ProviderTimeoutError 用它的 stage，其余异常仍走原来的 failed，不夸大也不掩盖。
#   任何记账失败都不得顶掉原始异常：调用方要拿到真实原因。
# 类用途: 一次辅助调用失败要写账的最小事实（身份、异常、起止与后端标签）。
@dataclass(frozen=True)
class _AuxiliaryFailureCall:
    call_id: str
    exc: BaseException
    started_at: float
    label: str


# 函数用途: 把辅助调用的失败写进模型账，超时记 timed_out、其它记 failed。
def _record_auxiliary_failure(ledger: object, call: _AuxiliaryFailureCall) -> None:
    call_id, exc = call.call_id, call.exc
    started_at, label = call.started_at, call.label
    try:
        from ..backends.errors import ProviderTimeoutError

        if isinstance(exc, ProviderTimeoutError):
            ledger.timeout(
                ModelCallTimeoutParams(
                    call_id=call_id,
                    timeout_stage=str(getattr(exc, "stage", "") or "provider_wall"),
                    timeout_seconds=float(getattr(exc, "timeout_seconds", 0.0) or 0.0),
                    elapsed_seconds=max(0.0, time.monotonic() - started_at),
                )
            )
        else:
            record_model_call_failed(ledger, call_id, exc)
    except Exception:  # noqa: BLE001 - 记账失败不能顶掉原始异常
        pass
    try:
        # 发送前的本地拒绝（共享退避未放行、预算拒绝等）不冒充上游错误，单列 not_sent（与主调用同口径）。
        record_llm_call(label, time.monotonic() - started_at, None, ok=False, not_sent=is_pre_send_rejection(exc))
    except Exception:
        pass


# LLM: 一次辅助调用只估算一次输入：_start_auxiliary_call 调这里记账，并把同一个数交给时限计划，
#   账本和传输层的耐心必须出自同一份估算。大压缩请求的材料有几十万 token，重复估算是纯 CPU 浪费
#   （Gateway 进程本就 CPU 吃紧）；不要在别处再调本函数复算。估算失败照记账原口径抛出。
# 函数用途: 按实际发出的材料（普通请求不含 schema，结构化请求加 schema）估算本次辅助调用的输入 token。
def _auxiliary_input_tokens(request: AuxiliaryModelCallRequest) -> int:
    material = {
        "prompt": str(request.prompt or ""), "messages": list(request.messages or []),
        "tools": list(request.tools or []), "system_instruction": str(request.system_instruction or ""),
    }
    if request.response_schema is not None:
        material["response_schema"] = request.response_schema
    return int(estimate_tokens(material))


# LLM: I/O 前冻结真实身份和输入估算；仅结构化请求增加 schema，普通请求的估算对象保持原样，正文不进 metadata。
#   返回的 input_tokens 就是记账用的那一份，调用方拿它算时限计划，不得再复算。
# 函数用途: 为辅助请求登记调用及归属，把实际声明的 schema 成本纳入同一本账；返回账本、调用号和输入估算。
def _start_auxiliary_call(
    request: AuxiliaryModelCallRequest,
    backend: object,
    logical_call_ids: list[str] | None = None,
) -> tuple[object, str, int]:
    ledger = model_call_ledger(request.agent)
    identity = uuid.uuid4().hex
    logical_call_id = f"auxiliary:{_purpose(request.purpose)}:{identity[:24]}"
    call_id = f"{logical_call_id}:attempt-1:{identity[24:32]}"
    input_tokens = request.token_budget.input_tokens if request.token_budget is not None else _auxiliary_input_tokens(request)
    # 首包预算与主调用同样在登记前估算并随记录保存：首事件超时后的上调按它扣掉排队预算，不用含排队的实际等待。
    first_event_estimate = _auxiliary_first_event_estimate(request, input_tokens)
    ledger.started(
        ModelCallStartedParams(
            call_id=call_id,
            backend=str(getattr(backend, "name", "") or ""),
            model=model_name(request.agent),
            input_tokens=input_tokens,
            output_tokens_estimate=(request.token_budget.output_tokens if request.token_budget is not None
                                    else max_output_tokens(request.agent)),
            request_id=str(request.request_id or ""),
            run_id=str(request.run_id or ""),
            metadata={
                "logical_call_id": logical_call_id,
                "physical_attempt": 1,
                "task_id": str(request.task_id or ""),
                "attempt_id": str(request.attempt_id or ""),
                "thread_id": str(request.thread_id or ""),
                "purpose": _purpose(request.purpose),
                "auxiliary": True,
                "server_managed_output": bool(request.token_budget and request.token_budget.server_managed_output),
                "compact_downshift_reason": _compact_downshift_reason(request, backend),
                **({"first_token_timeout_estimate": first_event_estimate.to_dict()}
                   if first_event_estimate is not None else {}),
            },
        )
    )
    # 精确身份交给宿主 finally；不能从可能已被细节上限淘汰的记录反查。
    if logical_call_ids is not None:
        logical_call_ids.append(logical_call_id)
    return ledger, call_id, input_tokens


# LLM: cabfix 修法①：首事件预算复用主模型的同一个估算函数（estimate_first_token_timeout +
#   first_token_timeout_options），不另写一套——两处口径必须一致，否则压缩与主模型会对
#   同样大的输入给出不同耐心。输入量用上面已算好的 input_tokens（与账本同一份估算），
#   估算失败或无动态超时配置时返回 None，让传输层保持原有基础读超时（不引入新行为）。
# 函数用途: 按辅助调用自己的输入估算，给出应当传给传输层的首事件预算秒数。
def _auxiliary_first_event_budget(request: AuxiliaryModelCallRequest, input_tokens: int) -> float | None:
    estimate = _auxiliary_first_event_estimate(request, input_tokens)
    if estimate is None:
        return None
    return max(0.0, float(estimate.timeout_seconds)) or None


# LLM: 与 _auxiliary_first_event_budget 同一口径，只多保留估算明细（含排队预算），供账本记录保存；失败返回 None。
# 函数用途: 按辅助调用的输入估算完整的首事件预算估计。
def _auxiliary_first_event_estimate(
    request: AuxiliaryModelCallRequest, input_tokens: int,
) -> FirstTokenTimeoutEstimate | None:
    try:
        from ..agent_core.model.call_monitor import (
            FirstTokenTimeoutParams,
            estimate_first_token_timeout,
        )
        from ..agent_core.model.call_runtime import (
            first_token_timeout_options,
            has_dynamic_timeout_config,
        )

        if not has_dynamic_timeout_config(request.agent):
            return None
        from ..backends.provider_availability import background_attempt_active

        options = first_token_timeout_options(request.agent)
        if background_attempt_active() and _is_compact_purpose(getattr(request, "purpose", "")):
            # 调整估算下限而非结果：排队只加一次，既有上限、历史样本及首包超时升级仍然生效。
            backend = getattr(request.agent, "backend", None)
            floor = min(options.max_timeout_seconds, _probe_timeouts(backend).first_event_budget_seconds)
            if floor > options.min_timeout_seconds:
                options = replace(options, min_timeout_seconds=floor)
        estimate = estimate_first_token_timeout(
            FirstTokenTimeoutParams(
                input_tokens=max(0, int(input_tokens)),
                ledger=model_call_ledger(request.agent),
                options=options,
                model=model_name(request.agent),
            )
        )
        return estimate
    except Exception:  # noqa: BLE001 - 估算是增强；失败退回基础读超时，不改变调用成败
        return None


# LLM: cabfix 修法②③：辅助调用的绝对期限。非流式取 request_timeout 与兜底窗口的较大值——
#   请求基础超时是运维已经调好的刻度，不该被辅助调用缩得更短；兜底窗口保证即使
#   配置成很小的值，辅助调用也不会完全没有上界。
#   流式不叠兜底窗口，而是取 max(流式总时限, 首包预算 + request_timeout)（cabfix2）：
#   ① 叠兜底会让 240 顶掉总时限，"宽但有限"失真；
#   ② 硬期限若短于首包预算，首包阶段的耐心会被总时限静默削掉（dynamic_timeout_max
#      配到 10800 时尤其明显）——加一个 request_timeout 的余量，让首包预算真正可用。
#   first_event 是 _auxiliary_timeout_plan 已算好的首包预算（None 表示没有），这里不复算。
# 函数用途: 算出一次辅助调用的绝对秒数上界；非流式与流式各用一档。
def _auxiliary_absolute_timeout(
    request: AuxiliaryModelCallRequest,
    *,
    streaming: bool,
    first_event: float | None,
) -> float:
    base = _auxiliary_base_request_timeout(request)
    if streaming:
        return max(base, AUXILIARY_STREAM_TOTAL_TIMEOUT_SECONDS, (first_event or 0.0) + base)
    return max(base, AUXILIARY_CALL_FLOOR_SECONDS)


# LLM: 时限计划只在发起前算一次：首包预算按记账那份输入估算推出，绝对期限再复用这个首包预算；
#   流式与否看后端 stream_enabled（和传输层实际走的分支一致）。
# 函数用途: 由本次辅助调用的输入估算，一次算出首事件预算和绝对期限。
def _auxiliary_timeout_plan(request: AuxiliaryModelCallRequest, input_tokens: int) -> AuxiliaryTimeoutPlan:
    backend = getattr(getattr(request, "agent", None), "backend", None)
    streaming = bool(backend is not None and getattr(backend, "stream_enabled", False))
    first_event = _auxiliary_first_event_budget(request, input_tokens)
    return AuxiliaryTimeoutPlan(
        first_event_budget_seconds=first_event,
        total_deadline_seconds=_auxiliary_absolute_timeout(request, streaming=streaming, first_event=first_event),
    )


# LLM: 读不到配置时退回 0，让两个分支各自的兜底常量决定下限（不引入新行为）。
# 函数用途: 取本次辅助调用对应 agent 的请求基础超时秒数，读不到返回 0。
def _auxiliary_base_request_timeout(request: AuxiliaryModelCallRequest) -> float:
    try:
        from ..agent_core.model.call_runtime import model_request_timeout_seconds

        return float(model_request_timeout_seconds(request.agent))
    except Exception:  # noqa: BLE001 - 读不到配置就用兜底常量
        return 0.0


# LLM: 两种生成共享原admission、provider scope和观察者；schema不启动工具循环，取消与后端异常原样退出；owner占用只随实际生成栈释放。
#   cabfix：这里是所有辅助调用的唯一咽喉，首事件预算和绝对期限都从这一处注入，不散落到各调用方。
# 函数用途: 在原并发槽调用已选方法，把实际流事件和 HTTP 尝试记入原模型账。
def _invoke_auxiliary_generate(
    request: AuxiliaryModelCallRequest,
    generate: object,
    call: _AuxiliaryCallRef,
) -> object:
    from ..llm_scale.hot_path import global_llm_admission_slot
    from ..observability.concurrency_metrics import llm_inflight, owner_model_activity_scope

    ledger, call_id = call.ledger, call.call_id
    on_chunk = _auxiliary_chunk_observer(ledger, call_id)

    # LLM: 只向当前 call_id 追加传输事实，不改请求或用量；消费者不得用此计数补猜 token。
    # 函数用途: 把后端每次 HTTP 观察记入当前辅助调用。
    def _observe_provider_attempt(event: dict[str, object]) -> None:
        record_model_provider_attempt(ledger, call_id, event)

    # 压缩类调用也算请求前缀诊断：账本按线程（或 run）和用途比较 system/工具/历史链。
    # live 摘要对比的是上次同用途摘要，不是上一条主请求；变化码不代表服务端命中。
    # 普通进度插话不带主工具上下文，独立其传输锚点/缓存亲和；账本、权限和真实线程保持原身份。
    transport_purpose = 'active_turn_input_reply' if request.purpose == 'active_turn_input_reply' else ''
    # 辅助模型的准入排队和同步 HTTPS/SSE 等待期间不占用当前线程的 SQLite 连接作用域或闲置缓存连接。
    release_idle_scope_connections()
    with provider_runtime_scope(request.agent, request), provider_transport_scope(transport_purpose), provider_attempt_observer(
        _observe_provider_attempt, cache_diagnostics=_is_compact_purpose(request.purpose),
    ):
        with (sqlite_connection_scope(enabled=False),
              model_transport_scope(request.agent, getattr(request, "attempt_id", ""),
                                    remaining=call.timeouts.total_deadline_seconds) as verify,
              global_llm_admission_slot(after_wait=verify or raise_if_cancelled),
              owner_model_activity_scope(request.agent)):
            if is_interrupted():
                raise InterruptedError("原执行轮已被停止，模型请求未发送。")
            from ..user_space.managed_owner_generation import require_managed_owner_generation

            # 准入槽等待之后、后端调用之前复核受管原代次。
            require_managed_owner_generation("auxiliary_generation")
            if is_parked_call_abandoned() or is_interrupted():
                raise InterruptedError("auxiliary model interrupted")
            llm_inflight(1)
            try:
                if request.on_submitted is not None:
                    request.on_submitted(call_id)
                return _call_backend(generate, request, on_chunk, timeouts=call.timeouts,
                                     budget_state=call.token_budget_state)
            finally:
                llm_inflight(-1)


# LLM: Delta accounting stores only token counts. It cannot influence provider liveness; a backend
# without an on_chunk keyword simply returns one terminal result.
# 函数用途: 创建辅助调用的流式计数回调，首段和后续活动分别写入统一模型账。
def _auxiliary_chunk_observer(ledger: object, call_id: str) -> object:
    saw_first_event = False

    def _on_chunk(chunk: str) -> None:
        nonlocal saw_first_event
        tokens = estimate_tokens(str(chunk or ""))
        if tokens <= 0:
            return
        if not saw_first_event:
            saw_first_event = True
            ledger.first_token(
                ModelCallFirstTokenParams(
                    call_id=call_id,
                    output_tokens_seen=tokens,
                )
            )
            return
        ledger.activity(
            ModelCallActivityParams(
                call_id=call_id,
                output_tokens_seen=tokens,
            )
        )

    return _on_chunk


# LLM: cabfix 的两个超时事实合成一个小数据类；两个字段都可能为 None，表示沿用原行为（不设该预算）。
# 类用途: 携带一次辅助调用的首事件预算与绝对期限。
@dataclass(frozen=True)
class AuxiliaryTimeoutPlan:
    first_event_budget_seconds: float | None = None
    total_deadline_seconds: float | None = None


# LLM: 一次辅助调用发起时的全部句柄：账本与调用号用于流事件和 HTTP 尝试记账，timeouts 是按记账那份
#   输入估算算好的时限计划；分派函数只读这三项，不再自己估算。
# 类用途: 打包一次辅助调用在账本里的身份和它的时限计划，传给分派函数。
@dataclass(frozen=True)
class _AuxiliaryCallRef:
    ledger: object
    call_id: str
    timeouts: AuxiliaryTimeoutPlan
    token_budget_state: list[RequestTokenBudget | None] = field(default_factory=list, repr=False, compare=False)


# LLM: 一次辅助调用的请求选项唯一组装点（cachecompact + cabfix 合并）：
#   - 压缩类同线程请求沿主请求读取同一档思考和档位（普通辅助任务不因共享 thread_id 改变采样策略）；
#     none 是摘要拒绝工具的选项，不代表主回合 forced；
#   - cabfix 的首包预算与绝对期限走同一个 ProviderRequestOptions 通道。
#   后端不接收 request_options 时：带了 system、思考或档位这类声明的必须失败，不能静默丢掉；
#   只有超时增强时静默缺席（测试替身或旧实现，没有真实传输需要保护）。
# 函数用途: 为辅助调用组装思考档位、系统指令和期限选项；没有可传项时返回 None。
def _auxiliary_provider_options(
    generate: object,
    request: AuxiliaryModelCallRequest,
    timeouts: AuxiliaryTimeoutPlan | None,
    budget_state: list[RequestTokenBudget | None] | None = None,
) -> ProviderRequestOptions | None:
    backend = getattr(request.agent, "backend", None)
    system_instruction = str(request.system_instruction or "")
    timeouts = timeouts or AuxiliaryTimeoutPlan()
    thinking_disabled, reasoning_effort = _compact_reasoning_options(request, backend)
    reasoning_update_effort = _compact_reasoning_update_effort(request, backend)
    output_cap = _compact_output_cap(request)
    effective_budget = request.token_budget
    supports = getattr(backend, "supports_reasoning_update_items", None)
    if (
        _is_compact_purpose(request.purpose)
        and effective_budget is not None
        and output_cap is not None
        and output_cap != effective_budget.output_tokens
        and getattr(backend, "name", "") == "openai_responses"
        and not reasoning_update_effort
        and callable(supports)
        and not supports()
    ):
        # 预算冻结到构建请求选项之间能力 memo 刚失效时，同步按保留档位重签预留并复核窗口准入。
        from .compact_request_budget import freeze_compact_request_budget

        effective_budget = freeze_compact_request_budget(
            replace(request, token_budget=None),
            input_tokens=effective_budget.input_tokens,
            allow_tail_downshift=False,
        ).token_budget
        if budget_state is not None:
            budget_state[:] = [effective_budget]
    declared = bool(system_instruction or thinking_disabled or reasoning_effort or reasoning_update_effort
                    or request.compaction_trigger)
    has_timeouts = timeouts.first_event_budget_seconds is not None or timeouts.total_deadline_seconds is not None
    if not (declared or has_timeouts or output_cap is not None or effective_budget is not None):
        return None
    if not _accepts_keyword(generate, "request_options"):
        if declared or (effective_budget is not None
                        and bool(getattr(backend, "supports_provider_request_options", False))):
            raise TypeError("auxiliary model backend does not accept request_options")
        if output_cap is not None and output_cap != max_output_tokens(request.agent):
            raise TypeError("auxiliary model backend cannot enforce required compact output cap")
        return None
    return ProviderRequestOptions(
        system_instruction=system_instruction,
        thinking_disabled=thinking_disabled,
        reasoning_effort=reasoning_effort,
        reasoning_update_effort=reasoning_update_effort,
        compaction_trigger=bool(request.compaction_trigger),
        max_output_tokens=output_cap,
        first_event_timeout_seconds=timeouts.first_event_budget_seconds,
        total_deadline_seconds=timeouts.total_deadline_seconds,
        # 旧后端仍用既有max_output_tokens控制；不把新预算对象塞进它不认识的选项。
        token_budget=effective_budget if request_budget_supported_backend(request.agent) else None,
        structured_budget_resolver=_structured_compact_budget_resolver(request, budget_state),
    )


# LLM: 初答复用已准入预算；schema修复按同一校准与完整输出C重签，媒体余量通过基线差保留一次，不存入backend。
# 函数用途: 给有额外schema包装的适配器提供宿主重规划入口，并记录实际响应对应的预算。
def _structured_compact_budget_resolver(request, budget_state):
    backend = getattr(request.agent, "backend", None)
    surface = getattr(backend, "structured_request_surface", None)
    if request.token_budget is None or request.response_schema is None or not callable(surface):
        return None
    from .compact_request_budget import compact_request_tokens, freeze_compact_request_budget

    original = surface(request.prompt, request.response_schema)
    baseline = calibrated_compact_request_tokens(compact_request_tokens(request), request.input_calibration)

    # LLM: 只能处理本次schema生成的最终输入，不复用到下一逻辑请求；失败不发第二次HTTP。
    # 函数用途: 输入变动后按原校准重算容量，首答仍返回同一个冻结预算对象。
    def resolve(prompt, tools):
        budget = request.token_budget
        if prompt != original["prompt"] or tools != original["tools"]:
            changed = replace(request, prompt=prompt, tools=tools, response_schema=None, token_budget=None)
            count = calibrated_compact_request_tokens(compact_request_tokens(changed), request.input_calibration)
            budget = freeze_compact_request_budget(changed,
                input_tokens=request.token_budget.input_tokens + count - baseline).token_budget
        if budget_state is not None:
            budget_state[:] = [budget]
        return budget

    return resolve


# LLM: 只给压缩类目的加本次输出封顶：读 call_runtime.compact_summary_output_reserve_tokens（与 compact 预算同源），
#   只在它小于主请求上限时才带（否则 None 沿后端配置）；后端不收 request_options 时静默不带（与期限同一口径），
#   供应商若因此判超窗仍走原分段链。
# 函数用途: 返回压缩辅助调用要发的 max_output_tokens；不适用时返回 None。
def _compact_output_cap(request: AuxiliaryModelCallRequest) -> int | None:
    if not _is_compact_purpose(request.purpose):
        return None
    return compact_summary_output_reserve_tokens(request.agent) or None


# LLM: 压缩降档只走"追加 configuration_update 项"这一条缓存安全的路（OpenAI 缓存文档：改请求级 reasoning.effort 会让
#   前缀失配，GPT-6 系列应改用 configuration_update 项）：请求级档位仍沿线程（见 _compact_reasoning_options），由后端
#   在 input 末尾插入档位更新项。条件：压缩目的、配置了 memory_compact_reasoning_level、后端声明
#   supports_reasoning_update_items()；其它后端一律返回空串，继续沿线程档位，不冒险改请求级参数。
# 函数用途: 返回压缩请求要通过 configuration_update 项申请的档位；不适用时返回空串。
def _compact_reasoning_update_effort(request: AuxiliaryModelCallRequest, backend: object) -> str:
    if not _is_compact_purpose(request.purpose) or _prefix_free_compact(request):
        return ""
    if getattr(backend, "name", "") != "openai_responses":
        return ""
    supports = getattr(backend, "supports_reasoning_update_items", None)
    if not callable(supports) or not supports():
        return ""
    if _compact_baseline_reasoning(request, backend)[0]:
        return ""
    from ..backends.reasoning_control import compact_reasoning_target

    configured = getattr(getattr(request.agent, "config", None), "memory_compact_reasoning_level", "low")
    target, _reason = compact_reasoning_target(backend, configured, compact_summary_output_reserve_tokens(request.agent))
    return target


# LLM: 只有后端声明支持 provider 请求选项、且是明确标记的压缩目的、带线程身份时，才按线程读取思考档位。
# 函数用途: 复用主对话前缀的压缩请求保留线程级思考分区（降档只走尾部更新项）；不带前缀的压缩请求按配置请求级降档。
def _compact_reasoning_options(request: AuxiliaryModelCallRequest, backend: object) -> tuple[bool, str]:
    baseline = _compact_baseline_reasoning(request, backend)
    return (_toggle_compact_thinking_off(request, backend, baseline)
            or _prefix_free_downshift(request, backend, baseline) or baseline)


# LLM: 只能整体开/关思考的模型（chat_template 控制方式，即 vLLM/SGLang 的 chat_template_kwargs.enable_thinking）
#   没有强度档位，压缩降档目标只能落到关闭思考。该开关只改生成提示尾部，前缀缓存按 token 复用，复用主对话前缀的
#   压缩请求也不换缓存分区，所以两种压缩形态都关。2026-11-27 60 路压测：Qwen3 默认思考，摘要被整段写进思考、
#   正文为空（27 次 EMPTY），整轮 COMPACT_ATTEMPT_BUDGET_EXHAUSTED。memory_compact_reasoning_level 留空/auto/off
#   时沿用会话档位（与其它控制方式同一口径）；会话已关闭思考保持关闭。
# 函数用途: 给聊天模板开关类模型的压缩请求关闭思考；不适用时返回 None，交给原有降档规则。
def _toggle_compact_thinking_off(request: AuxiliaryModelCallRequest, backend: object,
                                 baseline: tuple[bool, str]) -> tuple[bool, str] | None:
    if baseline[0] or not _is_compact_purpose(request.purpose):
        return None
    if str(getattr(backend, "reasoning_control", "none") or "none") != "chat_template":
        return None
    from ..backends.reasoning_control import compact_reasoning_target

    configured = getattr(getattr(request.agent, "config", None), "memory_compact_reasoning_level", "low")
    target, _reason = compact_reasoning_target(backend, configured, compact_summary_output_reserve_tokens(request.agent))
    return (True, "") if target == "off" else None


# LLM: 只有不带工具 + tool_choice=none 的压缩请求结构上不复用主对话前缀（DeepSeek 实测 none 不渲染工具），降档不会让热缓存失效；
#   目标沿 memory_compact_reasoning_level 与唯一档位表换算，表示不了、会话档已不高于目标或已关思考时返回 None，保持原档。
# 函数用途: 给无前缀压缩请求算请求级低档；复用前缀的分叉请求一律不在这里改档。
def _prefix_free_downshift(request: AuxiliaryModelCallRequest, backend: object,
                           baseline: tuple[bool, str]) -> tuple[bool, str] | None:
    thinking_disabled, effort = baseline
    if thinking_disabled or not effort or not _prefix_free_compact(request):
        return None
    from ..backends.reasoning_control import (
        REASONING_LEVELS,
        compact_reasoning_target,
        reasoning_request_values,
    )

    configured = getattr(getattr(request.agent, "config", None), "memory_compact_reasoning_level", "low")
    target, _reason = compact_reasoning_target(backend, configured, compact_summary_output_reserve_tokens(request.agent))
    if target not in REASONING_LEVELS or effort not in REASONING_LEVELS:
        return None
    if REASONING_LEVELS.index(target) >= REASONING_LEVELS.index(effort):
        return None
    return reasoning_request_values(target, str(getattr(backend, "reasoning_control", "none") or "none"), forced=False)


# 函数用途: 判断压缩请求是否结构上不带主对话前缀（不带工具且显式 tool_choice=none；分叉请求总是同工具 + auto）。
def _prefix_free_compact(request: AuxiliaryModelCallRequest) -> bool:
    return (_is_compact_purpose(request.purpose) and not list(request.tools or ())
            and getattr(request.tool_choice, "mode", "") == "none")


# LLM: 所有辅助调用都读取当前线程/模型配置；压缩工具 none 不冒充强制工具的关思考操作。
# 函数用途: 保留辅助请求原来的推理档位和已关闭思考状态。
def _compact_baseline_reasoning(request: AuxiliaryModelCallRequest, backend: object) -> tuple[bool, str]:
    if not bool(getattr(backend, "supports_provider_request_options", False)):
        return False, ""
    from ..settings.reasoning_effort import request_reasoning_options

    params = SimpleNamespace(task_attributes={"conversation_thread_id": str(request.thread_id).strip()})
    return request_reasoning_options(request.agent, params, backend, forced=False)


# LLM: 记账只报告映射事实，不把低档或输出上限冒称成摘要完整性的保证。
# 函数用途: 给没有有效降档的压缩调用记录原因。
def _compact_downshift_reason(request: AuxiliaryModelCallRequest, backend: object) -> str:
    if not _is_compact_purpose(request.purpose):
        return ""
    baseline = _compact_baseline_reasoning(request, backend)
    if (_toggle_compact_thinking_off(request, backend, baseline) is not None
            or _prefix_free_downshift(request, backend, baseline) is not None):
        return ""
    from ..backends.reasoning_control import compact_reasoning_target

    target, reason = compact_reasoning_target(backend,
        getattr(getattr(request.agent, "config", None), "memory_compact_reasoning_level", "low"),
        compact_summary_output_reserve_tokens(request.agent))
    supports = getattr(backend, "supports_reasoning_update_items", None)
    if target and (not callable(supports) or not supports()):
        return "downshift_unavailable"
    return reason


# LLM: Purpose 是宿主给定的结构化路由标签；仅压缩目的可应用压缩降档，其它辅助请求保留线程/模型配置。
# 函数用途: 判断辅助目的是否属于对话压缩，不从提示正文推断行为。
def _is_compact_purpose(purpose: str) -> bool:
    return str(purpose or "") in {
        "conversation_compact_summary",
        "conversation_compact_remote",
        "conversation_compact_media_digest",
        "compact_live_tool_summary",
        "compact_carried_summary",
    }


# LLM: 发送前检查签名，不用 TypeError 重试；显式 schema/历史/工具/system/options 不支持就失败，不能静默丢掉声明。
#   cabfix 的期限计划随 timeouts 传入，并入同一份 request_options。
# 函数用途: 将通用辅助输入交给原后端方法，保留同线程选项与期限，并维持普通调用的原参数形态。
def _call_backend(
    generate: object,
    request: AuxiliaryModelCallRequest,
    on_chunk: object,
    *,
    timeouts: AuxiliaryTimeoutPlan | None = None,
    budget_state: list[RequestTokenBudget | None] | None = None,
) -> object:
    kwargs: dict[str, object] = {}
    if request.response_schema is not None:
        if not _accepts_keyword(generate, "response_schema"):
            raise TypeError("auxiliary model backend does not accept response_schema")
        kwargs["response_schema"] = request.response_schema
    if _accepts_keyword(generate, "on_chunk"):
        kwargs["on_chunk"] = on_chunk
    if request.messages is not None:
        if not _accepts_keyword(generate, "messages"):
            raise TypeError("auxiliary model backend does not accept native messages")
        kwargs["messages"] = list(request.messages)
    if request.tools is not None:
        if not _accepts_keyword(generate, "tools"):
            raise TypeError("auxiliary model backend does not accept native tools")
        if not _accepts_keyword(generate, "tool_choice"):
            raise TypeError("auxiliary model backend does not accept tool_choice")
        kwargs["tools"] = list(request.tools)
        kwargs["tool_choice"] = request.tool_choice or ToolChoice.auto(
            "auxiliary_cache_surface"
        )
    options = _auxiliary_provider_options(generate, request, timeouts, budget_state)
    if options is not None:
        kwargs["request_options"] = options
    prompt = request.prompt if isinstance(request.prompt, str) else str(request.prompt or "")
    return generate(prompt, **kwargs)




# LLM: 只读精确调用记录，观察者异常只留类型无关警告、不影响原模型结果；缺记录保持未知而非零请求。
# 函数用途: 把原 HTTP 次数与调用编号交给宿主，用于诚实报告内部重试的统计边界。
def _report_auxiliary_observation(request: AuxiliaryModelCallRequest, ledger: object, call_id: str) -> None:
    try:
        record = ledger.record(call_id)
        request.on_observation(AuxiliaryModelCallObservation(
            call_id, record.provider_attempt_count if record is not None else None,
        ))
    except Exception:
        logging.getLogger(__name__).warning("辅助模型调用观察暂不可用；原结果保持不变")


# LLM: Callable signatures are inspected before network submission. Unknown built-in signatures
# use the project backend contract, whose generate method accepts all declared keywords.
# 函数用途: 判断模型后端是否接收某个关键字，防止用异常重试造成重复请求。
def _accepts_keyword(callable_obj: object, keyword: str) -> bool:
    try:
        signature = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return True
    return keyword in signature.parameters or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


# LLM: Cost metrics consume only normalized model identity and provider usage. Failures here are
# observability failures and must not change the Compact result.
# 函数用途: 将辅助调用费用同时计入全局和 owner/run 成本指标。
def _record_auxiliary_cost(
    request: AuxiliaryModelCallRequest,
    response: object,
) -> None:
    try:
        from ..agent_core.model.llm_metrics import (
            cost_ledger_for_agent,
            record_llm_cost,
            record_run_cost,
        )

        model = model_name(request.agent)
        # 自托管/本机端点上的未定价模型不记保守兜底美元（与主调用同口径，见 model_pricing.self_hosted_unpriced）。
        api_base = str(getattr(getattr(request.agent, "backend", None), "api_base", "") or "")
        record_llm_cost(model, response, api_base=api_base)
        config = getattr(request.agent, "config", None)
        record_run_cost(
            str(getattr(config, "my_agent_owner_id", "") or ""),
            str(request.run_id or ""),
            model,
            response,
            ledger=cost_ledger_for_agent(request.agent),
            api_base=api_base,
        )
    except Exception:
        pass


# LLM: 独立 request_id 沿原 store 范围/摘要幂等提交；普通遥测故障降级，typed 执行未知保原对象上抛，已追加事实不回滚或重做。
# 函数用途: 保存独立压缩或探测用量；显示故障不改变模型结果，执行权未知须由原请求核实，不能假结清。
def settle_standalone_model_usage(request: object, *, source: str = "conversation_compact", usage_only: bool = False) -> None:
    from ..agent_core.model.call_runtime import model_call_summary
    from .model_metrics import publish_model_metrics

    try:
        store, agent = request.store, request.agent
        append = getattr(getattr(store, "model_usage", None), "append_snapshot_once", None)
        if not callable(append):
            return
        summary = model_call_summary(agent, request_id=request.request_id, run_id=request.run_id, include_model_usage=True)
        count = int(summary.get("physical_model_attempt_count") or 0)
        if not count:
            return
        thread_id = request.thread.thread_id
        append({
            "thread_id": thread_id, "request_id": request.request_id,
            "run_id": request.run_id, "task_id": request.task_id,
            "source": source, "model_calls": summary, "now": time.time(),
        })
        params = SimpleNamespace(request_id=request.request_id, run_id=request.run_id,
            live_archive_state={}, task_attributes={"conversation_thread_id": thread_id})
        # 已结束的独立压缩没有工具执行权；没有原始响应就不伪造最近缓存与速度。
        publish_model_metrics(agent, params, pending=False, tool_count=0, usage_only=usage_only)
    except Exception:
        logging.getLogger(__name__).warning("独立模型调用用量保存失败；调用结果不受影响", exc_info=False)


# LLM: Purpose is a bounded diagnostic label, not a routing decision or prompt-derived status.
# 函数用途: 规范辅助调用用途标签，避免空值或超长内容污染模型账。
def _purpose(value: object) -> str:
    return str(value or "auxiliary").strip()[:80] or "auxiliary"


# LLM: 只读 ModelResponse 的形状和 typed 终态；未知标签有界保留，正文、思考、参数、签名和凭据不得进入返回值。
# 函数用途: 为摘要失败日志生成固定字段诊断；不推断 token 上限、不发请求、不改变原响应或恢复分类。
def auxiliary_response_shape(response: object) -> dict[str, str | int | bool]:
    text_chars = len(str(getattr(response, "text", "") or "").strip())
    tool_use_count = len(getattr(response, "tool_use_blocks", None) or [])
    blocks = getattr(response, "assistant_content_blocks", None) or []
    return {
        "text_chars": text_chars,
        "tool_use_count": tool_use_count,
        "thinking_only": not text_chars and not tool_use_count and has_reasoning_content(blocks),
        **{name: _diagnostic_label(getattr(response, name, "")) for name in (
            "stop_reason", "runtime_status", "runtime_reason", "runtime_source", "turn_end_reason",
        )},
        "truncated": bool(getattr(response, "truncated", False)),
    }


# LLM: 终态字段允许供应商扩展，但不得把多行内容或异常长值带入日志；不把未知值映射成已知状态。
# 函数用途: 保留最多 80 字符的机器标签，非法形状只显示固定标记。
def _diagnostic_label(value: object) -> str:
    label = str(value or "")
    return label if not label or re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", label) else "invalid_label"


_PARKED_CALL_GUARD: ContextVar[Event | None] = ContextVar("auxiliary_parked_call_guard", default=None)
_AUXILIARY_WAKE_SENTINEL = object()
_AUX_WORKER_LOCAL = local()


def _reset_aux_worker_scope() -> None:
    cleanup = getattr(_AUX_WORKER_LOCAL, "cleanup", None)
    if cleanup is None:
        return
    del _AUX_WORKER_LOCAL.cleanup
    descriptor, agent = cleanup
    try:
        if descriptor is not None:
            descriptor.__delete__(agent)
    except AttributeError:
        pass


register_item_local_reset(_reset_aux_worker_scope)


def is_parked_call_abandoned() -> bool:
    """判断当前在 MODEL_CALL_POOL 上停泊执行的辅助调用是否已被取消或超时放弃。"""
    guard = _PARKED_CALL_GUARD.get()
    return guard is not None and guard.is_set()


class _AuxiliaryResultQueue(Queue):
    """只属于一次停泊辅助调用；消费者退出后丢弃未消费结果，避免持有栈帧引用。"""

    def __init__(self) -> None:
        super().__init__()
        self._consumer_lock = Lock()
        self._consumer_exited = False

    def put(self, item, block=True, timeout=None) -> None:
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
        discarded.clear()


class _AuxiliaryInterruptWake(Event):
    """把原即时中断唤醒连接到停泊辅助调用的结果队列与继续回调。"""

    def __init__(self, results: Queue) -> None:
        super().__init__()
        self._results = results
        self._send_lock = Lock()
        self._notify = None

    def set(self) -> None:
        with self._send_lock:
            if self.is_set():
                return
            super().set()
            self._results.put_nowait(_AUXILIARY_WAKE_SENTINEL)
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


@dataclass(frozen=True)
class _AuxiliaryOutcome:
    response: object = None
    exc: BaseException | None = None
    guard_outcome: str = ""
    completed_mono: float = field(default_factory=time.monotonic)


@dataclass
class _ParkedAuxiliaryModelCall:
    """与 GatewayRequestContinuations 协议对齐的辅助/摘要模型调用停泊句柄。"""

    model_call_id: str
    results: _AuxiliaryResultQueue
    worker: WorkItemHandle
    timeout: float
    wake: _AuxiliaryInterruptWake
    start_worker: Callable[[], None]
    has_deadline: bool
    on_abandon: Callable[[], None] | None = None
    deadline: float | None = None
    started: bool = False

    def start(self) -> None:
        if not self.started:
            self.started = True
            self.deadline = time.monotonic() + self.timeout if self.has_deadline else None
            try:
                self.start_worker()
            except (RuntimeError, MemoryError) as exc:
                if not self.worker.proven_not_started():
                    raise
                # 与主模型调用相同：请求没有发出就不会有结果送来，只抛出的话续片会永远等下去。
                self.results.put(_AuxiliaryOutcome(exc=model_call_not_sent(exc)))

    def notify_when_ready(self, callback) -> None:
        self.wake.notify_when_cancelled(callback)
        self.worker.add_settled_callback(callback)

    def _deadline_expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _abandon(self) -> None:
        if self.on_abandon is not None:
            self.on_abandon()

    def try_failure(self) -> _AuxiliaryOutcome | None:
        if self.wake.is_set():
            self._abandon()
            return _AuxiliaryOutcome(exc=InterruptedError("辅助模型调用收到停止信号"), guard_outcome="stop")
        if self._deadline_expired():
            from ..backends.errors import ProviderTimeoutError

            self._abandon()
            self.worker.interrupt()
            return _AuxiliaryOutcome(
                exc=ProviderTimeoutError(
                    f"辅助模型接口请求超时: request_timeout={self.timeout:g}s", stage="wall_clock",
                ),
                guard_outcome="timeout",
            )
        return None

    def try_result(self) -> _AuxiliaryOutcome | None:
        if self.wake.is_set():
            return self.try_failure()
        try:
            result = self.results.get_nowait()
        except Empty:
            return self.try_failure()
        if result is _AUXILIARY_WAKE_SENTINEL:
            return self.try_failure()
        if self.wake.is_set() or (self.deadline is not None and result.completed_mono >= self.deadline):
            return self.try_failure()
        return result

    def exited(self) -> bool:
        return self.worker.done() or self.worker.proven_not_started()


def auxiliary_outer_wall_limits(agent: object) -> tuple[float, bool]:
    """计算停泊辅助调用的外层墙钟期限；流式由传输层控制空闲超时时返回 (0.0, False)。"""
    backend = getattr(agent, "backend", None)
    streaming = bool(backend is not None and getattr(backend, "stream_enabled", False))
    if streaming and bool(getattr(backend, "stream_timeout_is_idle", False)):
        return 0.0, False
    request_stub = SimpleNamespace(agent=agent)
    base = _auxiliary_base_request_timeout(request_stub)
    if base <= 0:
        return 0.0, False
    return _auxiliary_absolute_timeout(request_stub, streaming=streaming, first_event=None), True


def park_auxiliary_call_steps(
    model_call_id: str,
    fn: Callable[[], object],
    *,
    agent: object = None,
    timeout: float = 0.0,
    has_deadline: bool = False,
    on_abandon: Callable[[], None] | None = None,
):
    """将一次阻塞的辅助/摘要模型调用停泊到 MODEL_CALL_POOL，立即释放 gw-exec 执行工位。"""
    from ..conversation import background_shutdown
    from ..runtime_context import ThreadLocalAgentAttribute

    raise_if_cancelled()
    if is_interrupted() or is_parked_call_abandoned():
        raise InterruptedError("auxiliary model interrupted")

    descriptor = getattr(type(agent), "_current_run_params", None) if agent is not None else None
    run_params_descriptor = descriptor if isinstance(descriptor, ThreadLocalAgentAttribute) else None
    run_params = getattr(agent, "_current_run_params", None) if run_params_descriptor is not None else None
    results = _AuxiliaryResultQueue()
    wake = _AuxiliaryInterruptWake(results)
    abandoned = Event()

    def _mark_abandoned() -> None:
        abandoned.set()
        if on_abandon is not None:
            on_abandon()

    def _target() -> None:
        if run_params_descriptor is not None:
            _AUX_WORKER_LOCAL.cleanup = (run_params_descriptor, agent)
        try:
            with continuation_interrupt_scope(None), sqlite_connection_scope(enabled=False):
                if run_params is not None and run_params_descriptor is not None:
                    run_params_descriptor.__set__(agent, run_params)
                if abandoned.is_set() or is_interrupted():
                    raise InterruptedError("auxiliary model interrupted")
                token = _PARKED_CALL_GUARD.set(abandoned)
                try:
                    value = fn()
                finally:
                    _PARKED_CALL_GUARD.reset(token)
            outcome = _AuxiliaryOutcome(response=value)
        except BaseException as exc:
            outcome = _AuxiliaryOutcome(exc=exc)
        try:
            results.put(outcome)
        finally:
            del outcome

    worker = MODEL_CALL_POOL.prepare(_target, context=copy_context())

    def _interrupt_worker() -> None:
        _mark_abandoned()
        worker.interrupt()

    def _abort_from_token() -> None:
        wake.set()
        _interrupt_worker()

    token = current_cancellation_token()
    try:
        with (
            register_interrupt_wakeup(wake),
            register_interrupt_callback(_interrupt_worker),
            token.register_callback(_abort_from_token) if isinstance(token, CancellationToken) else nullcontext(),
        ):
            def start_worker() -> None:
                if is_interrupted() or abandoned.is_set():
                    _interrupt_worker()
                background_shutdown.start_background_model_work_item(worker)

            parked = _ParkedAuxiliaryModelCall(
                model_call_id=model_call_id,
                results=results,
                worker=worker,
                timeout=timeout,
                wake=wake,
                start_worker=start_worker,
                has_deadline=has_deadline,
                on_abandon=_mark_abandoned,
            )
            release_idle_scope_connections()
            result = yield parked
            if result.exc is not None:
                raise result.exc
            return result.response
    finally:
        try:
            worker.cancel_if_not_started()
        finally:
            wake.close_notification()
            results.close_consumer()


__all__ = [
    "AuxiliaryModelCallObservation",
    "AuxiliaryModelCallRequest",
    "auxiliary_outer_wall_limits",
    "auxiliary_response_shape",
    "generate_auxiliary_model_response",
    "is_parked_call_abandoned",
    "park_auxiliary_call_steps",
    "settle_standalone_model_usage",
]


def _probe_timeouts(backend) -> AuxiliaryTimeoutPlan:
    # HTTP 首事件在连接就绪后计时，墙钟必须另留建连时间和收尾余量。
    # 两个阶段各至多 30 秒；慢路给出最多两个建连窗口等首事件，小配置不缩短原 8 秒。
    connect = min(30.0, max(0.0, float(getattr(backend, "connect_timeout", 0) or 0)))
    read = float(getattr(backend, "request_timeout", 0) or 0)
    first = min(30.0, max(8.0, connect, min(read, 2 * connect)))
    return AuxiliaryTimeoutPlan(first_event_budget_seconds=first, total_deadline_seconds=connect + first + 2.0)


def probe_background_provider(agent, resolve, key):
    from ..backends.http import _fail_probe_call, _finish_probe_call, _start_probe_call
    from ..backends.provider_backoff import ProviderRetryScope, provider_attempt_scope
    from ..backends.provider_headers import ProbeAccountingScope
    from ..backends.reply_diagnostics import reported_token_counts
    from ..backends.request_scope import provider_request_budget
    from ..backends.response_completion import incomplete_response_fields
    from ..llm_scale.hot_path import global_llm_admission_slot
    from ..settings.model_scope import prepare_model_dependencies, provider_availability_key
    from .background_shutdown import check_background_admission, check_maintenance_admission

    check_background_admission()
    check_maintenance_admission()
    # A claim is not authority. Re-resolve the actual route (including revocation) in the worker.
    with provider_runtime_scope(agent, None), global_llm_admission_slot(wait_timeout=1):
        config = resolve()
        if provider_availability_key(agent, config) != key:
            return None
        dependencies = prepare_model_dependencies(agent, config)
        if dependencies is None:
            return None
        backend = dict(dependencies.values)["backend"]
        timeouts = _probe_timeouts(backend)
        prompt = "Reply OK."
        scope = ProbeAccountingScope(model_call_ledger(agent))
        call_id = _start_probe_call(scope, backend, prompt, purpose="probe:availability")
        try:
            with (provider_request_budget(timeouts.total_deadline_seconds),
                  provider_attempt_scope(ProviderRetryScope())):
                response = backend.generate(prompt, request_options=ProviderRequestOptions(
                    is_probe=True, max_output_tokens=16, total_deadline_seconds=timeouts.total_deadline_seconds,
                    first_event_timeout_seconds=timeouts.first_event_budget_seconds,
                ))
        except Exception as exc:
            _fail_probe_call(scope, call_id, exc)
            raise
        _finish_probe_call(scope, call_id, response)
        if (not isinstance(response, ModelResponse) or response.tool_use_blocks
                or response.truncated_tool_names or response.tool_protocol_violations):
            return False
        if not response.truncated:
            return response.runtime_status == "ok" and bool(response.text.strip())
        # A reasoning model can spend the entire tiny probe on hidden output. Only a native
        # length terminal with measured generation proves liveness. Never accept it as a turn.
        terminal = incomplete_response_fields(response.stop_reason)
        return (terminal.get("runtime_reason") == "MODEL_RESPONSE_TRUNCATED"
                and all(getattr(response, field) == value for field, value in terminal.items())
                and bool(reported_token_counts(response.usage)["output_tokens"]))
