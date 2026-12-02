

# LLM: execute_tool_loop 是主子共用的唯一入口；发现复用正式搜索/凭据投影，交付复核只消费原验证/写入信封，native IR、Compact 与收口权威不变。
# 取消响应实现归低层response_decision；本模块只保留原兼容委托，循环直接判断原action而不二次翻译。
# 模块用途: 装配采样、工具展示及校准；摘要降级沿同次观测重锚定本轮预检，增长15%才重试，不伪造提交或吞硬停。
from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, copy_context
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from threading import Event, Lock

from .. import model_request_selection
from ..assets.asset_metadata import normalize_member_of
from ..assets.mutation_ledger import AssetMutationLedger, evolution_receipt
from ..backends import ModelResponse, tool_ir
from ..backends.errors import (
    ProviderResponseError,
    is_empty_provider_response_error,
)
from ..capability import method_carry, package_selection_runtime, subagent_package_entries
from ..common.continuation import finish_immediate_steps
from ..concurrency.interrupt import is_interrupted
from ..contracts.gates.tool_guardrail import (
    consecutive_same_failure_count,
    failure_class_of_result,
)
from ..contracts.required_actions import settle_required_action
from ..conversation import (
    compact_calibration,
    compact_request_budget,
    goal_prompting,
    im_delegation,
    task_rejected_actions,
    technical_continuation,
    tool_discovery,
)
from ..conversation.compact_guard import raise_if_compact_interrupted
from ..conversation.compact_progress import (
    COMPACT_AUTHORITY_CONVERSATION,
    COMPACT_AUTHORITY_TURN_LOCAL,
    COMPACT_SOURCE_ACTIVE_TURN,
    COMPACT_SOURCE_TURN_LOCAL,
    CONVERSATION_COMPACT_PROGRESS_SCHEMA,
)
from ..conversation.input_tool_boundary import (
    input_wait_expression_failure,
    prepare_input_wait_reply,
    reconcile_input_wait_reply,
    record_input_wait,
)
from ..conversation.tool_context_window import window_tool_context_params
from ..conversation.tool_discovery import discovery_cache_pinned
from ..prompting_parts.builder import project_runtime_workspace_context
from ..prompting_parts.runtime_injection import (
    RUNTIME_DELIVERY_CONTRACT_SOURCE,
    RUNTIME_GOAL_SOURCE,
    RUNTIME_PUBLIC_RECEIPT_SOURCE,
    InjectionValue,
    RuntimeInjectionFragment,
    runtime_injection_texts,
)
from ..runtime_context import current_task_attributes
from ..runtime_db.operations import exec_lock_scope
from ..subagents import capability_updates
from ..subagents.services.session_progress import record_runtime_subagent_tool_progress
from ..subagents.tool_failure_ledger import (
    REPEATED_TOOL_AUTHORIZATION_FAILURE,
    archive_tool_call_facts,
    authorization_failure_streak,
)
from ..tooling import runtime_contracts, tool_search_state
from ..tooling.operation_verification import render_current_turn_execution_facts
from ..tooling.registry_workspace import effective_registry_cwd
from . import compact_request_recovery, tool_request_projection
from ._runtime_params import ToolLoopExecuteParams
from .delivery_contract_prompting import render_delivery_contract_section
from .model import context_estimate_cache, context_pressure, response_provenance, selection_refresh
from .native_tool_protocol import native_tool_use_active
from .readonly_stall_guard import is_readonly_stall_halt, record_readonly_stall
from .runner.stage_trace import (
    trace_runner_tool_call_started,
)
from .runtime import capability_refresh, context_compactor, turn_trigger
from .runtime.conversation_state import (
    conversation_runtime_state_section,
    record_conversation_compact_generation,
)
from .runtime.goal_accounting import account_goal_model_response, begin_goal_model_turn
from .runtime.guidance import (
    acknowledge_injected_turn_input,
    active_turn_input_has_unconfirmed_delivery,
    has_pending_turn_input,
    inject_pending_turn_input,
    refresh_runtime_direct_children_snapshot,
    restore_injected_turn_input_for_provider_retry,
)
from .runtime.live_archive import (
    archive_tool_call_if_enabled,
    update_runtime_fact_progress_if_enabled,
)
from .subagent import model_selection
from .subagent.attempt_guard import stale_subagent_attempt_message
from .tool_call_archive_record import archive_tool_call_record
from .tool_call_runtime import (
    ToolCallRuntimeRequest,
    execute_traced_tool_call,
)
from .tool_context import (
    decision_action_candidate,
    decision_delivery_quality,
    external_material_order,
    ptl_retry,
)
from .tool_context.call_reducer import render_tool_payload_for_live_prompt
from .tool_context.reducer import render_tool_result_for_live_prompt
from .tool_guard.call_guardrail import (
    clear_consecutive_failure_segment,
    record_tool_guard_observation,
    tool_guardrail_records,
)
from .tool_guard.call_guardrail_config import (
    hard_failure_halt_enabled as configured_hard_failure_halt_enabled,
)
from .tool_guard.call_guardrail_config import (
    hard_failure_halt_threshold as configured_hard_failure_halt_threshold,
)
from .tool_guard.call_guardrail_config import (
    repeated_failure_halt_threshold as configured_repeated_failure_halt_threshold,
)
from .tool_guard.identical_failure import (
    REPEATED_IDENTICAL_TOOL_FAILURE,
    identical_failure_closeout_text,
    identical_failure_limit_reached,
    next_identical_failure_streak,
)
from .tool_guard.loop_hints import (
    append_tool_failure_channel_hint,
    append_tool_guardrail_action_block_hint,
)
from .tool_ir_compact import (
    NativeCompactSummary,
    NativeCompactWindow,
    compact_native_ir_to_token_budget,
    reduce_native_compact_candidate,
)
from .tool_ir_history import record_tool_call_ir
from .tool_loop import background_public_receipt, reply_diagnostic, response_decision
from .tool_loop.closeout import generate_tool_loop_closeout, unknown_outcome_runtime_reason
from .tool_loop.completion import (
    ToolRoundCompletionRequest,
    completion_response_after_tool_round,
    queue_interim_reply_for_active_named_work,
    queue_interim_reply_for_tool_round_limit,
    queue_reply_for_audit_prepare,
    task_local_wait_response_for_open_subagents,
)
from .tool_loop.deferred_schema_reload import reload_schema_after_blind_call
from .tool_loop.model_turn import (
    ModelTurnRequest,
    request_model_response,
    request_model_response_steps,
    sample_and_accept_model_response,
    sample_and_accept_model_response_steps,
    supported_request_timings,
)
from .tool_loop.natural_user_reply import (
    discard_pending_natural_user_reply,
    finish_natural_user_reply,
    natural_user_reply_model_params,
    natural_user_reply_rejection_reason,
    pending_natural_user_reply,
    retry_natural_user_reply,
)
from .tool_loop.recovery import (
    append_long_content_recovery_context,
    without_tool_call_after_limit,
)
from .tool_loop.response_decision import (
    ToolLoopRepairCounters,
    ToolLoopResponseDecisionRequest,
    interrupted_conversation_response,
    tool_loop_response_decision,
)
from .tool_loop.round_execution import (
    ToolCallExecuteParams,
    ToolCallRecordParams,
    ToolRoundExecutionRequest,
    execute_tool_round,
    execute_tool_round_steps,
)
from .tool_model_generation import (
    ModelGenerateParams,
    generate_model_response,
    generate_model_response_steps,
)
from .tool_request_projection import tool_loop_prompt_request
from .tool_runtime_ledger import persist_tool_runtime_ledger, write_boundary_with_runtime_ledger

_LOGGER = logging.getLogger(__name__)

# 极高级别轮数保护(默认 5000):正常深度任务(整仓换语言复刻)几百轮远够,
# 5000 等效"不限制",但真失控死循环仍有最后硬顶,不会无限烧时间/成本——这是
# 取消 60 轮截停(2026-08-07)后的补位兜底:轮数不再拦可救任务,失控仍有终点。
# 显式配置 max_tool_rounds 或任务属性仍可覆盖(正数=限制,0=不限制)。
_DEFAULT_MAX_TOOL_ROUND_COUNT = 5000

_ORCHESTRATION_TOOLS = frozenset({
    "create_subagents",
})


# LLM: 冻结单步输入引用，不额外取得执行权限；由工具轮步进器传给原执行链。
# 类用途: 携带当前参数、轮数、动作及提示，避免散落位置参数。
@dataclass(frozen=True)
class _ToolStepRequest:
    params: ToolLoopExecuteParams
    tool_rounds: int
    action: object
    current_prompt: str


# LLM: 收口回复和"产出它的那次出站 prompt"必须一起流转——被丢弃过 prompt 的那条路径会让
#   主循环把上一轮的 prompt 与这一轮的回复配对（跨请求混配，usage/prompt_token 归属跟着错）。
#   归属面只允许传递，不许在这里做任何裁决。
# 类用途: 延迟工具调用收口的结果（轮数 + 回复 + 产出该回复的 prompt）。
@dataclass(frozen=True)
class _PendingDeferredToolDrainResult:
    tool_rounds: int
    final_response: ModelResponse | None = None
    final_prompt: str = ""


# LLM: 一次模型轮的具名结果；params 是实际产出这次 response 的循环参数（首请求选模采用、拒绝回退或原对象），
# 循环只能从这里显式换参数，不能靠回调或闭包暗改。
# 类用途: 交回模型轮的 prompt/response、停止与返工判定、修复计数以及后续应沿用的完整参数。
@dataclass(frozen=True)
class _ModelTurnOutcome:
    prompt: str
    response: ModelResponse | None
    should_stop: bool
    retry_after_provider_response: bool
    provider_response_repairs: int
    params: ToolLoopExecuteParams


# LLM: 唯一循环入口的具名结果；params 是循环结束时实际使用的完整参数，调用方据此收口证据、原生历史与续接。
# 类用途: 交回最终 prompt/response、工具轮数及循环最后使用的参数，替代无法表达参数的三元组。
@dataclass(frozen=True)
class ToolLoopRunResult:
    final_prompt: str
    final_response: ModelResponse | None
    tool_rounds: int
    params: ToolLoopExecuteParams


@dataclass
class MutationBook:
    """一次执行尝试独占的变更账，使用现有账本的有界状态格式。"""

    run_id: str
    attempt_id: str
    mutations: list[dict]
    registered: bool = False
    _registration_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)


@dataclass
class _MutationBookBinding:
    book: MutationBook | None


_active_mutation_book: ContextVar[_MutationBookBinding | None] = ContextVar("active_mutation_book", default=None)


@contextmanager
def mutation_book_scope(book: MutationBook):
    binding = _MutationBookBinding(book)
    token = _active_mutation_book.set(binding)
    try:
        yield
    finally:
        # 工作线程可能复制上下文，退出时同时释放这些副本里的账本引用。
        binding.book = None
        _active_mutation_book.reset(token)


def current_mutation_book(run_id: str, attempt_id: str) -> MutationBook | None:
    binding = _active_mutation_book.get()
    book = binding.book if binding is not None else None
    if book is not None and (book.run_id, book.attempt_id) == (run_id, attempt_id):
        return book
    return None


# LLM: This is one immutable candidate for reducing native history; binding and generation are
# point-in-time facts and four-part run/attempt/turn/call refs are frozen from actual IR calls before
# mutation. Discard the plan after commit or rollback; current request identity never replaces them.
# 计量校准及 prompt 同样只冻结一次，提交后不可重新取供应商观测改口径。
# 类用途: 固定运行中 Compact 的阈值、摘要、线程绑定和原始四元调用来源，供提交与回滚共用。
@dataclass(frozen=True)
class _NativeCompactPlan:
    policy: object
    binding: object | None
    trigger_tokens: int
    recovery_target_tokens: int
    target_tokens: int
    before_tokens: int
    before_call_ids: tuple[str, ...]
    before_tool_refs: tuple[dict[str, str], ...]
    semantic_summary: str
    progress_generation: int
    progress_operation_id: str
    progress_source_kind: str
    progress_commit_authority: str
    forced: bool
    # 服务端压缩记录（conversation/compact_remote）；None = 普通文字摘要。提交和 IR 替换都从这里取。
    provider_compaction: dict[str, object] | None = None
    calibration: object | None = None
    prompt: object = ""
    # 预先摘要覆盖的工具对四元身份；None = 同步摘要覆盖当前全部来源。非 None 时候选只回收这些工具对。
    covered_tool_identities: frozenset[tuple[str, str, str, str]] | None = None
    # 本次摘要调用的计量（_LiveCompactSummaryUse）；只进完成日志，不参与判定。
    summary_call: object | None = None


# LLM: 只在 _prepare_native_compact_plan 内经 ContextVar 交给 _summarize_live_compact，不改变任何函数签名；
#   source 为 synchronous / precomputed，covered 只在采用预先摘要时有值。数字只供完成日志。
# 类用途: 记下本次运行中 Compact 采用的摘要来源、覆盖范围及其调用计量。
@dataclass(slots=True)
class _LiveCompactSummaryUse:
    forced: bool = False
    source: str = ""
    covered: frozenset[tuple[str, str, str, str]] | None = None
    stats: object | None = None
    wall_ms: int = 0
    wait_ms: int = 0

    # 函数用途: 投影成完成日志里的纯数字/类型字段。
    def fields(self) -> dict[str, object]:
        as_fields = getattr(self.stats, "as_fields", None)
        return {
            "summary_source": self.source,
            "summary_wall_ms": self.wall_ms,
            "summary_wait_ms": self.wait_ms,
            "covered_pairs": len(self.covered) if self.covered is not None else None,
            **(as_fields() if callable(as_fields) else {}),
        }


_LIVE_COMPACT_SUMMARY_USE: ContextVar[_LiveCompactSummaryUse | None] = ContextVar(
    "live_compact_summary_use", default=None,
)


# LLM: 仅承载一次已赢得原线程 CAS 的提交事实；调用方在提交后阶段用它刷新同范围视图与投影，
# 此阶段的异常只能上抛，不能回滚已被 canonical 提交替换的 IR 或计为 Compact 失败。
# 类用途: 交回提交代次、提交后的线程和被替代的精确来源，供运行中视图刷新复用。
@dataclass(frozen=True)
class _NativeCompactCommit:
    generation: int
    thread: object
    source_refs: tuple[dict[str, str], ...]


# LLM: 工具轮上限只在 AgentConfig.max_tool_rounds（空 = _DEFAULT_MAX_TOOL_ROUND_COUNT）；守卫文件里的副本在有 AgentConfig
#   时从来读不到，已删除。任务属性 max_tool_rounds 可单任务覆盖；正数 = 上限，0 = 不限制。只读。
# 函数用途: 算出本次工具循环最多跑多少个工具轮。
def _effective_max_tool_rounds(agent, params: ToolLoopExecuteParams) -> int:
    effective = getattr(getattr(agent, "config", None), "max_tool_rounds", None)
    attrs_to_check = params.task_attributes or current_task_attributes(agent)
    if attrs_to_check and "max_tool_rounds" in attrs_to_check:
        effective = attrs_to_check["max_tool_rounds"]
    # LLM: 极高级别轮数保护(默认 5000)——正常深度任务几百轮远够,5000 只拦
    # 真失控死循环;普通可恢复工具失败只返给模型修正,不再由宿主结束 turn。
    # 防失控另有 action 级重复调用门、unknown_command_budget 与 compact 防抖。
    # 显式正数仍可限制,显式 0 不限制,任务属性可单任务覆盖。
    if effective is None:
        return _DEFAULT_MAX_TOOL_ROUND_COUNT
    try:
        effective = int(effective)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_TOOL_ROUND_COUNT
    if effective <= 0:
        return 0
    return effective


def _empty_model_response_shape(exc: Exception) -> str:
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        shape = details.get("response_shape")
        if shape in ("visible_text", "complete_tool_block", "reasoning_only", "empty_final", "stream_incomplete"):
            return shape
    if is_empty_provider_response_error(exc):
        return "empty_final"
    return ""


# 只消费供应商终态和本轮展示事实；已完成工具沿原一次纠正，绝不重放。
def _should_retry_empty_model_response(
    params: ToolLoopExecuteParams,
    exc: Exception,
    provider_response_repairs: int,
) -> bool:
    if (provider_response_repairs >= 1 or not is_empty_provider_response_error(exc)
            or _empty_model_response_shape(exc) != "empty_final" or _native_compact_interrupted(params)):
        return False
    state = getattr(params, "live_archive_state", None)
    return bool(params.executed_tools) or not (isinstance(state, dict) and state.get("_model_output_displayed"))


# LLM: 空响应且有待处理输入时，先丢旧自然回复再沿原邮箱注入本轮，不另开模型调用。
# 函数用途: 让新会话输入替代不可用的旧响应。
def _pending_turn_input_supersedes_unusable_response(
    agent: object,
    params: ToolLoopExecuteParams,
    exc: Exception,
) -> bool:
    """Keep a 会话运行时 steer in the same turn when the stale call has no usable result."""
    unusable = is_empty_provider_response_error(exc) and _empty_model_response_shape(exc) == 'empty_final'
    if not unusable or not has_pending_turn_input(agent, params):
        return False
    discard_pending_natural_user_reply(params)
    # Move the durable mailbox item into this turn before retrying. Prompt
    # assembly reserves it; the explicit pre-provider edge records submission,
    # so an ambiguous crash is observable but never replayed into another call.
    return inject_pending_turn_input(agent, params)


_FIRST_TURN_EMPTY_CONTEXT = (
    "[tool-system]\n上一轮模型接口返回了空文本。请根据本轮原始用户消息继续，先给出可见答复，"
    "如确实需要工具，请提交完整的工具调用。\n[/tool-system]"
)


def _empty_attempt_facts(exc: ProviderResponseError) -> dict[str, object]:
    details = exc.details if isinstance(exc.details, dict) else {}
    return {
        "error_code": exc.error_code,
        "response_shape": _empty_model_response_shape(exc),
        "text_chars": details.get("text_chars") if type(details.get("text_chars")) is int else None,
        "tool_use_count": details.get("tool_use_count") if type(details.get("tool_use_count")) is int else None,
        "stream_end_frame": details.get("stream_end_frame") if type(details.get("stream_end_frame")) is bool else None,
    }


def _clear_first_turn_empty_repair(params):
    state = getattr(params, "live_archive_state", None)
    repair = state.pop("_first_turn_empty_repair", None) if isinstance(state, dict) else None
    if repair is not None and _FIRST_TURN_EMPTY_CONTEXT in params.tool_context:
        # 纠正提示仅对原输入有意义，输入替换或收口后移除。
        params.tool_context.remove(_FIRST_TURN_EMPTY_CONTEXT)
    return repair


# LLM: 仅生成提示文本，引用最近已执行工具，不重跑工具或把调用尝试当成成功。
# 函数用途: 提醒模型复用已完成结果后继续处理空响应。
def _empty_model_response_retry_context(params: ToolLoopExecuteParams) -> str:
    if not params.executed_tools:
        return _FIRST_TURN_EMPTY_CONTEXT
    tools = ", ".join(str(item) for item in params.executed_tools[-6:])
    return "\n".join(
        [
            "[tool-system]",
            "上一轮模型接口返回了空文本；真实工具调用和工具结果已经保留在上方 tool-record/tool-output-record 中。",
            f"recent_executed_tools: {tools}",
            "请基于这些已完成结果继续：任务未完成就调用下一步工具，任务已完成才给最终回答。不要从头重复读取同一批材料。",
        ]
    )


# LLM: Every text/native tool round passes the shared context window before provider preflight;
# only a full-recovery request host that owns this Compact moment may defer the native fit, so the
# same source is not summarized/CAS-committed twice before capture. Do not bypass it otherwise.
#   注入返回 True 也可能只有 lookup 告警；须确认已无使响应失效的待处理输入，才重置原连续作废计数。
# 函数用途: 分开计量前置输入/孩子刷新与纯组装，再沿统一Compact配置压住可见上下文。
def build_tool_loop_prompt(agent, params: ToolLoopExecuteParams) -> str:
    preparation_started = time.monotonic()
    # 子代理状态是当前运行事实，不属于可被 compact 摘要冻结的历史。每次 provider 安全点
    # 原位刷新一个稳定的小尾巴；状态没变时字节不变，保留前缀缓存命中。
    refresh_runtime_direct_children_snapshot(agent, params)
    supervision_ms = (time.monotonic() - preparation_started) * 1000
    if params.consume_pending_turn_input:
        if inject_pending_turn_input(agent, params) and not _pending_turn_input_invalidates_response(agent, params):
            _reset_pending_turn_input_invalidations(params)
    assembly_started = time.monotonic()
    window_tool_context_params(agent, params)
    prompt = _render_tool_loop_prompt(agent, params)
    # native 下文本 tool_context 不发往 provider（IR messages 才发）。真正决定整个请求
    # 大小的是 prompt + tools schema + 完整 IR；按这份统一 token 口径整对回收旧往返，
    # 避免大 edit/write 参数被字符近似漏算后触发同 turn 重启。

    if not model_request_selection.request_owns_compact(agent, params):
        _fit_native_ir_to_shared_budget(agent, params, prompt)

    memo = context_estimate_cache.estimate_memo_for(params)
    if memo is not None:
        memo.remember_prompt_timings({"started_at": preparation_started,
            "assembly_ms": (time.monotonic() - assembly_started) * 1000,
            "pre_call_housekeeping_ms": (assembly_started - preparation_started) * 1000,
            "supervision_sweep_ms": supervision_ms})
    return prompt


def _dedup_native_recommendations_section(agent: object, params: ToolLoopExecuteParams, request: object):
    tools_sec = getattr(request, "tools", None)
    if tools_sec is None or not getattr(tools_sec, "native_tool_use", False):
        return request
    text = str(getattr(tools_sec, "tool_recommendations_section", "") or "")
    if not text.startswith("# Recommended Tools\n"):
        return request

    if turn_trigger.turn_trigger_recommendation(getattr(params, "turn_trigger", None)) is not None:
        return request
    registry = getattr(agent, "tools", None)
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    if registry is None or snapshot is None or not hasattr(registry, "model_visible_specs"):
        return request
    active_names = {
        spec.name
        for spec in registry.model_visible_specs(
            allowed_tools=getattr(params, "allowed_tools", None),
            loaded_tool_names=tool_search_state.ordered_loop_loaded_tool_names(params),
            runtime_snapshot=snapshot,
        )
    }
    if not active_names:
        return request
    head, sep, tail = text.partition("\n\n# ")
    tail_section = ("# " + tail) if sep else ""
    body = head[len("# Recommended Tools\n") :]
    kept_blocks: list[str] = []
    had_bullet = False
    for block in body.split("\n\n"):
        stripped = block.strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and "：" in stripped:
            had_bullet = True
            tool_name = stripped[2:].split("：", 1)[0].strip()
            if tool_name in active_names:
                continue
        kept_blocks.append(block)
    if not had_bullet:
        return request
    rebuilt_head = ("# Recommended Tools\n" + "\n\n".join(kept_blocks)) if kept_blocks else ""
    updated = "\n\n".join(part for part in (rebuilt_head, tail_section) if part)
    if updated == text:
        return request
    return replace(request, tools=replace(tools_sec, tool_recommendations_section=updated))


# LLM: 保持 Goal/workspace/execution facts 原准备顺序；在用身份已随 ToolLoopExecuteParams 冻结，不能在渲染时替换执行参数，
#   否则 Compact 的原参数身份核对会失败。宿主与 child 只冻结同一次 gather，纯预览不改变 Goal 修订号；联测 method_gateway。
# 函数用途: 读取宿主事实并透传逐 run 冻结的方法名单，原名卡与纯请求投影共用布局。
def _render_tool_loop_prompt(agent, params: ToolLoopExecuteParams) -> str:
    request = tool_loop_prompt_request(
        params,
        runtime_injections=_runtime_injections_with_delivery_contract(params, agent=agent),
        workspace_context=_runtime_workspace_context(agent, params),
        execution_facts=(
            render_current_turn_execution_facts(agent, params.archive_tool_calls)
            if params.tool_catalog_section else ""
        ),
        clock_context=params.clock_context_snapshot,
    )
    request = _dedup_native_recommendations_section(agent, params, request)

    return model_request_selection.render_selected_request(agent, params, request)


# LLM: Workspace Context must mirror the same cwd used by ToolRegistry.  For
# conversations, task_root/output/work are private runtime storage and are
# intentionally omitted so the model cannot mistake them for the project cwd.
# 函数用途: 向模型展示本轮真实工具目录；会话模式只展示用户目录和可见写根。
def _runtime_workspace_context(agent: object, params: ToolLoopExecuteParams) -> str | None:
    """Expose the exact live Tool Gateway cwd without creating another cwd store."""

    snapshot = str(params.workspace_context_snapshot or "")
    boundary = write_boundary_with_runtime_ledger(agent, params)
    boundary = boundary if isinstance(boundary, dict) else {}
    task_root = str(boundary.get("task_root") or "").strip()
    if task_root:
        cwd = _runtime_effective_cwd(agent, boundary)
        conversation_cwd = _conversation_uses_user_cwd(params)
        return project_runtime_workspace_context(
            snapshot,
            effective_cwd=str(cwd),
            allowed_write_roots=(
                _conversation_visible_write_roots(boundary, task_root)
                if conversation_cwd
                else _string_sequence(boundary.get("allowed_write_roots"))
            ),
            task_output_dir=(
                "" if conversation_cwd else str(boundary.get("task_output_dir") or "").strip()
            ),
            task_work_dir=(
                "" if conversation_cwd else str(boundary.get("task_work_dir") or "").strip()
            ),
        )
    execution_cwd = str(boundary.get("execution_cwd") or "").strip()
    if execution_cwd:
        cwd = _runtime_effective_cwd(agent, boundary)
        return project_runtime_workspace_context(
            snapshot,
            effective_cwd=str(cwd),
            allowed_write_roots=_string_sequence(boundary.get("allowed_write_roots")),
        )
    return project_runtime_workspace_context(snapshot) or None


# LLM: Prompt projection and ToolRegistry share this exact cwd selector. The process root is only
# a fallback when the host-authored turn boundary has no execution_cwd.
# 函数用途: 按本轮写边界计算模型和工具共同使用的真实当前目录。
def _runtime_effective_cwd(agent: object, boundary: dict[str, object]) -> Path:
    registry = getattr(agent, "tools", None)
    workspace_root = getattr(registry, "workspace_root", None)
    if workspace_root is None:
        workspace_root = getattr(agent, "effective_workspace_root", getattr(agent, "root", "."))
    return effective_registry_cwd(Path(workspace_root), boundary)


# LLM: cli_run has a transcript for evidence but remains a standalone delivery
# run.  Every other thread-bound run inherits the user/project cwd across
# foreground and background turns.
# 函数用途: 区分会话 cwd 与一次性任务交付目录。
def _conversation_uses_user_cwd(params: object) -> bool:
    source = str(getattr(params, "source", "") or "").strip().lower()
    if source == "cli_run":
        return False
    if source == "gateway":
        return True
    attrs = getattr(params, "task_attributes", None)
    return bool(
        isinstance(attrs, dict)
        and str(attrs.get("conversation_thread_id") or "").strip()
    )


# LLM: Hidden task storage may remain writable for host bookkeeping but should
# not be advertised as a user project root.  Keep external/user roots, including
# an ancestor cwd such as /root, and remove only task_root and its descendants.
# 函数用途: 从会话提示的写入目录中隐藏内部台账目录，保留真正的用户工作区授权。
def _conversation_visible_write_roots(
    boundary: dict[str, object],
    task_root: str,
) -> list[str]:
    try:
        internal = Path(task_root).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return []
    visible: list[str] = []
    for raw in _string_sequence(boundary.get("allowed_write_roots")):
        try:
            candidate = Path(raw).expanduser().resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if candidate == internal or candidate.is_relative_to(internal):
            continue
        text = str(candidate)
        if text not in visible:
            visible.append(text)
    return visible


# LLM: 仅接受既有序列类型并规范化非空字符串，不消费任意对象迭代器或改变原值。
# 函数用途: 提取可见名称列表。
def _string_sequence(value: object) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


# LLM: 正常Compact保留checkpoint/CAS合同，仅准备阶段软失败可降级；失败压力增长15%才再尝试。
# 取消检查先于重试，提交后错误不进入此捕获边界；同次冻结校准透传至局部接受和下一跳预检。
# 函数用途: 按完整校准压力决定续跑或增长重试；把同次冻结校准交给局部接受门，硬停和提交后异常仍传播。
def _fit_native_ir_to_shared_budget(
    agent: object,
    params: ToolLoopExecuteParams,
    prompt: object,
    *,
    force: bool = False,
) -> int:
    """用统一 compact 策略把 native 完整请求收敛到健康的近期尾部。

    会话运行时 依据 provider 可见的完整历史计数，并在 mid-turn compact 后保留一个较小近期
    尾部；长期助手 同样按模型窗口限制单次工具结果。这里复用现有
    ``model_visible_context_tokens``、``RuntimeCompactPolicy.recent_tail_tokens`` 与
    ``compact_semantic_summary``：不新增会话或第二阈值，只在同一 IR 内同时修正完整
    token 计量和被回收旧段的语义续接。
    """
    if not native_tool_use_active(params):
        return 0

    calibration = context_pressure.compact_request_calibration_for_request(agent, params, prompt)

    # LLM: 闭包绑定本次校准及参数，仅测量当前模型可见上下文，不提交模型请求。
    # 函数用途: 给压缩策略提供本次校准后的token估值。
    def estimator() -> int:
        raw = context_pressure.model_visible_context_snapshot(agent, params, prompt).raw_estimated_tokens
        return compact_calibration.calibrated_compact_request_tokens(raw, calibration)

    raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
    if params.compact_degradation_latched:
        baseline = params.compact_degraded_baseline_tokens
        # 用整数上取整守住精确15%边界；没有可靠基线时不解锁付费调用。
        current = estimator()
        if baseline <= 0 or current < (baseline * 115 + 99) // 100:
            if params.live_archive_state.get("compact_lossless_continuation") is not True:
                return _continue_after_compact_failure(agent, params, estimator, reason=params.compact_degradation_reason,
                                                       force=force, fresh_failure=False, calibration=calibration, prompt=prompt)
            if not force and compact_request_recovery.complete_request_fits(agent, params, current, _native_compact_policy(agent, params).context_window_tokens):
                return 0
        params.live_archive_state.pop("compact_lossless_continuation", None)
        object.__setattr__(params, "compact_degradation_latched", False)
        object.__setattr__(params, "compact_degraded_baseline_tokens", 0)
    try:
        plan = _prepare_native_compact_plan(
            agent, params, prompt, estimator=estimator, force=force,
        )
    except compact_request_budget.CompactAttemptExhausted as exc:
        # 供应商已经明确拒绝原请求时，估算不能签发相同请求的重发资格。
        if force or params.compact_degradation_stubs:
            raise
        current = estimator()
        if not compact_request_recovery.complete_request_fits(agent, params, current, _native_compact_policy(agent, params).context_window_tokens):
            raise
        raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
        compact_request_recovery.record_lossless_compact_continuation(params, current, exc)
        return 0
    except Exception as exc:
        from ..conversation.compact_guard import compact_failure_is_degradable

        allowed, reason = compact_failure_is_degradable(exc)
        if not allowed:
            raise
        return _continue_after_compact_failure(agent, params, estimator, reason=reason, force=force,
                                              calibration=calibration, prompt=prompt)
    if plan is None:
        return 0
    plan = replace(plan, calibration=calibration, prompt=prompt)
    dropped = _apply_native_compact_plan(agent, params, estimator, plan)
    if dropped or getattr(plan, "covered_tool_identities", None) is None:
        return dropped
    # 预先摘要候选只回收覆盖范围内的工具对，仍未降到触发线以下时已恢复原 IR；此时预先摘要已取出，
    # 再进一次本入口即按原同步路径完整摘要（至多一次）。
    _LOGGER.info("live compact precomputed candidate discarded", extra={"compact_live_precompute": {
        "event": "discarded",
        "reason": "above_trigger",
        "thread_id": str(plan.binding.thread.thread_id) if plan.binding is not None else "",
        "request_id": str(params.request_id or ""),
        "covered_pairs": len(plan.covered_tool_identities),
    }})
    return _fit_native_ir_to_shared_budget(agent, params, prompt, force=force)


# LLM: 仅在提交前软失败或同轮锁存调用；estimator计量完整校准请求。新失败才更新失败压力，
# 旧锁存不重复Level1裁剪；接受后沿同次冻结校准重锚定本轮内存观测，供下一跳预检复用。
# 不写模型/Store/pin，不改变全局缩减观测失效规则；native与共享恢复调用方须传同次校准和prompt。
# 函数用途: 局部折叠后同步本轮计量基线；旧锁存不重复裁剪或移动失败压力基线。
def _continue_after_compact_failure(agent, params, estimator, *, reason: str, force: bool, fresh_failure: bool = True,
                                  calibration=None, prompt: object = "", input_ceiling_tokens: int | None = None) -> int:
    from ..conversation.compact_calibration import calibrated_compact_request_tokens
    from ..conversation.compact_guard import ConversationCompactError
    from .model.context_pressure import (
        model_request_input_ceiling,
        model_visible_context_snapshot,
        rebase_provider_context_observation,
    )
    from .tool_ir_compact import stub_old_native_tool_results
    from .tool_request_projection import text_request_capacity_known

    raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
    if not text_request_capacity_known(params):
        raise ConversationCompactError("降级请求的完整容量未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    policy = _native_compact_policy(agent, params)
    ceiling = model_request_input_ceiling(agent, policy.context_window_tokens)
    if reason == "COMPACT_CANDIDATE_TOO_LARGE":
        # 后续同回合的锁存续跑也守原用户门；不能首轮收敛后又退回较宽物理线。
        ceiling = min(ceiling, policy.trigger_tokens)
    if input_ceiling_tokens is not None:
        ceiling = min(ceiling, input_ceiling_tokens)
    if ceiling <= 0:
        raise ConversationCompactError("模型输入容量未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    before = estimator()
    level, trimmed = 1, 0
    if force or before > int(ceiling * 0.92):
        level = 2
        trimmed = stub_old_native_tool_results(params, target_tokens=int(ceiling * 0.85), estimate_tokens=estimator, require_progress=force)
        if force and not trimmed:
            raise ConversationCompactError("强制降级没有可缩小的旧工具结果，不能重发相同超限请求", code="COMPACT_BUDGET_EXCEEDED")
    elif fresh_failure and before > policy.trigger_tokens:
        # Level1仅在一次新摘要失败后尝试一个真正变小的旧结果；没有可缩项仍可按92%安全线续跑。
        trimmed = stub_old_native_tool_results(params, target_tokens=int(ceiling * 0.92),
                                               estimate_tokens=estimator, require_progress=True)
    raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
    if calibration is not None:
        snapshot = model_visible_context_snapshot(agent, params, prompt)
        rebase_provider_context_observation(
            params, calibration=calibration, raw_estimated_tokens=snapshot.raw_estimated_tokens,
            calibrated_tokens=calibrated_compact_request_tokens(snapshot.raw_estimated_tokens, calibration),
            context_surface_fingerprint=snapshot.context_surface_fingerprint,
        )
    already_latched = params.compact_degradation_latched
    if fresh_failure or not already_latched or params.compact_degraded_baseline_tokens <= 0:
        object.__setattr__(params, "compact_degraded_baseline_tokens", before)
    object.__setattr__(params, "compact_degradation_latched", True)
    object.__setattr__(params, "compact_degradation_reason", reason)
    if fresh_failure or not already_latched or trimmed:
        _LOGGER.warning("compact summary degraded; active turn continues", extra={
            "compact_degraded": True,
            "compact_fallback_level": "local_trim" if level == 1 else "stub_collapse",
            "compact_degraded_level": level, "reason": reason,
            "compact_authority": COMPACT_AUTHORITY_TURN_LOCAL, "original_reason_code": reason,
            "commit_authority": COMPACT_AUTHORITY_TURN_LOCAL,
            "before_tokens": before, "after_tokens": estimator(), "trimmed_results": trimmed,
        })
    return trimmed


# LLM: Policy resolution stays identical for preflight and provider-overflow entrypoints.
# 函数用途: 依据本回合 save/context scope 生成唯一运行中 Compact 策略。
def _native_compact_policy(agent: object, params: ToolLoopExecuteParams) -> object:

    save = params.save
    if save is None:
        save = bool(getattr(getattr(agent, "config", None), "auto_save_memory", True))
    return context_compactor.runtime_compact_policy(
        agent,
        save=bool(save),
        context_scope=str(params.context_scope or "default"),
        task_attributes=params.task_attributes,
    )


# LLM: 规划先检查停止及完整内容可计量性；未知媒体不摘要、不改IR、不推进代次。摘要调用前冻结 IR 原始四元来源，
# 来源歧义以typed Compact错误拒绝，不能用当前请求身份补齐；本入口不改 IR 或推进代次。
# 函数用途: 确认可用文本计量后算清触发线、健康尾部和线程绑定，并保存压缩前逐调用身份及完整替代摘要。
def _prepare_native_compact_plan(
    agent: object,
    params: ToolLoopExecuteParams,
    prompt: str,
    *,
    estimator: Callable[[], int],
    force: bool,
) -> _NativeCompactPlan | None:

    raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
    if not tool_request_projection.text_request_capacity_known(params):
        return None
    policy = _native_compact_policy(agent, params)
    limit = int(
        policy.trigger_tokens
        if policy.allow_persistent_apply
        else policy.context_window_tokens
    )
    before_tokens = estimator()
    before_call_ids = _native_tool_call_ids(params)
    if limit <= 0 or len(before_call_ids) <= 1:
        return None
    if before_tokens < limit and not force:
        _maybe_start_live_compact_flight(agent, params, prompt, policy, before_tokens=before_tokens, limit=limit)
        return None
    base_tokens = _native_compact_floor_tokens(agent, params, prompt)
    recent_tail_tokens = max(1, int(policy.recent_tail_tokens or 0))
    recovery_target = (
        max(1, int(policy.recovery_target_tokens or 0))
        if limit == int(policy.trigger_tokens or 0)
        else max(1, limit - recent_tail_tokens)
    )
    # 不可削减容量耗尽守卫：若线程/表面/参数与上次失败/不可达签名完全一致，直接走降级而不重烧摘要模型。
    _pre_binding = None
    if bool(getattr(policy, "allow_persistent_apply", False)):
        from ..conversation.authority import conversation_transcript_is_authoritative
        from ..conversation.compact_tool_admission import read_compact_capacity_exhaustion
        from ..conversation.live_tool_compact import resolve_live_tool_compact_binding

        if conversation_transcript_is_authoritative(params.task_attributes):
            _pre_binding = resolve_live_tool_compact_binding(
                agent, task_attributes=params.task_attributes, policy=policy, compact_context=params.compact_context,
            )
    _stored_exhaustion = (
        read_compact_capacity_exhaustion(_pre_binding.thread)
        if _pre_binding is not None
        else (
            params.live_archive_state.get("_native_compact_exhaustion")
            if isinstance(params.live_archive_state, dict) else None
        )
    )
    if isinstance(_stored_exhaustion, dict) and _stored_exhaustion.get("signature"):
        _live_sig = _native_capacity_signature(
            agent,
            params,
            policy=policy,
            thread=_pre_binding.thread if _pre_binding is not None else None,
            prompt=prompt,
            trigger_tokens=limit,
            recovery_target_tokens=recovery_target,
            disposition=str(_stored_exhaustion.get("disposition") or ""),
        )
        if _live_sig == _stored_exhaustion.get("signature"):
            if _stored_exhaustion.get("disposition") == "over_ceiling" or before_tokens >= limit:
                from ..conversation.compact_guard import ConversationCompactError

                raise ConversationCompactError(
                    "native compact exhausted irreducible capacity floor",
                    code="COMPACT_CANDIDATE_TOO_LARGE",
                )
            return None
    # 已完成会话前缀若已经吃掉恢复目标，删当前 turn 的工具往返也无法留出一段完整
    # 近期工作空间。交给 Gateway 的 transcript Compact 替换旧历史，不先烧 live
    # summary 再提交一个下一轮必然重压的薄 generation。
    if base_tokens >= recovery_target:
        return None
    before_tool_refs = _native_tool_refs(params)
    target = min(recovery_target, base_tokens + recent_tail_tokens)
    provider_outcome: list[dict[str, object]] = []
    summary_use = _LiveCompactSummaryUse(forced=bool(force))
    summary_use_token = _LIVE_COMPACT_SUMMARY_USE.set(summary_use)
    try:
        (
            binding,
            summary,
            progress_generation,
            progress_operation_id,
            progress_source_kind,
            progress_commit_authority,
        ) = _live_compact_binding_and_summary(
            agent,
            params,
            policy,
            provider_prompt=prompt,
            before_tokens=before_tokens,
            trigger_tokens=limit,
            source_messages=len(before_call_ids) * 2,
            provider_outcome=provider_outcome,
        )
    finally:
        _LIVE_COMPACT_SUMMARY_USE.reset(summary_use_token)
    return _NativeCompactPlan(
        policy=policy,
        binding=binding,
        trigger_tokens=limit,
        recovery_target_tokens=recovery_target,
        target_tokens=target,
        before_tokens=before_tokens,
        before_call_ids=before_call_ids,
        before_tool_refs=before_tool_refs,
        semantic_summary=summary,
        progress_generation=progress_generation,
        progress_operation_id=progress_operation_id,
        progress_source_kind=progress_source_kind,
        progress_commit_authority=progress_commit_authority,
        provider_compaction=provider_outcome[-1] if provider_outcome else None,
        forced=force,
        covered_tool_identities=summary_use.covered,
        summary_call=summary_use if summary_use.source else None,
    )


# LLM: Eligibility must estimate the same structural deletion later applied to the real IR. An
# empty history would discard UserTurn, each source's newest RuntimeFactsTurn and carried summaries.
# Stale runtime facts in the summarized tool prefix are removable under the shared structural rule,
# unlike those protected items. The probe owns copied
# containers and never records a window, mutates the active turn, or advances Compact generation.
# 函数用途: 在副本上删尽真正可被摘要覆盖的工具轮，算出运行中 Compact 实际能达到的最低上下文水位。
def _native_compact_floor_tokens(
    agent: object,
    params: ToolLoopExecuteParams,
    prompt: object,
) -> int:
    from .model.context_pressure import model_visible_context_tokens

    probe_params = replace(
        params,
        tool_ir_history=list(params.tool_ir_history),
        tool_context=list(params.tool_context),
    )

    # LLM: 只测量隔离probe参数，不改变当前IR或真实运行内工具历史。
    # 函数用途: 评估工具退休候选的模型可见上下文大小。
    def estimator() -> int:
        return model_visible_context_tokens(agent, probe_params, prompt)

    compact_native_ir_to_token_budget(
        probe_params,
        max_tokens=1,
        token_estimator=estimator,
        preserve_newest_pair=False,
        drop_completed_tool_turns=True,
    )
    return estimator()


# LLM: An authoritative turn binds the applied scope/view to its exact thread before summary
# generation and rechecks stop before classifying an empty result; only real empty summaries
# consume the shared circuit.
#   摘要内部最后一次检查之后的取消也以原operation撤销，不能漏终态或误记失败。
# 函数用途: 按本次摘要范围绑定代理线程并可中断地生成完整摘要，真实失败时才记录统一熔断事实。
def _live_compact_binding_and_summary(
    agent: object,
    params: ToolLoopExecuteParams,
    policy: object,
    *,
    provider_prompt: str,
    before_tokens: int,
    trigger_tokens: int,
    source_messages: int,
    provider_outcome: list[dict[str, object]] | None = None,
) -> tuple[object | None, str, int, str, str, str]:
    from ..conversation.live_tool_compact import (
        record_live_tool_compact_failure,
        resolve_live_tool_compact_binding,
    )

    binding = resolve_live_tool_compact_binding(
        agent,
        task_attributes=params.task_attributes,
        policy=policy,
        compact_context=params.compact_context,
    )
    progress_generation = _native_compact_progress_generation(params, binding)
    progress_operation_id = f"live-tool:{uuid.uuid4().hex}"
    if binding is None:
        progress_source_kind = COMPACT_SOURCE_TURN_LOCAL
        progress_commit_authority = COMPACT_AUTHORITY_TURN_LOCAL
    else:
        progress_source_kind = COMPACT_SOURCE_ACTIVE_TURN
        progress_commit_authority = COMPACT_AUTHORITY_CONVERSATION
    progress = {
        "generation": progress_generation,
        "operation_id": progress_operation_id,
        "source_kind": progress_source_kind,
        "commit_authority": progress_commit_authority,
        "before_tokens": before_tokens,
        "trigger_tokens": trigger_tokens,
        "source_messages": source_messages,
    }
    _emit_native_compact_progress(
        params,
        phase="started",
        stage="preparing",
        percent=5,
        **progress,
    )
    _emit_native_compact_progress(
        params,
        phase="progress",
        stage="summarizing",
        percent=20,
        **progress,
    )
    summary = _summarize_live_compact(
        agent,
        params,
        binding,
        progress,
        provider_prompt=provider_prompt,
        provider_outcome=provider_outcome,
    )
    try:
        raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
    except InterruptedError:
        _emit_native_compact_progress(params, phase="superseded", stage="candidate_discarded", percent=0, **progress)
        raise
    if binding is None or summary:
        return (
            binding,
            summary,
            progress_generation,
            progress_operation_id,
            progress_source_kind,
            progress_commit_authority,
        )
    from ..conversation.compact_guard import ConversationCompactError

    error = ConversationCompactError(
        "live tool compact backend returned an empty summary",
        code="COMPACT_EMPTY_SUMMARY",
    )
    record_live_tool_compact_failure(binding, error)
    _emit_native_compact_progress(
        params,
        phase="failed",
        stage="failed",
        percent=0,
        error_code=error.code,
        **progress,
    )
    raise error


# LLM: 上一代摘要优先取本次适用视图（和来源隐藏、检查点基础同一个视图），没有视图时取绑定线程的摘要，都没有为空串。
# 函数用途: 取 live 压缩要续接的上一代摘要文本。
def _live_compact_previous_summary(params: ToolLoopExecuteParams, binding: object | None) -> str:
    if params.compact_context is not None:
        return params.compact_context.view.summary
    return binding.thread.summary if binding is not None else ""


# LLM: The slow summary call checks both cancellation sources before and after provider I/O and
# uses the applied view as its semantic base when present, matching source hiding and checkpoint
# base. Interruption closes the block neutrally; only real failure enters the live Compact circuit.
# 函数用途: 按本次适用摘要可中断地调用 Compact 摘要模型，并把停止和真实失败投影成不同终态。
def _summarize_live_compact(
    agent: object,
    params: ToolLoopExecuteParams,
    binding: object | None,
    progress: dict[str, object],
    *,
    provider_prompt: str,
    provider_outcome: list[dict[str, object]] | None = None,
) -> str:
    from ..conversation.compact_guard import compact_exception_code
    from ..conversation.live_tool_compact import record_live_tool_compact_failure

    interrupt_check = partial(_native_compact_interrupted, params)
    try:
        raise_if_compact_interrupted(interrupt_check)
        if binding is None:
            from ._finalization_service import _request_memory_curator

            _request_memory_curator(agent, "pre_compact")
        previous_summary = _live_compact_previous_summary(params, binding)
        summary = _precomputed_live_compact_summary(agent, params, binding, previous_summary, provider_outcome)
        if not summary:
            summary = _synchronous_live_compact_summary(
                agent,
                params,
                previous_summary=previous_summary,
                provider_prompt=provider_prompt,
                provider_outcome=provider_outcome,
            )
        raise_if_compact_interrupted(interrupt_check)
        return _carry_native_live_landmarks(agent, params, binding, summary, previous_summary)
    except InterruptedError:
        _emit_native_compact_progress(
            params,
            phase="superseded",
            stage="candidate_discarded",
            percent=0,
            **progress,
        )
        raise
    except Exception as exc:
        try:
            raise_if_compact_interrupted(interrupt_check)
        except InterruptedError:
            _emit_native_compact_progress(
                params,
                phase="superseded",
                stage="candidate_discarded",
                percent=0,
                **progress,
            )
            raise
        record_live_tool_compact_failure(binding, exc)
        _emit_native_compact_progress(
            params,
            phase="failed",
            stage="failed",
            percent=0,
            error_code=compact_exception_code(exc),
            **progress,
        )
        raise


# LLM: 只在有 canonical 绑定且本次是本地语义交接（非服务端压缩项、非机械回退）时带上；上一代摘要与来源隐藏同一视图。
#   失败事实取本轮 IR 里各工具调用（按四元身份精确匹配）对应的归档记录，部分可能仍留在尾部，属有界重复。
#   体积不超过上一代摘要：替换 IR 里的上一代摘要项后，地板计量（含上一代摘要项）与触发线判定不会因此新触发。
# 函数用途: 把上一代原话备份与失败事实按体积合同接到 live 交接后面；不满足条件时原样返回。
def _carry_native_live_landmarks(
    agent: object,
    params: ToolLoopExecuteParams,
    binding: object | None,
    summary: str,
    previous_summary: str,
) -> str:
    from ..backends.tool_ir import AssistantTurn
    from ..conversation.compact_landmarks import carry_live_landmarks
    from ..conversation.compact_tool_identity import compact_tool_ref_key
    from ..memory_archive.compact_semantic_summary import (
        is_live_semantic_handoff,
        live_operation_facts_entry,
    )

    if binding is None or not is_live_semantic_handoff(summary):
        return summary
    keys = {
        compact_tool_ref_key(call)
        for item in list(params.tool_ir_history or []) if isinstance(item, AssistantTurn)
        for call in item.tool_calls
    } - {None}
    records = [record for record in list(params.archive_tool_calls or [])
               if isinstance(record, dict) and compact_tool_ref_key(record) in keys]
    carried, _landmark_tokens = carry_live_landmarks(
        agent, summary, previous_summary,
        thread_id=str(binding.thread.thread_id), facts=live_operation_facts_entry(records),
    )
    return carried


# LLM: 复用原provider字段提取器，不解密、不发送请求或改变计划内容。
# 函数用途: 取计划里服务端压缩项的密文（没有返回空串），交给 IR 替换与视图刷新。
def _plan_provider_compaction(plan: _NativeCompactPlan) -> str:
    from ..conversation.compact_remote import provider_compaction_content

    return provider_compaction_content(plan.provider_compaction)


# LLM: 候选与发送同源，CAS 失败恢复原列表；赢得 CAS 并刷新视图后才向 IR 补带方法，提交后异常不回滚。联测中断/前缀。
#   补带预算按距再次触发压缩的余量（trigger_tokens - after_tokens）封顶，不能把刚压缩完的上下文又填满。
#   真正计量前切换私有阶段；CAS后的异常仅补完成观测（未知最终计量为0），保留原异常与持久成功事实。
# 函数用途: 提交后补带再计量最终请求，明确区分提交前回滚与提交后投递，健康目标仍为优选。
def _apply_native_compact_plan(
    agent: object,
    params: ToolLoopExecuteParams,
    estimator: Callable[[], int],
    plan: _NativeCompactPlan,
) -> int:
    from ..conversation.compact_guard import compact_exception_code
    from ..conversation.live_tool_compact import record_live_tool_compact_failure
    from .tool_ir_history import applied_compact_summary_item

    original_ir = list(params.tool_ir_history)
    original_tool_context = list(params.tool_context)
    summary = applied_compact_summary_item(
        plan.semantic_summary, plan.progress_generation, _plan_provider_compaction(plan),
    ) if plan.semantic_summary else None
    try:
        from ..conversation.compact_tool_admission import (
            CompactToolPlan,
            CompactToolStateConflictError,
            read_compact_capacity_exhaustion,
        )

        raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
        timing = params.live_archive_state.get("_compact_progress_timing", {}).get("clock")
        if timing is not None:
            timing.enter_stage("measuring")
        covered = getattr(plan, "covered_tool_identities", None)
        candidate = reduce_native_compact_candidate(
            NativeCompactWindow(
                params.tool_ir_history, params.tool_context, params.archive_tool_calls,
            ),
            summary=NativeCompactSummary(summary.text, summary.provider_compaction) if summary is not None else "",
            target_tokens=plan.target_tokens,
            estimate_tokens=estimator,
            # 预先摘要只覆盖开始时的工具对；之后长出的工具对必须原样保留。同步摘要保持原调用形状。
            **({"covered_identities": covered} if covered is not None else {}),
        )
        dropped, after_tokens = candidate.dropped_pairs, candidate.after_tokens
        if not dropped:
            _emit_native_compact_superseded(params, plan)
            return 0
        raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))

        current_plan = plan
        max_tool_replans = 4
        commit = None
        kept_tools: tuple[str, ...] | None = None
        post_trim_tokens = after_tokens
        preserved_pairs = _native_tool_result_count(params)
        for attempt in range(max_tool_replans + 1):
            headroom_plan: CompactToolPlan | None = None
            tool_state: object | None = None
            if _native_admitted_tool_table is _ORIGINAL_NATIVE_ADMITTED_TOOL_TABLE:
                headroom_plan, tool_state = _native_admitted_tool_plan(agent, params, current_plan, after_tokens)
                post_trim_tokens = headroom_plan.tokens
                kept_tools = headroom_plan.loaded_tool_names
            else:
                post_trim_tokens, kept_tools = _native_admitted_tool_table(agent, params, current_plan, after_tokens)
            if attempt == 0:
                _emit_native_compact_progress(
                    params,
                    phase="progress",
                    stage="measuring",
                    percent=65,
                    **_native_compact_progress_values(current_plan, after_tokens=post_trim_tokens),
                )
            if post_trim_tokens >= current_plan.trigger_tokens:
                if isinstance(params.live_archive_state, dict):
                    params.live_archive_state["_native_compact_exhaustion"] = _native_exhaustion_record(
                        agent,
                        params,
                        policy=current_plan.policy,
                        thread=current_plan.binding.thread if current_plan.binding is not None else None,
                        prompt=getattr(current_plan, "prompt", ""),
                        trigger_tokens=current_plan.trigger_tokens,
                        recovery_target_tokens=current_plan.recovery_target_tokens,
                        disposition="over_ceiling",
                        tokens=post_trim_tokens,
                    )
                _restore_native_compact_candidate(params, original_ir, original_tool_context)
                _emit_native_compact_superseded(params, current_plan, after_tokens=post_trim_tokens)
                return 0
            raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
            preserved_pairs = _native_tool_result_count(params)
            if current_plan.binding is not None and attempt == 0:
                _emit_native_compact_progress(
                    params,
                    phase="progress",
                    stage="checkpointing",
                    percent=82,
                    **_native_compact_progress_values(current_plan, after_tokens=post_trim_tokens),
                )
            exhaustion_record: dict[str, object] | None = None
            clear_exhaustion = False
            if current_plan.binding is not None:
                if headroom_plan is not None and headroom_plan.disposition == "target_unreachable":
                    predicted_thread = replace(
                        current_plan.binding.thread,
                        compact_generation=current_plan.binding.thread.compact_generation + 1,
                        loaded_tool_names=headroom_plan.loaded_tool_names,
                    )
                    exhaustion_record = _native_exhaustion_record(
                        agent,
                        params,
                        policy=current_plan.policy,
                        thread=predicted_thread,
                        prompt=getattr(current_plan, "prompt", ""),
                        trigger_tokens=current_plan.trigger_tokens,
                        recovery_target_tokens=current_plan.recovery_target_tokens,
                        disposition="target_unreachable",
                        tokens=headroom_plan.tokens,
                    )
                elif read_compact_capacity_exhaustion(current_plan.binding.thread) is not None:
                    clear_exhaustion = True
            try:
                commit = _commit_native_ir_generation(
                    agent, params, current_plan, after_tokens=after_tokens,
                    post_trim_tokens=post_trim_tokens, kept_loaded_tool_names=kept_tools,
                    expected_tool_state=tool_state,
                    capacity_exhaustion=exhaustion_record,
                    clear_capacity_exhaustion=clear_exhaustion,
                )
                plan = current_plan
                break
            except CompactToolStateConflictError as conflict_exc:
                if (current_plan.binding is None or conflict_exc.reason == "compact_generation_changed"
                        or attempt >= max_tool_replans):
                    raise
                fresh_thread = current_plan.binding.store.threads.load(current_plan.binding.thread.thread_id)
                if fresh_thread.compact_generation != current_plan.binding.thread.compact_generation:
                    raise
                current_plan = replace(
                    current_plan,
                    binding=replace(current_plan.binding, thread=fresh_thread),
                )
        if plan.binding is None:
            # 临时回合没有 canonical 提交；继续保持原内存事务及投影失败回滚。
            after_tokens = _settled_native_compact_tokens(params, estimator, 0)
            return _publish_native_compact_result(
                agent, params, plan, dropped=dropped, after_tokens=after_tokens,
                preserved_pairs=preserved_pairs, canonical_generation=0,
            )
    except InterruptedError:
        _restore_native_compact_candidate(params, original_ir, original_tool_context)
        _emit_native_compact_superseded(params, plan)
        raise
    except Exception as exc:
        try:
            raise_if_compact_interrupted(lambda: _native_compact_interrupted(params))
        except InterruptedError:
            _restore_native_compact_candidate(params, original_ir, original_tool_context)
            _emit_native_compact_superseded(params, plan)
            raise
        _restore_native_compact_candidate(params, original_ir, original_tool_context)
        code = compact_exception_code(exc)
        failure_exhaustion = None
        if plan.binding is not None and code in {"COMPACT_CANDIDATE_TOO_LARGE", "COMPACT_NO_PROGRESS"}:
            failure_exhaustion = _native_exhaustion_record(
                agent,
                params,
                policy=plan.policy,
                thread=plan.binding.thread,
                prompt=getattr(plan, "prompt", ""),
                trigger_tokens=plan.trigger_tokens,
                recovery_target_tokens=plan.recovery_target_tokens,
                disposition="over_ceiling" if code == "COMPACT_CANDIDATE_TOO_LARGE" else "target_unreachable",
                tokens=plan.before_tokens,
            )
        if failure_exhaustion is not None:
            record_live_tool_compact_failure(plan.binding, exc, capacity_exhaustion=failure_exhaustion)
        else:
            record_live_tool_compact_failure(plan.binding, exc)
        _emit_native_compact_failed(
            params,
            plan,
            error_code=code,
        )
        raise

    # 已赢得 CAS：同范围视图刷新与投影异常原样上抛，不回滚已提交历史，也不记作压缩失败。
    try:
        if isinstance(params.live_archive_state, dict):
            params.live_archive_state.pop("_native_compact_exhaustion", None)
        # 先采用提交后的线程工具表，完成计量与发布事件看到下一请求真实发送的工具 schema。补带预算按采用前候选与
        #   准入计量中较大者计（偏保守）：准入并入待并入发现使下一请求变大时，方法补带不借用这部分余量。
        _adopt_native_compact_tool_table(params, plan, commit)
        if params.compact_context is not None:
            from ..capability.method_carry import prepare_conversation_method_carry

            _refresh_native_compact_context(
                params, commit.thread, summary=plan.semantic_summary, source_refs=commit.source_refs,
                provider_compaction=plan.provider_compaction,
                agent=agent,
            )
            prepare_conversation_method_carry(
                agent, params, budget_cap=plan.trigger_tokens - max(after_tokens, post_trim_tokens))
        # 提交视图刷新和方法补带都改变发送材料，完成事件不能沿用候选的旧数字。
        after_tokens = _settled_native_compact_tokens(params, estimator, commit.generation)
        if hasattr(plan, "prompt"):
            settled_snap = context_pressure.model_visible_context_snapshot(agent, params, plan.prompt)
            context_pressure.rebase_provider_context_observation(
                params,
                calibration=getattr(plan, "calibration", None),
                raw_estimated_tokens=settled_snap.raw_estimated_tokens,
                calibrated_tokens=after_tokens,
                context_surface_fingerprint=settled_snap.context_surface_fingerprint,
            )
        return _publish_native_compact_result(
            agent, params, plan, dropped=dropped, after_tokens=after_tokens,
            preserved_pairs=preserved_pairs, canonical_generation=commit.generation,
        )
    finally:
        timing = params.live_archive_state.get("_compact_progress_timing", {}).get("clock")
        if timing is not None and not timing.terminal_logged:
            # 持久压缩已成功；这里只补完成观测，不吞后处理异常。0沿用未知计量口径，不能冒充最终发送大小。
            _emit_native_compact_progress(params, phase="completed", stage="completed", percent=100,
                **{**_native_compact_progress_values(plan), "generation": commit.generation})


@dataclass(frozen=True)
class _NativeCompactProjectionProof:
    tokens: int
    context_surface_fingerprint: str
    effective_loaded_tool_names_applied: bool = True
    admitted_loaded_tool_names: tuple[str, ...] = ()


def _native_capacity_signature(
    agent: object,
    params: ToolLoopExecuteParams,
    *,
    policy: object,
    thread: object | None,
    prompt: str,
    trigger_tokens: int,
    recovery_target_tokens: int,
    disposition: str = "",
) -> str:
    import hashlib
    import json

    from ..conversation.compact_tool_admission import compute_compact_capacity_signature
    from ..conversation.tool_discovery import (
        eligible_cold_compact_tool_names,
        explicit_pinned_tool_names,
        ir_tool_names,
        normalized_loaded_tools,
        runtime_tool_surface_fingerprint,
        turn_held_tool_names,
    )
    from ..tooling.tool_search_state import ordered_loop_loaded_tool_names

    pins = explicit_pinned_tool_names(thread)
    held = turn_held_tool_names(getattr(params, "archive_tool_calls", None) or ())
    ir_used = ir_tool_names(getattr(params, "tool_ir_history", None) or ())
    protected = frozenset(normalized_loaded_tools([*pins, *held, *ir_used]))
    loaded = (
        normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()) or ())
        if thread is not None
        else ordered_loop_loaded_tool_names(params)
    )
    cold = eligible_cold_compact_tool_names(
        agent, thread, loaded_tool_names=loaded, protected_tool_names=protected,
    )
    surface_fp = runtime_tool_surface_fingerprint(agent, thread=thread)
    metadata = getattr(thread, "metadata", None) if thread is not None else None
    revisions = metadata.get("discovered_tool_revisions") if isinstance(metadata, dict) else None
    source_digest = hashlib.sha256(json.dumps({
        "compact_generation": int(getattr(thread, "compact_generation", 0) or 0) if thread is not None else 0,
        "call_ids": _native_tool_call_ids(params),
        "ir_len": len(getattr(params, "tool_ir_history", ()) or ()),
        "prompt": str(prompt or ""),
    }, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()
    ceiling = min(
        int(trigger_tokens),
        context_pressure.model_request_input_ceiling(agent, getattr(policy, "context_window_tokens", trigger_tokens)),
    )
    model_id = str(getattr(getattr(agent, "backend", None), "model", None) or getattr(getattr(agent, "config", None), "model", None) or "")
    return compute_compact_capacity_signature(
        track="native",
        model_id=model_id,
        context_window=int(getattr(policy, "context_window_tokens", trigger_tokens) or trigger_tokens),
        recovery_target_tokens=int(recovery_target_tokens),
        input_ceiling_tokens=ceiling,
        runtime_surface_fingerprint=surface_fp,
        loaded_tool_names=loaded,
        pinned_tool_names=pins,
        protected_tool_names=protected,
        cold_tool_names=cold,
        history_revisions=revisions if isinstance(revisions, dict) else None,
        source_digest=source_digest,
        disposition=disposition,
    )


def _native_exhaustion_record(
    agent: object,
    params: ToolLoopExecuteParams,
    *,
    policy: object,
    thread: object | None,
    prompt: str,
    trigger_tokens: int,
    recovery_target_tokens: int,
    disposition: str,
    tokens: int,
) -> dict[str, object]:
    from ..conversation.compact_tool_admission import build_compact_capacity_exhaustion_record

    ceiling = min(
        int(trigger_tokens),
        context_pressure.model_request_input_ceiling(agent, getattr(policy, "context_window_tokens", trigger_tokens)),
    )
    sig = _native_capacity_signature(
        agent,
        params,
        policy=policy,
        thread=thread,
        prompt=prompt,
        trigger_tokens=trigger_tokens,
        recovery_target_tokens=recovery_target_tokens,
        disposition=disposition,
    )
    return build_compact_capacity_exhaustion_record(
        signature=sig,
        disposition=disposition,
        compact_generation=int(getattr(thread, "compact_generation", 0) or 0) if thread is not None else 0,
        tokens=tokens,
        target_tokens=recovery_target_tokens,
        input_ceiling_tokens=ceiling,
    )


def _native_admitted_tool_plan(
    agent: object,
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    after_tokens: int,
) -> tuple[object, object | None]:
    from ..conversation.compact_tool_admission import CompactToolPlan
    from ..conversation.tool_discovery import (
        adopt_committed_loop_tool_names,
        eligible_cold_compact_tool_names,
        explicit_pinned_tool_names,
        freeze_compact_tool_state,
        ir_tool_names,
        normalized_loaded_tools,
        plan_compact_tool_headroom,
        runtime_tool_surface_fingerprint,
        turn_held_tool_names,
    )
    from ..tooling.tool_search_state import ordered_loop_loaded_tool_names

    if plan.binding is None:
        return (
            CompactToolPlan(
                baseline_loaded_tool_names=ordered_loop_loaded_tool_names(params),
                loaded_tool_names=ordered_loop_loaded_tool_names(params),
                tokens=after_tokens,
                projection=None,
                disposition="preserved",
                measurements=0,
            ),
            None,
        )

    thread = plan.binding.thread
    baseline = normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()) or ())
    pins = explicit_pinned_tool_names(thread)
    held = turn_held_tool_names(getattr(params, "archive_tool_calls", None) or ())
    ir_used = ir_tool_names(getattr(params, "tool_ir_history", None) or ())
    protected_set = frozenset(normalized_loaded_tools([*pins, *held, *ir_used]))
    cold_tools = eligible_cold_compact_tool_names(
        agent,
        thread,
        loaded_tool_names=baseline,
        protected_tool_names=protected_set,
    )
    surface_fp = runtime_tool_surface_fingerprint(agent, thread=thread)
    tool_state = freeze_compact_tool_state(
        thread,
        runtime_surface_fingerprint=surface_fp,
        held_tool_names=(*held, *ir_used),
    )

    def measure(names: tuple[str, ...]) -> tuple[int, _NativeCompactProjectionProof] | None:
        if not hasattr(plan, "prompt"):
            return None
        preview_params = copy(params)
        state = getattr(params, "live_archive_state", None)
        object.__setattr__(preview_params, "live_archive_state", dict(state) if isinstance(state, dict) else {})
        if isinstance(getattr(params, "_native_tools_memo", None), dict):
            object.__setattr__(preview_params, "_native_tools_memo", {})
        current_loop = ordered_loop_loaded_tool_names(preview_params)
        adopted = adopt_committed_loop_tool_names(preview_params, baseline=baseline, committed=names)
        if adopted is None and current_loop != names:
            adopted = adopt_committed_loop_tool_names(preview_params, baseline=current_loop, committed=names) or names
        if adopted is not None:
            object.__setattr__(preview_params, "loaded_tool_names", adopted)
        snap = context_pressure.model_visible_context_snapshot(agent, preview_params, plan.prompt)
        tokens = compact_calibration.calibrated_compact_request_tokens(snap.raw_estimated_tokens, getattr(plan, "calibration", None))
        return tokens, _NativeCompactProjectionProof(
            tokens=tokens,
            context_surface_fingerprint=snap.context_surface_fingerprint,
            effective_loaded_tool_names_applied=True,
            admitted_loaded_tool_names=names,
        )

    baseline_tokens = after_tokens
    baseline_proof: _NativeCompactProjectionProof | None = None
    if hasattr(plan, "prompt"):
        measured_base = measure(baseline)
        if measured_base is not None:
            baseline_tokens, baseline_proof = measured_base
            # Only override after_tokens if thread baseline differs from params's current loop tools.
            if ordered_loop_loaded_tool_names(params) == baseline:
                baseline_tokens = after_tokens
                baseline_proof = _NativeCompactProjectionProof(
                    tokens=after_tokens,
                    context_surface_fingerprint=baseline_proof.context_surface_fingerprint,
                    effective_loaded_tool_names_applied=True,
                    admitted_loaded_tool_names=baseline,
                )

    ceiling = min(
        int(plan.trigger_tokens),
        context_pressure.model_request_input_ceiling(
            agent, getattr(plan.policy, "context_window_tokens", plan.trigger_tokens),
        ),
    )
    headroom_plan = plan_compact_tool_headroom(
        baseline,
        baseline_tokens=baseline_tokens,
        baseline_projection=baseline_proof,
        target_tokens=plan.recovery_target_tokens,
        input_ceiling_tokens=ceiling,
        measure=measure,
        cold_tool_names=cold_tools,
        protected_tool_names=protected_set,
        interrupt_check=lambda: _native_compact_interrupted(params),
    )
    return headroom_plan, tool_state


# LLM: 唯一最终请求准入（与 transcript、active-turn、live 同一 plan_compact_tool_headroom）：健康时原样保表保序，
#   仅越线时从最冷、有效可延迟且未受保护的工具起逐一移除并重测完整请求；保留完整签名兼容测试桩与包装器。
# 函数用途: 返回准入所选工具表下实际最终请求的校准计量，以及供 CAS 原样提交的冻结工具表。
def _native_admitted_tool_table(
    agent: object,
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    after_tokens: int,
) -> tuple[int, tuple[str, ...] | None]:
    if plan.binding is None:
        return after_tokens, None
    headroom_plan, _tool_state = _native_admitted_tool_plan(agent, params, plan, after_tokens)
    return headroom_plan.tokens, headroom_plan.loaded_tool_names


_ORIGINAL_NATIVE_ADMITTED_TOOL_TABLE = _native_admitted_tool_table


# LLM: 仅在原生 Compact CAS 获胜后调用（输掉或失败的 CAS 走不到这里）；与请求前恢复同一采用规则
#   （tool_discovery.adopt_committed_loop_tool_names）。冻结参数与既有写法一样经 object.__setattr__ 换新容器；
#   提交没改线程工具表或运行表已与之一致时不动任何对象，普通会话缓存前缀不变；不改快照、allowed_tools 与授权。
# 函数用途: 让运行中回合在同一提交边界采用提交后的线程工具表，续轮、计量与重启发送同一份工具 schema。
def _adopt_native_compact_tool_table(
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    commit: _NativeCompactCommit,
) -> None:
    from ..conversation.tool_discovery import (
        adopt_committed_loop_tool_names,
        normalized_loaded_tools,
    )
    from ..tooling.tool_search_state import ordered_loop_loaded_tool_names

    committed = normalized_loaded_tools(getattr(commit.thread, "loaded_tool_names", ()) or ())
    names = adopt_committed_loop_tool_names(
        params, baseline=getattr(plan.binding.thread, "loaded_tool_names", ()) or (),
        committed=committed,
    )
    if names is None:
        current_loop = ordered_loop_loaded_tool_names(params)
        if current_loop != committed:
            names = adopt_committed_loop_tool_names(params, baseline=current_loop, committed=committed) or committed
    if names is not None:
        object.__setattr__(params, "loaded_tool_names", names)
        memo = getattr(params, "_native_tools_memo", None)
        if isinstance(memo, dict):
            memo.clear()


# LLM: Rollback restores both provider IR and its mechanical guidance projection atomically from
# the caller's snapshots; it never writes ConversationStore or changes the Compact circuit.
# 函数用途: 有效候选未形成或提交失败时恢复压缩前的完整当前回合上下文。
def _restore_native_compact_candidate(
    params: ToolLoopExecuteParams,
    original_ir: list[object],
    original_tool_context: list[str],
) -> None:
    params.tool_ir_history[:] = original_ir
    params.tool_context[:] = original_tool_context


# LLM: 代次运行事实也会进入下一请求，必须先记录再调用同一冻结计量器；此处不推进线程或发事件。
# 函数用途: 计量补带及最新代次事实全部就位后的最终发送大小。
def _settled_native_compact_tokens(params, estimator, canonical_generation):
    state = params.live_archive_state if isinstance(params.live_archive_state, dict) else {}
    generation = canonical_generation or max(0, int(state.get("_native_ir_compact_generation") or 0)) + 1
    record_conversation_compact_generation(params, generation, canonical=canonical_generation > 0)
    return estimator()


# LLM: 只处理用量失效与投影；数字由提交视图刷新和补带后计量，异常原样上抛，回滚边界由调用方掌管。
# 函数用途: 将已应用的压缩结果投给运行态和 TUI，本函数不做历史回滚或失败记账。
def _publish_native_compact_result(
    agent: object,
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    *,
    dropped: int,
    after_tokens: int,
    preserved_pairs: int,
    canonical_generation: int,
) -> int:
    # 历史已改写，冻结口径按最终发送材料重建本轮追加基线，不把旧供应商量继续套在缩小请求上。
    from .model.context_pressure import (
        invalidate_provider_context_observation,
        model_visible_context_snapshot,
        rebase_provider_context_observation,
    )

    snapshot = model_visible_context_snapshot(agent, params, plan.prompt)
    if not rebase_provider_context_observation(
        params,
        calibration=plan.calibration,
        raw_estimated_tokens=snapshot.raw_estimated_tokens,
        calibrated_tokens=after_tokens,
        context_surface_fingerprint=snapshot.context_surface_fingerprint,
    ):
        invalidate_provider_context_observation(params)
    from ..memory_archive import estimate_tokens

    completed_generation = canonical_generation or plan.progress_generation
    # 成功时也给出摘要约占多少与保留的工具往返对数（只观测；与失败时的容量计量同名同口径）。
    _emit_native_compact_progress(
        params,
        phase="completed",
        stage="completed",
        percent=100,
        **{
            **_native_compact_progress_values(plan, after_tokens=after_tokens),
            "generation": completed_generation,
            "summary_tokens": estimate_tokens(plan.semantic_summary),
            "retained_items": preserved_pairs,
        },
    )
    _publish_native_ir_compaction(
        agent,
        params,
        before_tokens=plan.before_tokens,
        after_tokens=after_tokens,
        trigger_tokens=plan.trigger_tokens,
        dropped_pairs=dropped,
        preserved_pairs=preserved_pairs,
        canonical_generation=canonical_generation,
    )
    _log_native_compact(plan, after_tokens, dropped, preserved_pairs)
    return dropped


# LLM: Logging receives only numeric counters, the structured summary kind and summary length; summary
# content never enters logs. landmark_tokens 是摘要里原话备份段约占的 token（续带的失败事实块在段前，不计入）。
#   compact_live_summary 结构化字段带摘要来源（同步/预先）、摘要调用墙钟、前台等待、发送/纠正/重发次数与 token 计数。
# 函数用途: 记录一次已完成工具历史 Compact 的计量结果，便于性能和成本排查。
def _log_native_compact(
    plan: _NativeCompactPlan,
    after_tokens: int,
    dropped: int,
    preserved_pairs: int,
) -> None:
    from ..conversation.compact_landmarks import semantic_summary_text
    from ..memory_archive import estimate_tokens
    from ..memory_archive.compact_semantic_summary import is_live_semantic_handoff

    summary = plan.semantic_summary
    kind = ("provider" if plan.provider_compaction else "semantic" if is_live_semantic_handoff(summary)
            else "mechanical" if summary else "none")
    summary_tokens = estimate_tokens(summary) if summary else 0
    landmark_tokens = max(0, summary_tokens - estimate_tokens(semantic_summary_text(summary))) if summary else 0
    summary_call = getattr(plan, "summary_call", None)
    summary_fields = getattr(summary_call, "fields", None)
    _LOGGER.info(
        "native tool history compacted: before_tokens=%d after_tokens=%d "
        "trigger_tokens=%d target_tokens=%d recovery_target_tokens=%d "
        "dropped_pairs=%d preserved_pairs=%d "
        "semantic_summary=%s summary_chars=%d summary_kind=%s summary_tokens=%d landmark_tokens=%d",
        plan.before_tokens,
        after_tokens,
        plan.trigger_tokens,
        plan.target_tokens,
        plan.recovery_target_tokens,
        dropped,
        preserved_pairs,
        bool(plan.semantic_summary),
        len(plan.semantic_summary),
        kind,
        summary_tokens,
        landmark_tokens,
        extra={"compact_live_summary": summary_fields()} if callable(summary_fields) else None,
    )


# LLM: This is the only bridge from a settled native window to the canonical thread commit. It
# compares frozen four-part run/attempt/turn/call refs with the current IR, never bare ids, and
# carries the applied scope/summary base plus the run-owned interrupt check through checkpoint/CAS.
# It returns commit facts only; the caller refreshes the run-local view after the rollback boundary.
# 函数用途: 按压缩前冻结的原始来源计算边界并可中断地提交下一代 Compact，交回代次、提交后线程和替代来源。
def _commit_native_ir_generation(
    agent: object,
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    *,
    after_tokens: int,
    post_trim_tokens: int | None = None,
    kept_loaded_tool_names: tuple[str, ...] | None = None,
    expected_tool_state: object | None = None,
    capacity_exhaustion: dict[str, object] | None = None,
    clear_capacity_exhaustion: bool = False,
) -> _NativeCompactCommit | None:
    if plan.binding is None:
        return None
    from ..conversation.compact_tool_identity import compact_tool_ref_key
    from ..conversation.live_tool_compact import (
        LiveToolCompactCommitRequest,
        commit_live_tool_compact,
    )
    from ..conversation.tool_discovery import turn_held_tool_names

    committed_after_tokens = post_trim_tokens if post_trim_tokens is not None else after_tokens
    retained_refs = _native_tool_refs(params)
    retained_keys = {compact_tool_ref_key(ref) for ref in retained_refs}
    source_refs = tuple(
        ref for ref in plan.before_tool_refs if compact_tool_ref_key(ref) not in retained_keys
    )
    updated_thread = commit_live_tool_compact(
        agent,
        plan.binding,
        LiveToolCompactCommitRequest(
            summary=plan.semantic_summary,
            provider_compaction=plan.provider_compaction,
            turn_tool_names=turn_held_tool_names(getattr(params, "archive_tool_calls", None) or ()),
            source_tool_call_ids=tuple(ref["call_id"] for ref in source_refs),
            retained_tool_call_ids=tuple(ref["call_id"] for ref in retained_refs),
            source_tool_refs=source_refs,
            retained_tool_refs=retained_refs,
            projected_tokens_before=plan.before_tokens,
            projected_tokens_after=committed_after_tokens,
            policy=plan.policy,
            request_id=params.request_id,
            attempt_id=params.attempt_id,
            summary_base_checkpoint_id=(
                params.compact_context.view.checkpoint_id
                if params.compact_context is not None else None
            ),
            forced=plan.forced,
            interrupt_check=lambda: _native_compact_interrupted(params),
            kept_loaded_tool_names=kept_loaded_tool_names,
            expected_tool_state=expected_tool_state,
            capacity_exhaustion=capacity_exhaustion,
            clear_capacity_exhaustion=clear_capacity_exhaustion,
            after_checkpoint=lambda: _emit_native_compact_progress(
                params,
                phase="progress",
                stage="committing",
                percent=92,
                **_native_compact_progress_values(plan, after_tokens=committed_after_tokens),
            ),
        ),
    )
    return _NativeCompactCommit(
        generation=max(0, int(updated_thread.compact_generation or 0)),
        thread=updated_thread,
        source_refs=source_refs,
    )


# LLM: 获胜CAS固定检查点；持久视图沿原head封印根恢复，仅非持久兼容视图派生本轮增量，禁止展开旧覆盖。
# 当前IR摘要只替代合成的旧provider历史前缀，不将运行内投影作为另一提交权威。
# 函数用途: 提交后更新同范围视图，并从前置历史移除已由本轮IR替代的旧摘要。
def _refresh_native_compact_context(
    params: ToolLoopExecuteParams,
    thread: object,
    *,
    summary: str,
    source_refs: tuple[dict[str, str], ...],
    provider_compaction: dict[str, object] | None = None,
    agent: object | None = None,
) -> None:
    from ..conversation.compact_summary_view import (
        AppliedCompactContext,
        CompactSummaryView,
        _IndexedMessageCoverage,
        _IndexedToolCoverage,
        _validated_carried_metadata,
    )

    previous = params.compact_context
    if not isinstance(previous, AppliedCompactContext):
        raise TypeError("Compact 应用上下文类型无效")
    view = previous.view
    messages, tools, metadata = view.source_message_ids, view.source_tool_refs, {}
    root = tools.index.root if isinstance(tools, _IndexedToolCoverage) and view.carried_metadata else None
    if agent is not None:
        from ..conversation.compact_checkpoint import _compact_root

        root = _compact_root(agent, previous.thread_id)
    if root is not None:
        from ..conversation.compact_checkpoint import _cold_checkpoint
        from ..conversation.store_io import ImmutableJsonIndex

        row = _cold_checkpoint(root, previous.thread_id, str(thread.compact_checkpoint_id))
        if row is None or row.get('generation') != thread.compact_generation:
            raise OSError('committed native compact head is missing or mismatched')
        metadata = _validated_carried_metadata(row)
        index = ImmutableJsonIndex(root, ('evidence', previous.thread_id, 'indexes'))
        messages = _IndexedMessageCoverage(metadata['recent_messages'], index, metadata['messages'],
                                            metadata['message_count'], row['checkpoint_id'], metadata['checkpoint_lineage'])
        tools = _IndexedToolCoverage(metadata['recent_tools'], index, metadata['tools'], metadata['tool_count'])
    elif callable(getattr(tools, 'with_added', None)):
        tools = tools.with_added(source_refs)
    else:
        tools = tools + tuple(dict(ref) for ref in source_refs)
    updated_view = CompactSummaryView(
        checkpoint_id=str(getattr(thread, "compact_checkpoint_id", "") or ""),
        summary=str(summary or ""),
        operation_evidence=dict(view.operation_evidence),
        source_message_ids=messages,
        source_tool_refs=tools,
        legacy_message_end_ids=view.legacy_message_end_ids,
        generation=max(0, int(getattr(thread, "compact_generation", 0) or 0)),
        provider_compaction=dict(provider_compaction or {}),
        carried_metadata=metadata,
    )
    object.__setattr__(params, "compact_context", AppliedCompactContext(
        thread_id=previous.thread_id,
        scope=previous.scope,
        view=updated_view,
    ))
    history = getattr(params, "provider_history_messages", None)
    if isinstance(history, list) and getattr(params, "conversation_history_seed", None) is not None:
        from .runtime.loop_support import _native_provider_history_messages

        history[:] = _native_provider_history_messages(params, include_compact_summary=False)


# LLM: Native Compact observes both the runner thread interrupt and the run-owned cancellation
# token. The callback is intentionally side-effect free and is interpreted fail-closed by the
# shared Compact guard.
# 函数用途: 汇总当前工具循环的两种结构化停止信号，供摘要、内存候选和 checkpoint/CAS 共用。
def _native_compact_interrupted(params: ToolLoopExecuteParams) -> bool:
    token = getattr(params, "cancellation_token", None)
    return is_interrupted() or bool(token is not None and token.cancelled)


# LLM: The display generation must be chosen before a potentially slow summary call and must
# match the canonical CAS generation when a thread binding exists. Ephemeral no-save reductions
# use only the current turn-local counter and never mutate ConversationStore.
# 函数用途: 为运行中 Compact 的开始、进度和结束事件预先生成同一个稳定块编号。
def _native_compact_progress_generation(
    params: ToolLoopExecuteParams,
    binding: object | None,
) -> int:
    if binding is not None:
        return max(0, int(getattr(binding.thread, "compact_generation", 0) or 0)) + 1
    state = params.live_archive_state
    if isinstance(state, dict):
        return max(0, int(state.get("_native_ir_compact_generation") or 0)) + 1
    return 1


# LLM: All stages for one native Compact reuse these exact counters and block generation; callers
# may override only generation after a successful canonical CAS confirms the same next value.
# 函数用途: 生成运行中 Compact 每个进度事件共用的公开数字，避免阶段间字段漂移。
def _native_compact_progress_values(
    plan: _NativeCompactPlan,
    *,
    after_tokens: int = 0,
) -> dict[str, object]:
    return {
        "generation": plan.progress_generation,
        "operation_id": plan.progress_operation_id,
        "source_kind": plan.progress_source_kind,
        "commit_authority": plan.progress_commit_authority,
        "before_tokens": plan.before_tokens,
        "after_tokens": max(0, int(after_tokens or 0)),
        "trigger_tokens": plan.trigger_tokens,
        "source_messages": len(plan.before_call_ids) * 2,
    }


# LLM: A failed candidate terminates its existing progress block with the same identity and typed
# error code. This is display-only and must run after the original IR has been restored.
# 函数用途: 统一结束失败的运行中 Compact 进度条，并显示结构化原因而不留下永久动画。
def _emit_native_compact_failed(
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    *,
    after_tokens: int = 0,
    error_code: str = "",
) -> bool:
    return _emit_native_compact_progress(
        params,
        phase="failed",
        stage="failed",
        percent=0,
        error_code=error_code,
        **_native_compact_progress_values(plan, after_tokens=after_tokens),
    )


# LLM: An ineffective in-memory candidate is a normal no-commit outcome, not a Compact failure.
# Close its display operation without advancing generation or touching the failure circuit so a
# later transcript attempt can own the same generation.
# 函数用途: 工具历史候选没有腾出足够空间时静默收起进度条，继续原上下文或交给完整会话压缩。
def _emit_native_compact_superseded(
    params: ToolLoopExecuteParams,
    plan: _NativeCompactPlan,
    *,
    after_tokens: int = 0,
) -> bool:
    return _emit_native_compact_progress(
        params,
        phase="superseded",
        stage="candidate_discarded",
        percent=0,
        **_native_compact_progress_values(plan, after_tokens=after_tokens),
    )


# LLM: Live-tool and transcript Compact share one content-free progress schema. Milestones and a
# typed failure code come only from real pipeline facts; projection cannot alter compact state.
# 函数用途: 把运行中工具历史 Compact 的真实阶段及失败码送进主代理或子代理 TUI 进度条。
def _emit_native_compact_progress(
    params: ToolLoopExecuteParams,
    *,
    phase: str,
    stage: str,
    percent: int,
    generation: int,
    operation_id: str,
    source_kind: str,
    commit_authority: str,
    before_tokens: int,
    trigger_tokens: int,
    source_messages: int,
    after_tokens: int = 0,
    error_code: str = "",
    summary_tokens: int | None = None,
    retained_items: int | None = None,
) -> bool:
    sink = params.effective_on_chunk
    writer = getattr(sink, "write_conversation_compact_progress", None)
    payload = {
        "schema": CONVERSATION_COMPACT_PROGRESS_SCHEMA,
        "phase": str(phase),
        "stage": str(stage),
        "percent": min(100, max(0, int(percent or 0))),
        "generation": max(1, int(generation or 1)),
        "operation_id": str(operation_id or "").strip(),
        "source_kind": str(source_kind or "").strip(),
        "commit_authority": str(commit_authority or "").strip(),
        "before_tokens": max(0, int(before_tokens or 0)),
        "after_tokens": max(0, int(after_tokens or 0)),
        "trigger_tokens": max(0, int(trigger_tokens or 0)),
        "source_messages": max(0, int(source_messages or 0)),
        "error_code": str(error_code or "").strip(),
        **({"summary_tokens": max(0, int(summary_tokens))} if summary_tokens is not None else {}),
        **({"retained_items": max(0, int(retained_items))} if retained_items is not None else {}),
    }
    from ..conversation.authority import AGENT_THREAD_ID_ATTR
    from ..conversation.compact_progress import CompactProgressTiming

    state = params.live_archive_state
    holder = state.get("_compact_progress_timing") if isinstance(state, dict) else None
    if not isinstance(holder, dict) or holder.get("operation_id") != operation_id:
        holder = {"operation_id": operation_id, "clock": CompactProgressTiming()}
        if isinstance(state, dict):
            state["_compact_progress_timing"] = holder
    attrs = getattr(params, "task_attributes", None) or {}
    holder["clock"].apply(payload, logger=_LOGGER,
        thread_id=attrs.get(AGENT_THREAD_ID_ATTR) or attrs.get("conversation_thread_id", ""))
    if not callable(writer):
        return False
    try:
        return writer(payload) is not False
    except Exception:
        _LOGGER.debug("native compact progress projection failed", exc_info=True)
        return False


# LLM: The event projects a committed ConversationThread generation when available; auxiliary
# no-save turns use only an ephemeral per-turn generation and never mutate task state.
# 函数用途: 把真实压缩代次和 token 前后值投给客户端；辅助回合只展示临时次数。
def _publish_native_ir_compaction(
    _agent: object,
    params: ToolLoopExecuteParams,
    *,
    before_tokens: int,
    after_tokens: int,
    trigger_tokens: int,
    dropped_pairs: int,
    preserved_pairs: int,
    canonical_generation: int = 0,
) -> bool:
    state = params.live_archive_state
    generation = max(0, int(canonical_generation or 0))
    if generation <= 0 and isinstance(state, dict):
        generation = max(0, int(state.get("_native_ir_compact_generation") or 0)) + 1
        state["_native_ir_compact_generation"] = generation
    elif generation <= 0:
        generation = 1
    record_conversation_compact_generation(
        params,
        generation,
        canonical=canonical_generation > 0,
    )
    payload = {
        "schema": "model_visible_context_compaction.v1",
        "generation": generation,
        "before_tokens": max(0, int(before_tokens or 0)),
        "after_tokens": max(0, int(after_tokens or 0)),
        "trigger_tokens": max(0, int(trigger_tokens or 0)),
        "dropped_pairs": max(0, int(dropped_pairs or 0)),
        "preserved_pairs": max(0, int(preserved_pairs or 0)),
    }
    sink = params.effective_on_chunk
    writer = getattr(sink, "write_context_compaction", None)
    if not callable(writer):
        return False
    try:
        return writer(payload) is not False
    except Exception:
        _LOGGER.debug("context compaction projection failed", exc_info=True)
        return False


# LLM: Count only canonical ToolResult items after pairwise reduction; callers use this for
# human/model handoff metadata, never as an execution or completion authority.
# 函数用途: 统计窗口化后还保留了多少条原生工具结果，用于生成准确的上下文说明。
def _native_tool_result_count(params: ToolLoopExecuteParams) -> int:
    from ..backends.tool_ir import ToolResult

    return sum(
        isinstance(item, ToolResult)
        for item in list(getattr(params, "tool_ir_history", None) or [])
    )


# LLM: Exact ordered call ids are structural compact boundaries and must come from ToolResult IR.
# 函数用途: 按真实执行顺序列出当前原生工具往返编号，供 checkpoint 精确记录移除与保留范围。
def _native_tool_call_ids(params: ToolLoopExecuteParams) -> tuple[str, ...]:

    return tuple(
        item.call_id
        for item in list(getattr(params, "tool_ir_history", None) or [])
        if isinstance(item, tool_ir.ToolResult) and str(item.call_id or "").strip()
    )


# LLM: 原typed IR中的ToolCall携带执行四元身份；必须在删减前读取，不能用本次摘要请求补历史attempt。
# 同轮重复待配对编号或缺原调用的结果都视为来源歧义，以typed Compact错误拒绝，不给覆盖权。
# 函数用途: 固定运行中Compact的来源引用，检查点与归档恢复用同一身份匹配。
def _native_tool_refs(params: ToolLoopExecuteParams) -> tuple[dict[str, str], ...]:
    from ..backends.tool_ir import AssistantTurn, ToolResult
    from ..conversation.compact_guard import ConversationCompactError
    from ..conversation.compact_tool_identity import compact_tool_refs

    pending = {}
    completed = []
    for turn in params.tool_ir_history:
        if isinstance(turn, AssistantTurn):
            for call in turn.tool_calls:
                if call.call_id in pending:
                    raise ConversationCompactError("同轮工具来源存在歧义", code="COMPACT_TOOL_COVERAGE_UNKNOWN")
                pending[call.call_id] = call
        elif isinstance(turn, ToolResult):
            call = pending.pop(turn.call_id, None)
            if call is None:
                raise ConversationCompactError("工具结果缺少原调用身份", code="COMPACT_TOOL_COVERAGE_UNKNOWN")
            completed.append(call)
    return compact_tool_refs(completed)


# LLM: 回合中压缩的单次缓存面/服务端压缩预算检查要和预检同一校准口径（10-08 生产复盘：原始上界把装得下的压缩请求瘦身，
#   前缀只命中 20%）。校准事实按主请求同一投影指纹现算（context_pressure.compact_request_calibration_for_request）；
#   没有 provider_prompt（旧调用方/测试替身）就不算，预算检查按原始上界。不改 IR、不写状态。
# 函数用途: 给回合中压缩的摘要请求取主请求的校准事实；拿不到返回 None。
def _native_compact_calibration(agent: object, params: ToolLoopExecuteParams, provider_prompt: object):
    if not provider_prompt:
        return None
    from .model.context_pressure import compact_request_calibration_for_request

    return compact_request_calibration_for_request(agent, params, provider_prompt)


# LLM: native compact passes the full typed IR to the memory-archive summarizer; that boundary
# removes only duplicate task/thread projections and must retain an independent carried handoff.
# 函数用途: 在旧工具对尚未回收时生成可持续回放的当前 turn 续接摘要，并保留真实交接上下文。
def _native_tool_history_summary(
    agent: object,
    params: ToolLoopExecuteParams,
    *,
    previous_summary: str = "",
    provider_prompt: str = "",
    provider_outcome: list[dict[str, object]] | None = None,
) -> str:
    from ..memory_archive.compact_semantic_summary import summarize_live_tool_history

    request = _native_live_summary_request(
        agent,
        params,
        list(getattr(params, "tool_ir_history", None) or []),
        previous_summary=previous_summary,
        provider_prompt=provider_prompt,
        provider_outcome=provider_outcome,
        interrupt_check=partial(_native_compact_interrupted, params),
    )
    return summarize_live_tool_history(request) if request is not None else ""


# LLM: 同步摘要与预先摘要共用同一请求组装：history 由调用方给出（同步为当前 IR 浅拷贝，预先摘要为冻结深拷贝），
#   线程、缓存面、system、工具 schema 与校准都在调用线程从当前回合取值，后台线程不再读取回合容器。
# 函数用途: 组装一次 live 工具历史摘要请求；工具结果不足两条或语义摘要关闭时返回 None。
def _native_live_summary_request(
    agent: object,
    params: ToolLoopExecuteParams,
    history: list[object],
    *,
    previous_summary: str,
    provider_prompt: str,
    provider_outcome: list[dict[str, object]] | None,
    interrupt_check: Callable[[], bool],
    precomputed: bool = False,
) -> object | None:
    from ..memory_archive.compact_semantic_summary import (
        LiveToolHistorySummaryRequest,
        semantic_summary_config,
    )

    if sum(isinstance(item, tool_ir.ToolResult) for item in history) <= 1:
        return None
    config = semantic_summary_config(agent)
    if not config.enabled:
        return None
    surface = _native_compact_summary_surface(agent, params)
    return LiveToolHistorySummaryRequest(
        history=history,
        backend=getattr(agent, "backend", None),
        agent=agent,
        request_id=str(getattr(params, "request_id", "") or ""),
        run_id=str(getattr(params, "run_id", "") or ""),
        task_id=str(getattr(params, "task_id", "") or ""),
        thread_id=surface.thread_id,
        task_prompt=str(getattr(params, "user_prompt", "") or ""),
        previous_summary=str(previous_summary or ""),
        max_output_chars=config.max_input_chars,
        provider_prompt=provider_prompt,
        provider_history_messages=surface.provider_history_messages,
        tools=surface.tools,
        system_instruction=surface.system_instruction,
        interrupt_check=interrupt_check,
        provider_outcome=provider_outcome,
        calibration=_native_compact_calibration(agent, params, provider_prompt),
        precomputed=precomputed,
    )


# LLM: Resolve all provider prefix components from the same active turn, without rebuilding or rewriting history.
# 类用途: 携带 live compact 请求所需的 thread 与序列化缓存面字段。
@dataclass(frozen=True)
class _NativeCompactSummarySurface:
    thread_id: str
    provider_history_messages: tuple[dict, ...]
    tools: tuple[dict, ...]
    system_instruction: str


# LLM: The primary provider surface is copied into the auxiliary request; this helper only projects existing turn state.
# 函数用途: 取得 live 摘要要复用的线程 ID、历史消息、工具 schema 和 system 指令。
def _native_compact_summary_surface(
    agent: object,
    params: ToolLoopExecuteParams,
) -> _NativeCompactSummarySurface:
    from ..model_guidance import provider_system_instruction
    from ..settings.reasoning_effort import run_thread_id
    from .native_tool_protocol import resolve_native_tools

    provider_messages = tuple(
        deepcopy(item)
        for item in list(getattr(params, "provider_history_messages", None) or [])
        if isinstance(item, dict)
    )
    tools = tuple(deepcopy(resolve_native_tools(agent, params) or []))
    return _NativeCompactSummarySurface(
        thread_id=run_thread_id(params),
        provider_history_messages=provider_messages,
        tools=tools,
        system_instruction=provider_system_instruction(getattr(agent, "backend", None)),
    )


# LLM: 原同步摘要路径不变，只在外层观察本次调用的物理发送计数与墙钟，交给完成日志。
# 函数用途: 对当前完整 IR 同步生成摘要并登记调用计量。
def _synchronous_live_compact_summary(
    agent: object,
    params: ToolLoopExecuteParams,
    *,
    previous_summary: str,
    provider_prompt: str,
    provider_outcome: list[dict[str, object]] | None,
) -> str:
    started = time.monotonic()
    with compact_request_budget.observe_compact_summary_calls() as stats:
        summary = _native_tool_history_summary(
            agent,
            params,
            previous_summary=previous_summary,
            provider_prompt=provider_prompt,
            provider_outcome=provider_outcome,
        )
    use = _LIVE_COMPACT_SUMMARY_USE.get()
    if use is not None:
        use.source, use.stats = "synchronous", stats
        use.wall_ms = max(0, int((time.monotonic() - started) * 1000))
    return summary


# LLM: 预先摘要登记表：键为会话线程，同一线程同时至多一份（含“本周期不预先摘要”的判定）；owner 表记录正在运行的
#   工具循环（会话线程、请求、尝试）及嵌套计数，只有循环生命周期内才允许启动。两表只在同一把锁内增删。
_LIVE_COMPACT_FLIGHTS: dict[str, _LiveCompactFlight] = {}
_LIVE_COMPACT_FLIGHT_OWNERS: dict[tuple[str, str, str], int] = {}
_LIVE_COMPACT_FLIGHTS_LOCK = Lock()


# LLM: 前台在启动前写完全部绑定与冻结请求；worker 只写结果字段并最后置 settled，前台只在 settled 之后读结果。
#   绑定：会话线程、摘要范围、Compact 代次、摘要基础检查点与上一代摘要、本轮已提交事实、模型后端、冻结前缀的
#   原 IR 项与覆盖的工具对四元身份。declined 非空表示本周期判定不预先摘要，不启动 worker。
# 类用途: 承载一次运行中 Compact 预先摘要的绑定、冻结请求、后台工作项与结果。
class _LiveCompactFlight:
    __slots__ = (
        "owner", "marker", "declined", "scope", "compact_generation", "summary_base_checkpoint_id",
        "previous_summary", "backend", "source_items", "covered", "snapshot_tokens", "token", "request",
        "worker", "token_scope", "settled", "cancelled", "raw_summary", "error_code", "provider_outcome",
        "stats", "wall_ms",
    )

    def __init__(self, owner: tuple[str, str, str], marker: tuple[object, str]) -> None:
        self.owner = owner
        self.marker = marker
        self.declined = ""
        self.scope: object = None
        self.compact_generation = 0
        self.summary_base_checkpoint_id: str | None = None
        self.previous_summary = ""
        self.backend: object = None
        self.source_items: tuple[object, ...] = ()
        self.covered: frozenset[tuple[str, str, str, str]] = frozenset()
        self.snapshot_tokens = 0
        self.token: object = None
        self.request: object = None
        self.worker: object = None
        self.token_scope: ExitStack | None = None
        self.settled = Event()
        self.cancelled = Event()
        self.raw_summary = ""
        self.error_code = ""
        self.provider_outcome: list[dict[str, object]] = []
        self.stats: object = None
        self.wall_ms = 0

    @property
    def thread_id(self) -> str:
        return self.owner[0]

    # 函数用途: 预先摘要自己的停止检查：被前台取消、本工作线程被中断或回合取消令牌已取消。
    def interrupted(self) -> bool:
        token = self.token
        return self.cancelled.is_set() or is_interrupted() or bool(token is not None and token.cancelled)

    # 函数用途: 工作项已结束（含开始前被取消）或从未创建时为 True。
    def finished(self) -> bool:
        worker = self.worker
        return worker is None or self.settled.is_set() or worker.proven_not_started()

    # LLM: 只置取消事件并中断本工作项：运行中由线程中断关闭阻塞连接，未开始则直接取消；可重复调用，不等待退出。
    # 函数用途: 取消预先摘要。
    def cancel(self) -> None:
        self.cancelled.set()
        worker = self.worker
        if worker is not None:
            worker.interrupt()

    # 函数用途: 撤销登记在回合取消令牌上的取消回调。
    def close(self) -> None:
        scope, self.token_scope = self.token_scope, None
        if scope is not None:
            scope.close()

    # LLM: 运行在 MODEL_CALL_POOL 工作线程：只听本线程中断（不继承前台执行片的续接句柄），不占调用方 SQLite 作用域，
    #   计量只记本次调用；失败只留类型码，不保留异常对象，也不触碰 Compact 熔断或进度。
    # 函数用途: 对冻结前缀发出一次完整摘要调用并保存结果。
    def run(self) -> None:
        from ..concurrency.interrupt import continuation_interrupt_scope
        from ..conversation.compact_guard import compact_exception_code
        from ..io.sqlite_scope import sqlite_connection_scope
        from ..memory_archive.compact_semantic_summary import summarize_live_tool_history

        request, self.request = self.request, None
        started = time.monotonic()
        try:
            with (
                continuation_interrupt_scope(None),
                sqlite_connection_scope(enabled=False),
                compact_request_budget.observe_compact_summary_calls(isolated=True) as stats,
            ):
                self.stats = stats
                if request is None or self.interrupted():
                    raise InterruptedError("live compact precompute cancelled")
                self.raw_summary = summarize_live_tool_history(request)
        except Exception as exc:
            self.raw_summary = ""
            self.error_code = compact_exception_code(exc)
        finally:
            self.wall_ms = max(0, int((time.monotonic() - started) * 1000))
            self.settled.set()


# 函数用途: 由会话线程与本次请求/尝试身份组成预先摘要的 owner；没有会话线程时返回 None。
def _live_compact_flight_owner(params: object) -> tuple[str, str, str] | None:
    from ..conversation.authority import AGENT_THREAD_ID_ATTR

    attrs = getattr(params, "task_attributes", None)
    attrs = attrs if isinstance(attrs, dict) else {}
    thread_id = str(attrs.get(AGENT_THREAD_ID_ATTR) or attrs.get("conversation_thread_id") or "").strip()
    if not thread_id:
        return None
    return thread_id, str(getattr(params, "request_id", "") or ""), str(getattr(params, "attempt_id", "") or "")


# LLM: 本轮已提交 Compact 的两项内存事实：适用摘要视图对象（提交后整体替换）与运行时代次投影；任一变化即新周期。
# 函数用途: 取当前回合的 Compact 周期标记。
def _live_compact_local_marker(params: ToolLoopExecuteParams) -> tuple[object, str]:
    return params.compact_context, conversation_runtime_state_section(params)


# 函数用途: 判断两个周期标记是否属于同一 Compact 周期。
def _live_compact_marker_matches(left: tuple[object, str], right: tuple[object, str]) -> bool:
    return left[0] is right[0] and left[1] == right[1]


# 函数用途: 取本次提交要使用的摘要基础检查点（与 _commit_native_ir_generation 同一来源）。
def _live_compact_summary_base_id(params: ToolLoopExecuteParams) -> str | None:
    return params.compact_context.view.checkpoint_id if params.compact_context is not None else None


# LLM: 工具循环入口登记 owner；同一 owner 嵌套进入时计数，最后一次退出才结束该 owner 的预先摘要。
# 函数用途: 开启本工具循环允许预先摘要的生命周期，返回 owner（没有会话线程时为 None）。
def _open_live_compact_flights(params: ToolLoopExecuteParams) -> tuple[str, str, str] | None:
    owner = _live_compact_flight_owner(params)
    if owner is not None:
        with _LIVE_COMPACT_FLIGHTS_LOCK:
            _LIVE_COMPACT_FLIGHT_OWNERS[owner] = _LIVE_COMPACT_FLIGHT_OWNERS.get(owner, 0) + 1
    return owner


# LLM: 回合结束（正常收口、/stop、中断、异常、生成器关闭）都经工具循环 finally 到这里：取消并撤销本 owner 仍持有的
#   预先摘要，不等待后台线程；收尾自身的错误只记调试日志，不能盖掉原结果或原异常。
# 函数用途: 结束本工具循环的预先摘要生命周期。
def _close_live_compact_flights(owner: tuple[str, str, str] | None) -> None:
    if owner is None:
        return
    try:
        with _LIVE_COMPACT_FLIGHTS_LOCK:
            remaining = _LIVE_COMPACT_FLIGHT_OWNERS.get(owner, 0) - 1
            if remaining > 0:
                _LIVE_COMPACT_FLIGHT_OWNERS[owner] = remaining
                return
            _LIVE_COMPACT_FLIGHT_OWNERS.pop(owner, None)
            flight = _LIVE_COMPACT_FLIGHTS.get(owner[0])
            if flight is None or flight.owner != owner:
                return
            del _LIVE_COMPACT_FLIGHTS[owner[0]]
        _finish_live_compact_flight(flight, "turn_end")
    except Exception:
        _LOGGER.debug("live compact precompute cleanup failed", exc_info=True)


# LLM: 起点只取既有策略值：请求越过 trigger_tokens - recent_tail_tokens 时冻结当时全部历史；此后到触发线前长出的部分
#   正是同步 Compact 要保留的近期尾部，触发时原样保留。每个 Compact 周期（同一 owner、同一周期标记）至多判定一次；
#   只在工具循环生命周期内、持久绑定的会话线程上启动。任何异常都只放弃预先摘要，不影响本次请求。
# 函数用途: 请求接近 Compact 触发线时为当前稳定前缀启动后台预先摘要。
def _maybe_start_live_compact_flight(
    agent: object,
    params: ToolLoopExecuteParams,
    prompt: str,
    policy: object,
    *,
    before_tokens: int,
    limit: int,
) -> None:
    try:
        if not getattr(policy, "allow_persistent_apply", False) or limit != int(policy.trigger_tokens or 0):
            return
        if before_tokens < limit - max(1, int(policy.recent_tail_tokens or 0)):
            return
        owner = _live_compact_flight_owner(params)
        if owner is None:
            return
        marker = _live_compact_local_marker(params)
        with _LIVE_COMPACT_FLIGHTS_LOCK:
            if owner not in _LIVE_COMPACT_FLIGHT_OWNERS:
                return
            current = _LIVE_COMPACT_FLIGHTS.get(owner[0])
            if current is not None:
                if current.owner != owner and current.owner in _LIVE_COMPACT_FLIGHT_OWNERS:
                    return
                if current.owner == owner and _live_compact_marker_matches(current.marker, marker):
                    return
                del _LIVE_COMPACT_FLIGHTS[owner[0]]
        if current is not None:
            _finish_live_compact_flight(current, "superseded")
        flight = _LiveCompactFlight(owner, marker)
        flight.declined = _prepare_live_compact_flight(agent, params, prompt, policy, flight, before_tokens=before_tokens)
        with _LIVE_COMPACT_FLIGHTS_LOCK:
            registered = owner in _LIVE_COMPACT_FLIGHT_OWNERS and owner[0] not in _LIVE_COMPACT_FLIGHTS
            if registered:
                _LIVE_COMPACT_FLIGHTS[owner[0]] = flight
        if not registered or flight.declined:
            _log_live_compact_flight(flight, "declined", flight.declined or "superseded")
            return
        _launch_live_compact_flight(flight)
    except Exception:
        _LOGGER.debug("live compact precompute skipped", exc_info=True)


# LLM: 资格与同步路径一致：未锁存降级、可解析持久绑定（熔断打开等错误只放弃预先摘要，不记失败）、地板低于恢复目标、
#   语义摘要开启且至少两条工具结果。全部在前台线程读取并冻结：深拷贝历史交给 worker，原 IR 项引用只用于触发时逐项核对。
# 函数用途: 冻结预先摘要的前缀与绑定，返回不预先摘要的原因（空串表示可以启动）。
def _prepare_live_compact_flight(
    agent: object,
    params: ToolLoopExecuteParams,
    prompt: str,
    policy: object,
    flight: _LiveCompactFlight,
    *,
    before_tokens: int,
) -> str:
    from ..conversation.live_tool_compact import resolve_live_tool_compact_binding
    from .tool_ir_history import tool_pair_retirement_plan

    if params.compact_degradation_latched:
        return "degraded"
    try:
        binding = resolve_live_tool_compact_binding(
            agent,
            task_attributes=params.task_attributes,
            policy=policy,
            compact_context=params.compact_context,
        )
    except Exception:
        return "binding_unavailable"
    if binding is None:
        return "turn_local"
    if str(binding.thread.thread_id) != flight.thread_id:
        return "thread"
    if _native_compact_floor_tokens(agent, params, prompt) >= max(1, int(policy.recovery_target_tokens or 0)):
        return "floor"
    source_items = tuple(params.tool_ir_history)
    history = deepcopy(list(source_items))
    covered = frozenset(entry.identity for entry in tool_pair_retirement_plan(history).entries)
    previous_summary = _live_compact_previous_summary(params, binding)
    request = _native_live_summary_request(
        agent,
        params,
        history,
        previous_summary=previous_summary,
        provider_prompt=prompt,
        provider_outcome=flight.provider_outcome,
        interrupt_check=flight.interrupted,
        precomputed=True,
    )
    if request is None or len(covered) <= 1:
        return "summary_unavailable"
    flight.scope = binding.scope
    flight.compact_generation = max(0, int(getattr(binding.thread, "compact_generation", 0) or 0))
    flight.summary_base_checkpoint_id = _live_compact_summary_base_id(params)
    flight.previous_summary = previous_summary
    flight.backend = getattr(agent, "backend", None)
    flight.source_items = source_items
    flight.covered = covered
    flight.snapshot_tokens = before_tokens
    flight.token = getattr(params, "cancellation_token", None)
    flight.request = request
    return ""


# LLM: 复用辅助模型调用的停泊工作池与后台关停登记；回合取消令牌（显式取消的宿主令牌）直接取消预先摘要。
#   启动失败只把本周期记为不预先摘要，触发线照原同步路径执行。
# 函数用途: 把已冻结的预先摘要交给 MODEL_CALL_POOL 执行。
def _launch_live_compact_flight(flight: _LiveCompactFlight) -> None:
    from ..common.cancellation import CancellationToken
    from ..concurrency.work_item_pool import MODEL_CALL_POOL
    from ..conversation import background_shutdown

    try:
        flight.worker = MODEL_CALL_POOL.prepare(flight.run, context=copy_context())
        if isinstance(flight.token, CancellationToken):
            scope = ExitStack()
            scope.enter_context(flight.token.register_callback(flight.cancel))
            flight.token_scope = scope
        background_shutdown.start_background_model_work_item(flight.worker)
    except Exception:
        flight.declined = "start_failed"
        flight.cancel()
        flight.close()
        _LOGGER.debug("live compact precompute start failed", exc_info=True)
        return
    _log_live_compact_flight(flight, "started", "")


# LLM: 触发线处只认同一 owner 的预先摘要：线程、范围、Compact 代次、本轮周期标记、摘要基础、模型后端、冻结前缀
#   （逐项同一 IR 对象，之后没有新的用户输入）与覆盖四元身份全部仍成立才采用，否则丢弃并走原同步摘要。仍在运行时
#   只在绑定成立后等待；预先摘要失败、为空或被取消只丢弃候选，不记熔断、不发失败进度。
#   供应商超限的强制路径一律走同步摘要。
# 函数用途: 取出并核验本线程的预先摘要，可用时返回原始摘要正文并登记覆盖范围，否则返回空串。
def _precomputed_live_compact_summary(
    agent: object,
    params: ToolLoopExecuteParams,
    binding: object | None,
    previous_summary: str,
    provider_outcome: list[dict[str, object]] | None,
) -> str:
    use = _LIVE_COMPACT_SUMMARY_USE.get()
    owner = _live_compact_flight_owner(params)
    if use is None or binding is None or owner is None:
        return ""
    with _LIVE_COMPACT_FLIGHTS_LOCK:
        flight = _LIVE_COMPACT_FLIGHTS.get(owner[0])
        if flight is None or flight.owner != owner:
            return ""
        del _LIVE_COMPACT_FLIGHTS[owner[0]]
    try:
        reason = flight.declined or (
            "forced" if use.forced else _live_compact_flight_mismatch(agent, params, binding, flight, previous_summary)
        )
    except Exception:
        # 核对本身出错只放弃候选，由原同步路径按今天的合同处理同一状态，不能在这里计成 Compact 失败。
        _LOGGER.debug("live compact precompute validation failed", exc_info=True)
        reason = "validation_failed"
    if reason:
        _finish_live_compact_flight(flight, reason)
        return ""
    wait_ms = _await_live_compact_flight(params, flight)
    reason = "cancelled" if flight.cancelled.is_set() else flight.error_code or ("" if flight.raw_summary else "empty")
    if reason:
        _finish_live_compact_flight(flight, reason)
        return ""
    _finish_live_compact_flight(flight, "consumed")
    if provider_outcome is not None:
        provider_outcome.extend(flight.provider_outcome)
    use.source, use.covered, use.stats = "precomputed", flight.covered, flight.stats
    use.wall_ms, use.wait_ms = flight.wall_ms, wait_ms
    return flight.raw_summary


# 函数用途: 逐项核对预先摘要的绑定，返回第一个不一致项的原因码（空串表示全部一致）。
def _live_compact_flight_mismatch(
    agent: object,
    params: ToolLoopExecuteParams,
    binding: object,
    flight: _LiveCompactFlight,
    previous_summary: str,
) -> str:
    from .tool_ir_history import tool_pair_retirement_plan

    if str(binding.thread.thread_id) != flight.thread_id:
        return "thread"
    if binding.scope != flight.scope:
        return "scope"
    if max(0, int(getattr(binding.thread, "compact_generation", 0) or 0)) != flight.compact_generation:
        return "generation"
    if not _live_compact_marker_matches(flight.marker, _live_compact_local_marker(params)):
        return "generation"
    if (_live_compact_summary_base_id(params) != flight.summary_base_checkpoint_id
            or previous_summary != flight.previous_summary):
        return "summary_base"
    if getattr(agent, "backend", None) is not flight.backend:
        return "model"
    history = params.tool_ir_history
    frozen_count = len(flight.source_items)
    if len(history) < frozen_count or any(
        current is not frozen for current, frozen in zip(history, flight.source_items)
    ):
        return "source"
    # 冻结之后到达的用户输入（运行中插话等）候选摘要没有看到；采用后摘要排在它之后，会把旧计划当成最新状态，
    #   所以放弃候选，由原同步摘要连同这条输入一起摘要。
    if any(isinstance(item, tool_ir.UserTurn) for item in history[frozen_count:]):
        return "source"
    if not flight.covered <= {entry.identity for entry in tool_pair_retirement_plan(history).entries}:
        return "source"
    return ""


# LLM: 前台只在绑定核对通过后等待已领先启动的预先摘要；登记本线程中断唤醒、回合取消令牌回调与工作项结算回调，
#   等待前归还闲置 SQLite 作用域连接。被停止时取消预先摘要并照原合同抛出 InterruptedError。
#   不另设等待上限：预先摘要受它自己的供应商首包与流护栏约束，和同步摘要调用相同。可见正文出现前（推理阶段、
#   非流式后端）模型账没有首个事件，不能据此放弃仍健康的预先摘要。
# 函数用途: 可中断地等待预先摘要结束，返回前台实际等待的毫秒数。
def _await_live_compact_flight(params: ToolLoopExecuteParams, flight: _LiveCompactFlight) -> int:
    if flight.finished():
        return 0
    from ..common.cancellation import CancellationToken
    from ..concurrency.interrupt import register_interrupt_wakeup
    from ..io.sqlite_scope import release_idle_scope_connections

    started = time.monotonic()
    wake = Event()
    token = getattr(params, "cancellation_token", None)
    interrupt_check = partial(_native_compact_interrupted, params)
    try:
        with ExitStack() as stack:
            stack.enter_context(register_interrupt_wakeup(wake))
            if isinstance(token, CancellationToken):
                stack.enter_context(token.register_callback(wake.set))
            flight.worker.add_settled_callback(wake.set)
            release_idle_scope_connections()
            while not flight.finished():
                raise_if_compact_interrupted(interrupt_check)
                wake.wait()
                wake.clear()
    except BaseException:
        _finish_live_compact_flight(flight, "interrupted")
        raise
    return max(0, int((time.monotonic() - started) * 1000))


# LLM: 未被采用的结局都先取消（运行中中断工作项、未开始直接取消）再撤销令牌回调；记录只含类型码与数字。
# 函数用途: 结束一份预先摘要的登记责任并输出一条结构化记录。
def _finish_live_compact_flight(flight: _LiveCompactFlight, reason: str) -> None:
    if reason != "consumed":
        flight.cancel()
    flight.close()
    _log_live_compact_flight(flight, "consumed" if reason == "consumed" else "discarded", reason)


# 函数用途: 输出预先摘要生命周期记录；未启动 worker 的周期判定只记调试级别。
def _log_live_compact_flight(flight: _LiveCompactFlight, event: str, reason: str) -> None:
    settled = flight.settled.is_set()
    _LOGGER.log(
        logging.INFO if flight.worker is not None else logging.DEBUG,
        "live compact precomputed summary %s",
        event,
        extra={"compact_live_precompute": {
            "event": event,
            "reason": reason,
            "thread_id": flight.thread_id,
            "request_id": flight.owner[1],
            "covered_pairs": len(flight.covered),
            "snapshot_tokens": flight.snapshot_tokens,
            "finished": settled,
            "wall_ms": flight.wall_ms if settled else None,
            "error_code": flight.error_code if settled else "",
        }},
    )


# LLM: Text history must use the same applied summary as source hiding; injections remain a copy,
# append current Goal facts without mutating the original seed/message containers.
# 函数用途: 按本次摘要视图组装文本历史、投递要求与本轮 Goal 归属，前后台和原生工具协议共用。
def _runtime_injections_with_delivery_contract(params: ToolLoopExecuteParams, *, agent: object | None = None) -> list[InjectionValue]:

    injections = list(params.runtime_injections)
    if not native_tool_use_active(params):
        conversation = _text_conversation_history_section(
            params.conversation_history_seed,
            compact_context=params.compact_context,
        )
        if conversation:
            injections.append(conversation)
        runtime_state = conversation_runtime_state_section(params)
        if runtime_state:
            injections.append(runtime_state)
    delivery = render_delivery_contract_section(params.delivery_contract) if isinstance(params.delivery_contract, dict) else None
    receipt = background_public_receipt.public_receipt_contract_prompt(params) or None
    goal_scope = None
    if agent is not None:

        goal_scope = goal_prompting.current_goal_scope_prompt(agent, params) or None
    # 原 base/recovery 位置不动；每个宿主来源保存完整值，None 只撤回该来源的可用快照。
    injections.extend((RuntimeInjectionFragment(delivery, RUNTIME_DELIVERY_CONTRACT_SOURCE),
                       RuntimeInjectionFragment(receipt, RUNTIME_PUBLIC_RECEIPT_SOURCE),
                       RuntimeInjectionFragment(goal_scope, RUNTIME_GOAL_SOURCE)))
    return injections if native_tool_use_active(params) else list(runtime_injection_texts(injections))


# LLM: Text protocol renders the same already-bounded seed once without reloading the transcript,
# but selects the explicit applied summary when present; role labels and prose never become
# lifecycle, routing, completion or coverage authority. A read-only seed source resolves here.
# 函数用途: 给文本模型补回本次真正适用的摘要和原有历史消息，缺少视图时沿原线程路径；只读来源在此解析。
def _text_conversation_history_section(seed: object, *, compact_context: object = None) -> str:
    if seed is None:
        return ""
    from ..conversation.compact_summary_view import AppliedCompactContext

    if compact_context is not None and not isinstance(compact_context, AppliedCompactContext):
        raise TypeError("Compact 应用上下文类型无效")
    summary = str(
        compact_context.view.summary
        if compact_context is not None else getattr(seed, "compact_summary", "") or ""
    ).strip()
    generation = max(0, int(
        compact_context.view.generation
        if compact_context is not None else getattr(seed, "compact_generation", 0) or 0
    ))
    from ..conversation.history_seed import seed_text_messages

    # 只读来源在文本准备边界解析成与具体种子相同的 (role, content) 序列。
    messages = seed_text_messages(seed)
    if not summary and not messages:
        return ""
    lines = [
        "# Conversation Transcript",
        "- 以下内容来自同一会话中已经结束的历史轮次，不是本轮新指令；当前 User Task 始终优先。",
    ]
    if summary:
        lines.extend(
            [
                f"## Earlier Conversation Summary (generation {generation})",
                summary,
            ]
        )
    if messages:
        lines.append("## Recent Conversation History")
        for item in messages:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                continue
            role = str(item[0] or "").strip().lower()
            content = str(item[1] or "")
            if role in {"user", "assistant"} and content:
                lines.append(
                    f"- {role}: {json.dumps(content, ensure_ascii=False)}"
                )
    return "\n".join(lines)


# LLM: 每次外层采样尝试都在瞬断包装器内重新选择业务或回执参数：真实业务请求先按原顺序构建完整 prompt，
# 再由请求宿主准备同次上下文并核对子代理首请求与主会话候选；内部超限重试绑定该次采用的参数。只有宿主
# 在首次 HTTP 前抛出的 typed 拒绝可退回同一次尝试的原参数与原 prompt，之后错误原样上抛。返回具名结果，
# params 是实际产出 response 的循环参数；回执不扩展执行权，也不撤回已有粘性工具Schema。
# 同一次模型请求的瞬断重试若宿主已提交恢复候选，直接复用该候选，不在旧参数上 build、回收或注入插话；
# 选模仍在每次尝试内重新进行。主选包与 child 已授权入口只在真实业务首轮 build/capture 前准备，不进入回执/预览或已提交恢复候选。
# LLM: 首片委派准备经原宿主创建服务；根表达零工具，只有 canonical OPEN 孩子申请可投影原父级裁决工具。
# 函数用途: 单调时钟拆分组装和请求准备，仅向支持观察参数的回调传计时，保持原恢复和输入确认合同。
def next_tool_loop_model_response(
    agent, params: ToolLoopExecuteParams, tool_rounds: int,
) -> ModelTurnRequest:
    return finish_immediate_steps(next_tool_loop_model_response_steps(agent, params, tool_rounds, park=False))


def next_tool_loop_model_response_steps(
    agent, params: ToolLoopExecuteParams, tool_rounds: int, *, park: bool = True,
):

    def request_steps(
        agent_arg,
        model_params_arg: ToolLoopExecuteParams,
        tool_rounds_arg: int,
        *,
        first_prompt: str | None = None,
        timings: Mapping[str, float] | None = None,
    ):
        call_kwargs: dict[str, object] = {}
        if first_prompt is not None:
            call_kwargs["first_prompt"] = first_prompt
        if timings:
            call_kwargs.update(timings)
        if park:
            return (yield from _request_tool_loop_model_response_steps(
                agent_arg, model_params_arg, tool_rounds_arg, **call_kwargs,
            ))
        return _request_tool_loop_model_response(
            agent_arg, model_params_arg, tool_rounds_arg, **call_kwargs,
        )

    request_prepare_started_at = time.monotonic()
    assembly_duration = 0.0
    assembly_started_at = request_prepare_started_at
    committed = model_request_selection.committed_request_selection(agent, params)
    if committed is not None:
        # 恢复候选已提交：重试原样复用，旧请求不再发送；新插话留到下一轮由新参数送出。
        prepared, prompt = committed
    else:
        params = selection_refresh.refresh_selected_model(agent, params)
        _discard_stale_natural_reply_for_pending_turn_input(agent, params)

        if tool_rounds == 0:
            im_delegation.prepare_dispatch_ack(params)
        model_params = natural_user_reply_model_params(params)
        if model_params is not params:
            prompt, response = yield from request_steps(
                agent, model_params, tool_rounds,
                timings=supported_request_timings(_request_tool_loop_model_response, assembly_started_at=assembly_started_at),
            )
            return ModelTurnRequest(prompt, response, params)
        if tool_rounds == 0:

            params = im_delegation.prepare_delegated_execution(agent, params) or params
            model_params = natural_user_reply_model_params(params)
            if model_params is not params:
                prompt, response = yield from request_steps(
                    agent, model_params, tool_rounds,
                    timings=supported_request_timings(_request_tool_loop_model_response, assembly_started_at=assembly_started_at),
                )
                return ModelTurnRequest(prompt, response, params)
            package_selection_runtime.prepare_capability_package_selection(agent, params)
            method_carry.prepare_conversation_method_carry(agent, params)
            subagent_package_entries.prepare_subagent_package_entries(agent, params)
        assembly_started_at = time.monotonic()
        prompt = build_tool_loop_prompt(agent, params)
        assembly_duration = time.monotonic() - assembly_started_at
        if park:
            prepared, prompt = yield from _prepare_request_context_steps(agent, params, prompt)
        else:
            prepared, prompt = model_request_selection.prepare_request_context(agent, params, prompt)
    baseline, baseline_prompt = model_selection.select_first_request_model(agent, prepared, prompt)
    selected, selected_prompt = model_request_selection.select_request_model(agent, baseline, baseline_prompt)
    assembly_started_at = time.monotonic() - assembly_duration
    timings = supported_request_timings(_request_tool_loop_model_response, assembly_started_at=assembly_started_at,
                                       request_prepare_started_at=request_prepare_started_at)
    try:
        prompt, response = yield from request_steps(
            agent, selected, tool_rounds, first_prompt=selected_prompt, timings=timings,
        )
        return ModelTurnRequest(prompt, response, selected)
    except model_request_selection.ModelRequestSelectionRejected:
        # 宿主只在候选首次发送前拒绝；撤销候选后沿同一次准备的原参数与原 prompt 执行一次。
        model_request_selection.reject_request_selection(agent, selected)
        prompt, response = yield from request_steps(
            agent, baseline, tool_rounds, first_prompt=baseline_prompt, timings=timings,
        )
        return ModelTurnRequest(prompt, response, baseline)


_ORIGINAL_PREPARE_REQUEST_CONTEXT = model_request_selection.prepare_request_context


def _prepare_request_context_steps(agent: object, params: object, prompt: str):
    """允许 Gateway 停泊执行路径把恢复压缩的辅助模型等待交还原调度器。"""
    if model_request_selection.prepare_request_context is _ORIGINAL_PREPARE_REQUEST_CONTEXT:
        from ..gateway_model_observation import GatewayModelObservation

        host = model_request_selection._HOST.get()
        recovery = getattr(host, "compact_recovery", None)
        if (
            isinstance(host, GatewayModelObservation)
            and type(host).prepare_request is GatewayModelObservation.prepare_request
            and "prepare_request" not in host.__dict__
            and recovery is not None
            and not getattr(recovery, "consumed", False)
            and callable(getattr(recovery, "prepare_request_steps", None))
        ):
            prepared, prompt = yield from recovery.prepare_request_steps(agent, params, prompt, park=True)
            if host.adoption is not None and getattr(recovery, "resolved_input", None) is not None:
                host.adoption.prompt_input = recovery.resolved_input.prompt_input
                if getattr(recovery, "committed", False):
                    host.adoption.thread = replace(
                        host.adoption.thread,
                        compact_generation=recovery.committed_thread.compact_generation,
                    )
            return prepared, prompt
    return model_request_selection.prepare_request_context(agent, params, prompt)


# LLM: 固定同一份参数完成原请求周期；首发可复用已准备的 prompt，超限重试照原方式重建，prompt/response 成对。
# 主请求与回执均不撤回线程已加载Schema，当前授权仍由原工具快照约束。
# 函数用途: 用一致单调时钟计量每次请求准备，重建重置起点，不把上次模型等待计入组装。
def _request_tool_loop_model_response(
    agent,
    model_params: ToolLoopExecuteParams,
    tool_rounds: int,
    *,
    first_prompt: str | None = None,
    assembly_started_at: float = 0.0,
    request_prepare_started_at: float = 0.0,
) -> tuple[str, ModelResponse]:
    return finish_immediate_steps(_request_tool_loop_model_response_steps(
        agent, model_params, tool_rounds, first_prompt=first_prompt,
        assembly_started_at=assembly_started_at, request_prepare_started_at=request_prepare_started_at, park=False,
    ))


def _request_tool_loop_model_response_steps(
    agent,
    model_params: ToolLoopExecuteParams,
    tool_rounds: int,
    *,
    first_prompt: str | None = None,
    assembly_started_at: float = 0.0,
    request_prepare_started_at: float = 0.0,
    park: bool = True,
):

    started_box = [assembly_started_at or time.monotonic()]
    prepare_box = [request_prepare_started_at or started_box[0]]

    # LLM: 每次恢复后重新计时，不复用压缩前或注入账本的时钟。
    # 函数用途: 生成重试prompt并重新设置本次准备和组装起点。
    def _rebuild_with_timer() -> str:
        started_box[0] = prepare_box[0] = time.monotonic()
        return build_tool_loop_prompt(agent, model_params)

    # LLM: 只借当前线程、本次准备开始后的实际计时；无观测时保留未知，不伪造零耗时。
    # 函数用途: 为真实生成传递纯组装与总准备起点及前置工作耗时。
    def _generate_prepared(prompt):

        generate_started = time.monotonic()
        memo = context_estimate_cache.estimate_memo_for(model_params)
        phase = memo.prompt_timings() if memo is not None else None
        phase = phase if phase is not None and phase["started_at"] >= prepare_box[0] else {}
        assembly_start = time.monotonic() - phase["assembly_ms"] / 1000 if phase else started_box[0]
        request = ModelGenerateParams(
            agent=agent, params=model_params, prompt=prompt, tool_rounds=tool_rounds,
            context_assembly_started_at=assembly_start, request_prepare_started_at=prepare_box[0],
            pre_call_housekeeping_ms=phase.get("pre_call_housekeeping_ms"),
            supervision_sweep_ms=phase.get("supervision_sweep_ms"),
            assembly_ms=phase.get("assembly_ms"), generate_started_at=generate_started)
        return generate_model_response_steps(request) if park else generate_model_response(request)

    request_options = dict(
        build_prompt=_rebuild_with_timer if first_prompt is None else _prebuilt_prompt_first(first_prompt, _rebuild_with_timer),
        generate_response=_generate_prepared,
        restore_rejected_input=partial(
            restore_injected_turn_input_for_provider_retry, agent, model_params
        ),
        recover_context=lambda prompt: _ptl_reclaim_oldest(agent, model_params, prompt=prompt),
        # 单轮 PTL 自救重试次数是内部容错参数，用具名常量（2026-09-28 参数减量）。
        read_overflow_retry_limit=lambda: ptl_retry.DEFAULT_PTL_RETRY_MAX_COUNT,
    )
    if park:
        return (yield from request_model_response_steps(**request_options))
    return request_model_response(**request_options)


# LLM: 已准备 prompt 只能用于本请求周期的第一次发送，之后每次都经原 build 重建，不跨请求周期缓存。
# 函数用途: 生成一次性复用首发 prompt 的组装回调，避免选模后重复准备同一请求。
def _prebuilt_prompt_first(prompt: str, rebuild: Callable[[], str]) -> Callable[[], str]:
    pending = [prompt]

    # LLM: 首次调用取走已准备 prompt，之后只委托原 build；不保存其它状态。
    # 函数用途: 按调用次序返回首发 prompt 或新组装的 prompt。
    def build() -> str:
        return pending.pop() if pending else rebuild()

    return build


# LLM: 原pending槽只拥有表达阶段；核对原输入回调和typed取消，再核对调用用途；不执行工具或恢复持久seal。
# 函数用途: 收口原零工具回复，过期输入草稿有界重写，后台公开修复合回内部执行结果。
def _natural_user_reply_step(
    agent,
    params: ToolLoopExecuteParams,
    response: ModelResponse,
) -> tuple[str, ModelResponse]:
    if pending_natural_user_reply(params) is None:
        return "normal", response
    if response.runtime_status in {'cancelled', 'aborted'}:
        discard_pending_natural_user_reply(params)
        return 'finish', response

    input_verdict, response = reconcile_input_wait_reply(agent, params, response)
    if input_verdict == 'finish':
        return 'finish', response
    if input_verdict == 'changed':
        if retry_natural_user_reply(params, rejection_reason='input_state_changed'):
            return 'retry', response
        return 'finish', finish_natural_user_reply(params, response, accepted=False, rejection_reason='input_state_changed')
    if pending_natural_user_reply(params).get("kind") == "background_final_receipt":
        from .tool_loop.background_public_receipt import finish_background_receipt_repair

        accepted = not natural_user_reply_rejection_reason(response, pending_natural_user_reply(params))
        discard_pending_natural_user_reply(params)
        return "finish", finish_background_receipt_repair(params, response, accepted=accepted)
    from .model.response_provenance import response_provenance_error

    if origin_error := response_provenance_error(params, response, purposes=("natural_user_reply",)):
        discard_pending_natural_user_reply(params)
        return "finish", replace(response, text="", runtime_status="failed", runtime_reason=origin_error,
                                 runtime_source="model_response_provenance")
    rejection_reason = natural_user_reply_rejection_reason(
        response,
        pending_natural_user_reply(params),
    )
    accepted = not rejection_reason
    if not accepted and retry_natural_user_reply(
        params,
        rejection_reason=rejection_reason,
        response=response,
    ):
        return "retry", response
    return "finish", finish_natural_user_reply(
        params,
        response,
        accepted=accepted,
        rejection_reason=rejection_reason,
    )


# LLM: Native overflow must enter the checkpoint/CAS path; only text protocol keeps the legacy
# proportional body trim because it has no native call/result pairs to persist.
# 函数用途: 按协议处理供应商超限；原生历史记入 canonical Compact，文字历史按原比例缩短。
def _ptl_reclaim_oldest(
    agent,
    params: ToolLoopExecuteParams,
    *,
    prompt: object = "",
) -> bool:
    from .tool_context.ptl_retry import reclaim_oldest_tool_results_for_ptl

    if native_tool_use_active(params):
        return _fit_native_ir_to_shared_budget(
            agent,
            params,
            prompt or "",
            force=True,
        ) > 0
    return reclaim_oldest_tool_results_for_ptl(params.tool_context) > 0


# LLM: 执行期间暂存本轮参数，并在finally恢复先前值；实际调用沿原追踪及权限链执行。
# 函数用途: 在正确工具轮上下文中运行一条工具调用。
def execute_one_tool_call(agent, request: ToolCallExecuteParams):
    request = replace(request, params=capability_refresh.refresh_subagent_capabilities(agent, request.params, tool_name=request.call.tool_name))
    sentinel = object()
    previous = getattr(agent, "_current_tool_loop_params", sentinel)
    agent._current_tool_loop_params = request.params
    try:
        return _execute_scoped_tool_call(agent, request)
    finally:
        _restore_tool_loop_params(agent, previous, sentinel)


# LLM: 构造结构化运行请求并登记开始事件，执行权限仍由原工具追踪执行器校验。
# 函数用途: 将单个规范工具调用交给已有运行链。
def _execute_scoped_tool_call(agent, request: ToolCallExecuteParams):
    call = request.call
    runtime_request = ToolCallRuntimeRequest(agent, request, call)
    trace_runner_tool_call_started(runtime_request.trace_request)
    return execute_traced_tool_call(runtime_request)


# LLM: 精确恢复调用前属性；原本不存在则删除临时值，不遗留跨轮状态。
# 函数用途: 清理单次工具执行的临时参数绑定。
def _restore_tool_loop_params(agent, previous: object, sentinel: object) -> None:
    if previous is sentinel:
        try:
            delattr(agent, "_current_tool_loop_params")
        except AttributeError:
            pass
        return
    agent._current_tool_loop_params = previous


# LLM: 只续租本进程已持有的attempt执行锁，代次失配或存储失败不授予新权力，沿原路径静默跳过。
# 函数用途: 防止长工具轮的合法执行租约自然过期。
def _renew_exec_lock_if_held(agent, params: ToolLoopExecuteParams) -> None:
    """R1-03 工具循环每轮续租执行权锁（lease 60s，fail-silent）。

    锁语义：create_attempt 已原子取得 scope=attempt-exec:{agent_run_id}；
    工具轮跨时可能超过 lease，必须续租，否则发现层/另一进程会误判
    worker 死亡而接管（kill-9 接管至多一次的代价前提是活 worker 一直在续）。
    同进程内换代（compact/续跑轮）= 同一 worker 续跑，CAS 自然命中；
    已被接管（holder/generation 失配）→ renew CAS 拒，静默跳过——
    旧 worker 的 settle 自会被 stale_attempt 闸拦住，不靠 renew 兜。
    """
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    run_id = str(getattr(params, "run_id", "") or "")
    attempt_id = str(getattr(params, "attempt_id", "") or "")
    if repo is None or not run_id or not attempt_id:
        return
    try:
        row = repo.agent_run_for_run_id(run_id)
        if row is None:
            return
        scope = exec_lock_scope(str(row["agent_run_id"]))
        lock = repo.lock_for_scope(scope)
        if lock is None:
            return  # 无锁（LOCAL_UNMANAGED/未建执行权）→ 无需续租
        repo.renew_lock(
            canonical_scope=scope,
            holder_instance=repo.instance_id,
            attempt_id=attempt_id,
            attempt_generation=int(lock["attempt_generation"]),
        )
    except Exception:  # noqa: BLE001 续租失败绝不反噬执行路径
        pass


# LLM: 仅当旧自然回复与未处理输入同时存在时丢弃旧展示回复，不确认或消费新输入。
# 函数用途: 避免把新任务输入留在只展示回执的回合中。
def _discard_stale_natural_reply_for_pending_turn_input(agent, params: ToolLoopExecuteParams) -> bool:
    """Keep task input out of the presentation-only receipt round."""
    if pending_natural_user_reply(params) is None or not has_pending_turn_input(agent, params):
        return False
    return discard_pending_natural_user_reply(params)


# LLM: 结构化兜底：同一回合里因"有待处理输入"把最终回复作废的次数有硬上限。正常路径下每次作废都会
#   把输入注入本回合，下一轮就不再作废；一旦判据出问题（真实链路上 available 与 claim 判定不一致），
#   这里会无限重来——3.2 秒 88 次模型调用。到上限就停，并留下结构化结束原因，绝不无限循环。
PENDING_TURN_INPUT_INVALIDATION_COUNT = 8
PENDING_TURN_INPUT_LIMIT_REASON = "pending_turn_input_invalidation_limit"


# LLM: 当本轮已无待处理输入，或下一轮真正成功 claim/注入了待处理输入时，说明上一轮作废已正常推进，
#   必须清空连续作废计数，避免长会话里跨几十轮散落出现的合法插话/后台事件累计撞上连续死循环上限。
# 函数用途: 重置同一回合内"有待处理输入但未能消费"的连续作废计数。
def _reset_pending_turn_input_invalidations(params: ToolLoopExecuteParams) -> None:
    state = getattr(params, "live_archive_state", None)
    if isinstance(state, dict):
        state.pop("_pending_turn_input_invalidations", None)


# LLM: 原邮箱判据为准；无输入时重置连续作废计数，有输入仅丢旧自然回复，不擅自提交下一轮。
# 函数用途: 判断待处理输入是否使旧最终回复失效。
def _pending_turn_input_invalidates_response(agent, params: ToolLoopExecuteParams) -> bool:
    if not has_pending_turn_input(agent, params):
        _reset_pending_turn_input_invalidations(params)
        return False
    discard_pending_natural_user_reply(params)
    return True


# LLM: 作废计数存本轮 volatile 状态，随回合销毁；达到上限后本函数返回 True，主循环据此结构化收尾。
# 函数用途: 累计同一回合内"有待处理输入"导致的作废次数，超过上限时报告应该停止。
def _pending_turn_input_invalidation_exhausted(params: ToolLoopExecuteParams) -> bool:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return False
    count = int(state.get("_pending_turn_input_invalidations") or 0) + 1
    state["_pending_turn_input_invalidations"] = count
    return count > PENDING_TURN_INPUT_INVALIDATION_COUNT




# LLM: 本入口直接调用既有采样、工具和记账函数；每次调用独占计数与 params，只从模型轮具名结果显式换用采用后的参数。
# 裁决顺序须同步核对中断、续跑和工具循环测试；返回具名结果，调用方从 result.params 取最终参数。
#   收口时只读取当前空正文预算形成诊断；原待输入失效上限清除公开text/工具，保留原块与pending事实，不加采样。
#   原continue/break/工具分支直接判断，先前的子代理等待和必要回复队列顺序不变。
# LLM: 长度前缀只活在当前循环；finally 覆盖中断、供应商异常和旁路终态，未交付候选必须登记排除并消费。
#   外层持有交付确认权；独立decision调用仍在它自己的同步返回边界记账。
# 函数用途: 执行主子共用工具循环并带出只读诊断，仍按原响应、中断和预算推进。
def execute_tool_loop(agent, params: ToolLoopExecuteParams) -> ToolLoopRunResult:
    return finish_immediate_steps(execute_tool_loop_steps(agent, params, park=False))


def execute_tool_loop_steps(agent, params: ToolLoopExecuteParams, *, park: bool = True):
    initial_params = params
    final_prompt, final_response = "", None
    tool_rounds = params.tool_rounds
    params.live_archive_state["_defer_assistant_delivery_confirmation"] = True
    repair_counters, provider_response_repairs = ToolLoopRepairCounters(), 0
    # 运行中 Compact 的预先摘要只活在本循环内；下面 finally 覆盖收口、停止、异常与生成器关闭。
    live_compact_owner = _open_live_compact_flights(params)

    try:
        # T6-18：入口同步拒绝记录也放在 try 里，入口中断或坏账上抛同样走下面的收尾与 memo 释放。
        task_rejected_actions.sync_task_rejected_actions(agent, params)
        while True:
            if is_interrupted():
                final_response = _interrupted_conversation_response(agent)
                break
            # R1-03：每轮续租执行权锁（fail-silent），活 worker 持续占有防误接管。
            _renew_exec_lock_if_held(agent, params)
            if park:
                tool_rounds, pending_final, drained, pending_prompt = yield from _pending_drain_outcome_steps(
                    agent, params, tool_rounds, park=True,
                )
            else:
                tool_rounds, pending_final, drained, pending_prompt = _pending_drain_outcome(agent, params, tool_rounds)
            if drained and pending_final is None:
                continue
            if drained:
                final_response = pending_final
                # 归属面: 收口回复自带"产出它的那次出站 prompt"时就用它，绝不与上一轮的 prompt 混配
                # （没有自带 prompt 的宿主合成回复保持上一轮的值，语义不变）。
                final_prompt = pending_prompt or final_prompt
                break
            if park:
                turn = yield from _model_turn_or_retry_steps(agent, params, tool_rounds, provider_response_repairs)
            else:
                turn = _model_turn_or_retry(agent, params, tool_rounds, provider_response_repairs)
            params = turn.params
            final_prompt, final_response = turn.prompt, turn.response
            provider_response_repairs = turn.provider_response_repairs
            if turn.retry_after_provider_response:
                continue
            if is_interrupted():
                final_response = _interrupted_conversation_response(agent)
                break
            if turn.should_stop:
                break
            # /btw 可能在 provider 正在生成时到达；旧响应此时已过期，不能据此开工具或结束任务。
            if _pending_turn_input_invalidates_response(agent, params):
                # 正常情况下下一轮就把输入注入本回合，不会连续作废；连续作废说明判据出了问题，
                # 到上限就用结构化原因收尾（绝不无限重来）。
                if _pending_turn_input_invalidation_exhausted(params):
                    params.live_archive_state["turn_end_reason"] = PENDING_TURN_INPUT_LIMIT_REASON
                    # 达到原失效上限也不能把过期候选确认给用户；保留原块供审计，后续出口只认清空后的text。
                    final_response = replace(final_response, text="", tool_use_blocks=[], runtime_status="failed",
                        runtime_reason=PENDING_TURN_INPUT_LIMIT_REASON, runtime_source="tool_loop", turn_end_reason="error")
                    break
                continue
            natural_reply_verdict, final_response = _natural_user_reply_step(agent, params, final_response)
            if natural_reply_verdict == "retry":
                continue
            if natural_reply_verdict == "finish":
                break
            repair_counters, action = _response_action(agent, params, final_response, repair_counters)
            # 会话运行时 root/child lifecycle boundary: only a plain final response is
            # deferred.  Real tool calls remain executable while children run.
            if action.action == "break":
                if wait_response := task_local_wait_response_for_open_subagents(
                    agent,
                    params,
                    response=final_response,
                ):
                    final_response = wait_response
                    break
                # 子代理仍活跃只是状态/展示事实（agent tree/child 面板已在展示）：既不替换模型正文，
                # 也不改写 turn-end。task_local 的等待由 completion.py 的 direct_child_wait marker
                # + 子代理生命周期事件负责；主/子递归同规则。
                if queue_interim_reply_for_active_named_work(
                    agent,
                    params,
                    tool_rounds=tool_rounds,
                ):
                    from .tool_loop.response_decision import _finalize_assistant_delivery

                    response_decision._finalize_assistant_delivery(params)
                    continue
                if queue_reply_for_audit_prepare(
                    agent,
                    params,
                    response=final_response,
                    tool_rounds=tool_rounds,
                ):
                    from .tool_loop.response_decision import _finalize_assistant_delivery

                    response_decision._finalize_assistant_delivery(params)
                    continue
                # 会话运行时 式自然收口：模型看过本轮真实工具结果后给出 plain final，
                # 当前 turn 就结束。operation/task_progress 继续作为审计和工作记忆，
                # 不能据此覆盖正文、强制返工或另起后台续跑。
            if action.action == "continue":
                continue
            if action.action == "break":
                routed_response = action.response
                final_response = routed_response if routed_response is not None else final_response
                break
            step = _ToolStepRequest(
                params=params, tool_rounds=tool_rounds, action=action, current_prompt=final_prompt,
            )
            if park:
                final_prompt, final_response, tool_rounds = yield from _tool_step_or_limit_steps(agent, step, park=True)
            else:
                final_prompt, final_response, tool_rounds = _tool_step_or_limit(agent, step)
            if final_response:
                break

        if final_response and not str(getattr(final_response, "text", "") or "").strip():
            if str(getattr(final_response, "runtime_reason", "") or "") == REPEATED_IDENTICAL_TOOL_FAILURE:
                halt = getattr(params, "identical_failure_halt", None)
                tool_name = getattr(halt, "tool_name", "") or "工具"
                err_code = getattr(halt, "error_code", "") or REPEATED_IDENTICAL_TOOL_FAILURE
                final_response = replace(
                    final_response,
                    text=f"系统已结束本轮：{tool_name} 连续执行失败（{err_code}）。任务和目标已保留，请调整后重试。",
                )


        reply_diagnostic.attach_user_reply_diagnostic(params, final_response, reply_diagnostic.ReplyLoopFacts(repair_counters, tool_rounds))

        response_decision._finalize_assistant_delivery(params, final_response)
        return ToolLoopRunResult(final_prompt, final_response, tool_rounds, params)
    finally:
        try:

            response_decision._discard_output_limit_segments(params, final_response)
            capability_updates.release_capability_updates(params._capability_update_source)
            params.live_archive_state.pop("_defer_assistant_delivery_confirmation", None)
            _clear_first_turn_empty_repair(params)
        finally:
            # 取消本循环仍持有的预先摘要；本调用不抛错、不等待后台线程。
            _close_live_compact_flights(live_compact_owner)
            # S6-2：循环退出时版本栅栏释放瞬时上下文估算与投影缓存，不影响恢复/归档权威状态。
            #   T6-18：放在内层 finally，前面的收尾抛错也照样释放；释放本身不抛错，不会盖掉原异常。
            memo = getattr(params, "_context_estimate_memo", None)
            if memo is not None and callable(getattr(memo, "release_for_terminal", None)):
                memo.release_for_terminal()
            initial_memo = getattr(initial_params, "_context_estimate_memo", None)
            if (
                initial_memo is not None
                and initial_memo is not memo
                and callable(getattr(initial_memo, "release_for_terminal", None))
            ):
                initial_memo.release_for_terminal()


# LLM: 兼容原服务模块的取消入口；真实构造只在response_decision，不新增正文、状态或模型调用。
# 函数用途: 将旧调用委托给同一个结构化取消响应构造器。
def _interrupted_conversation_response(agent: object) -> ModelResponse:
    return interrupted_conversation_response(agent)





# LLM: 必要输入表达阶段禁止重开延迟业务工具；其它延迟队列仍沿本 run，回复和来源 prompt 成对返回。
# 函数用途: 驱动待处理工具并归一化分支；已登记等待回执时让原零工具模型先完成表达。
def _pending_drain_outcome(agent, params, tool_rounds):
    return finish_immediate_steps(_pending_drain_outcome_steps(agent, params, tool_rounds, park=False))


def _pending_drain_outcome_steps(agent, params, tool_rounds, *, park):
    phase = pending_natural_user_reply(params)
    if phase is not None and phase.get('kind') in {'input_wait', 'input_resume_pending'}:
        return tool_rounds, None, False, ""
    if park:
        pending = yield from _drain_pending_deferred_tool_calls_steps(agent, params, tool_rounds, park=True)
    else:
        pending = _drain_pending_deferred_tool_calls(agent, params, tool_rounds)
    if pending is None:
        return tool_rounds, None, False, ""
    return pending.tool_rounds, pending.final_response, True, pending.final_prompt


# LLM: 延迟队列只消费一次，执行和记账回调仍绑定同一 agent；上限收口保持原请求、回复和用量归属。
# 函数用途: 先取出本 run 排队的工具，再执行一轮或请求模型收口，会更新工具账和延迟队列。
def _drain_pending_deferred_tool_calls(
    agent,
    params: ToolLoopExecuteParams,
    tool_rounds: int,
) -> _PendingDeferredToolDrainResult | None:
    return finish_immediate_steps(_drain_pending_deferred_tool_calls_steps(agent, params, tool_rounds, park=False))


def _drain_pending_deferred_tool_calls_steps(agent, params, tool_rounds, *, park):
    pending_calls = _pop_pending_deferred_tool_calls(params)
    if not pending_calls:
        return None
    if _tool_round_limit_reached(agent, params, tool_rounds):
        if queue_interim_reply_for_tool_round_limit(
            agent,
            params,
            tool_rounds=tool_rounds,
        ):
            return _PendingDeferredToolDrainResult(tool_rounds)
        final_prompt, final_response = _final_response_after_tool_limit(agent, params, tool_rounds)
        # 这一枪是真的模型生成：它的 prompt 必须跟着回复一起回到主循环，否则返回给调用方的
        # prompt 会是上一轮的（跨请求配对）。这里只传递归属，不改任何裁决。
        return _PendingDeferredToolDrainResult(tool_rounds, final_response, final_prompt)
    next_round = tool_rounds + 1
    round_request = ToolRoundExecutionRequest(
        agent,
        params,
        next_round,
        ModelResponse(text="[PENDING_DEFERRED_TOOL_CALLS]", backend="tool_loop"),
        pending_calls,
        partial(execute_one_tool_call, agent),
        partial(_record_tool_call, agent),
        _deferred_drain_prompt(agent, params),
    )
    if park:
        next_round, final_response = yield from _run_tool_round_steps(agent, round_request, park=True)
    else:
        next_round, final_response = _run_tool_round(agent, round_request)
    return _PendingDeferredToolDrainResult(next_round, final_response)


# LLM: 原执行权和Goal开始仍在本装配点；仅将采样／响应确认交给窄操作，空响应返工及插话注入保持当前循环内。
# 计量、恢复与确认显式接收实际产出响应的那份参数；返回具名结果，由循环显式换参。
# 恢复宿主已提交候选时，异常分支先换成候选参数：同轮重跑不能在压缩前的原参数上重建或回收。
# 原输入表达的typed供应商失败只保留已核验等待，公开空回复仍失败；宿主中断、预算及代码异常原样上抛。
# 函数用途: 在有效工作片内采样并绑定原计量和消息账；表达失败不销毁原输入，其它空响应沿原修复边界。
def _model_turn_or_retry(
    agent,
    loop_params: ToolLoopExecuteParams,
    tool_rounds: int,
    provider_response_repairs: int,
) -> _ModelTurnOutcome:
    return finish_immediate_steps(_model_turn_or_retry_steps(
        agent, loop_params, tool_rounds, provider_response_repairs, park=False,
    ))


def _model_turn_or_retry_steps(
    agent,
    loop_params: ToolLoopExecuteParams,
    tool_rounds: int,
    provider_response_repairs: int,
    *, park: bool = True,
):
    stale_message = stale_subagent_attempt_message(agent)
    if stale_message is not None:
        backend = str(getattr(getattr(agent, "backend", None), "name", "") or "")
        return _ModelTurnOutcome(
            "", ModelResponse(text=stale_message, backend=backend), True, False,
            provider_response_repairs, loop_params,
        )

    # 已收口的attempt先走原停止回执，不能让能力刷新抢先把正常收口变成身份异常。

    loop_params = capability_refresh.refresh_subagent_capabilities(agent, loop_params)
    state = getattr(loop_params, "live_archive_state", None)
    if isinstance(state, dict) and state.get("_first_turn_empty_repair"):
        if _native_compact_interrupted(loop_params):
            _clear_first_turn_empty_repair(loop_params)
            return _ModelTurnOutcome("", _interrupted_conversation_response(agent), True, False, 0, loop_params)
        if has_pending_turn_input(agent, loop_params):
            _clear_first_turn_empty_repair(loop_params)
            provider_response_repairs = 0
    elif isinstance(state, dict):
        state.pop("_model_output_displayed", None)

    def retry_allowed():
        from ..model_request_selection import _HOST

        host = _HOST.get()
        recovery = getattr(host, "compact_recovery", None)
        # 摘要内部负责自身退避；已消费但未提交的恢复载体不能再采样旧业务输入。
        if (recovery is not None and getattr(recovery, "consumed", False)
                and not getattr(recovery, "committed", False)
                and getattr(recovery, "resolved_input", None) is None):
            return False
        return not active_turn_input_has_unconfirmed_delivery(
            getattr(loop_params, "live_archive_state", None))

    try:
        begin_goal_model_turn(agent, loop_params)
        sample_options = dict(
            retry_allowed=retry_allowed,
            account_response=partial(account_goal_model_response, agent),
            restore_rejected_input=partial(restore_injected_turn_input_for_provider_retry, agent),
            acknowledge_input=partial(acknowledge_injected_turn_input, agent),
            on_chunk=loop_params.effective_on_chunk,
            policy=getattr(agent, "runtime_guard_policy", None),
        )
        if park:
            turn = yield from sample_and_accept_model_response_steps(
                lambda: next_tool_loop_model_response_steps(agent, loop_params, tool_rounds), **sample_options,
            )
        else:
            turn = sample_and_accept_model_response(
                lambda: next_tool_loop_model_response(agent, loop_params, tool_rounds), **sample_options,
            )
        details = getattr(turn.response, "model_call_diagnostic", None)
        if isinstance(details, dict) and details.get("response_shape") == "empty_final":
            loop_params = turn.params
            raise ProviderResponseError("模型接口返回了空输出", error_code="MODEL_EMPTY_RESPONSE", details=details)
        _clear_first_turn_empty_repair(turn.params)
        # 会话运行时/长期助手 scope stream retries to one sampling request.  A later
        # successful model turn proves the provider recovered, so an isolated
        # empty response many tool rounds later gets its own bounded repair
        # instead of inheriting a stale retry count from the whole long task.
        return _ModelTurnOutcome(turn.prompt, turn.response, False, False, 0, turn.params)
    except Exception as exc:
        from ..model_request_selection import committed_request_selection

        committed = committed_request_selection(agent, loop_params)
        if committed is not None:
            loop_params = committed[0]
        # 会话运行时 queues steer input on the active turn.  If the provider call
        # that was already in flight then ends without a usable response, that
        # stale empty output is not the turn's terminal result: consume the
        # typed mailbox item at this safe point and run the same turn again.
        if is_empty_provider_response_error(exc) and _native_compact_interrupted(loop_params):
            _clear_first_turn_empty_repair(loop_params)
            return _ModelTurnOutcome("", _interrupted_conversation_response(agent), True, False, 0, loop_params)
        if _pending_turn_input_supersedes_unusable_response(agent, loop_params, exc):
            if _clear_first_turn_empty_repair(loop_params) is not None:
                provider_response_repairs = 0
            return _ModelTurnOutcome("", None, False, True, provider_response_repairs, loop_params)

        if (waiting_response := input_wait_expression_failure(agent, loop_params, exc)) is not None:
            return _ModelTurnOutcome('', waiting_response, True, False, provider_response_repairs, loop_params)
        if not is_empty_provider_response_error(exc):
            raise
        first_turn = tool_rounds == 0 and not loop_params.executed_tools
        state = getattr(loop_params, "live_archive_state", None)
        if first_turn and _empty_model_response_shape(exc) == "empty_final":
            original = _clear_first_turn_empty_repair(loop_params)
            if original is not None:
                raise ProviderResponseError(
                    "MODEL_EMPTY_RESPONSE：首次调用与纠正调用均返回空输出。本轮未执行工具，没有工具副作用。"
                    "请稍后重试，或切换模型后从原消息继续。",
                    error_code="MODEL_EMPTY_RESPONSE",
                    details={"attempts": [original["result"], _empty_attempt_facts(exc)], "side_effect_state": "not_started"},
                ) from exc
            if has_pending_turn_input(agent, loop_params):
                raise
        if not (first_turn or loop_params.executed_tools) or not _should_retry_empty_model_response(
                loop_params, exc, provider_response_repairs):
            raise
        loop_params.tool_context.append(_empty_model_response_retry_context(loop_params))
        if first_turn and isinstance(state, dict):
            state["_first_turn_empty_repair"] = {
                "turn_id": state.get("_current_model_turn_id"), "result": _empty_attempt_facts(exc),
            }
        return _ModelTurnOutcome(
            build_tool_loop_prompt(agent, loop_params), None, False, True,
            provider_response_repairs + 1, loop_params,
        )


# LLM: 原裁决之前核对真实响应与本次请求/运行/用途；模型metadata不能替代来源，普通JSON和工具协议沿原解析。
# 函数用途: 让主/子/无工具回合共享来源检查，再交原恢复与安全裁决决定下一步。
def _response_action(agent, loop_params: ToolLoopExecuteParams, response, repair_counters: ToolLoopRepairCounters):

    if str(getattr(response, "runtime_status", "ok") or "ok") == "ok":
        if origin_error := response_provenance.response_provenance_error(loop_params, response):
            response = replace(response, text="", runtime_status="failed", runtime_reason=origin_error,
                               runtime_source="model_response_provenance", tool_use_blocks=[])
    state = loop_params.live_archive_state
    turn_id = (
        str(state.get("_current_model_turn_id") or "")
        if isinstance(state, dict)
        else ""
    )
    decision = tool_loop_response_decision(
        ToolLoopResponseDecisionRequest(
            agent,
            loop_params,
            response,
            repair_counters,
            turn_id,
        )
    )
    return decision.counters, decision


# LLM: 工具请求的执行、记账回调绑定同一 agent；只按 typed interrupt、预算和显式硬门收口，需同步核对工具及中断测试。
# 函数用途: 运行一批工具并更新原账，硬边界命中时请求模型收口；普通可恢复失败留在当前循环内返工。
def _tool_step_or_limit(agent, request: _ToolStepRequest):
    return finish_immediate_steps(_tool_step_or_limit_steps(agent, request, park=False))


def _tool_step_or_limit_steps(agent, request: _ToolStepRequest, *, park):
    if is_interrupted():
        return (
            request.current_prompt,
            _interrupted_conversation_response(agent),
            request.tool_rounds,
        )
    if has_pending_turn_input(agent, request.params):
        return request.current_prompt, None, request.tool_rounds
    if _tool_round_limit_reached(agent, request.params, request.tool_rounds):
        if queue_interim_reply_for_tool_round_limit(
            agent,
            request.params,
            tool_rounds=request.tool_rounds,
        ):
            return request.current_prompt, None, request.tool_rounds
        final_prompt, final_response = _final_response_after_tool_limit(
            agent,
            request.params,
            request.tool_rounds,
        )
        return final_prompt, final_response, request.tool_rounds
    next_round = request.tool_rounds + 1
    round_request = ToolRoundExecutionRequest(
        agent,
        request.params,
        next_round,
        request.action.response,
        request.action.calls,
        partial(execute_one_tool_call, agent),
        partial(_record_tool_call, agent),
        request.current_prompt,
    )
    if park:
        next_round, final_response = yield from _run_tool_round_steps(agent, round_request, park=True)
    else:
        next_round, final_response = _run_tool_round(agent, round_request)
    # 这里处理部署者显式开启的 hard_failure_halt，以及子代理授权阶段同码连续失败收口。默认同类失败只会把
    # 结构化错误和换路提示交还模型，不会设置 repeated_failure_halt。
    if request.params.repeated_failure_halt is not None:
        final_prompt, final_response = _final_response_after_repeated_failure(
            agent,
            request.params,
            next_round,
        )
        return final_prompt, final_response, next_round
    # unknown 副作用收口(T-USER-001):副作用结果不确定(单次即收口,对齐错误合同
    # retryable=False)后不再给模型工具权,按未完成收口并如实汇报
    # (与 repeated_failure_halt 正交,不自动续跑)。
    if getattr(request.params, "unknown_outcome_halt", None) is not None:
        final_prompt, final_response = _final_response_after_halt(
            agent,
            request.params,
            next_round,
            reason="unknown_outcome",
        )
        return final_prompt, final_response, next_round
    # no-action 闸收口(复核 seq 339):informational 轮模型反复抗拦截仍提调用,
    # 连续达限后不再给工具权,收口轮等用户明确指示(与 unknown 收口正交)。
    if getattr(request.params, "no_action_gate_halt", False):
        final_prompt, final_response = _final_response_after_halt(
            agent,
            request.params,
            next_round,
            reason="no_action_gate",
            runtime_reason="TOOL_ACTION_NOT_REQUIRED",
        )
        return final_prompt, final_response, next_round
    if final_response is None and _yield_lane_to_user_input(agent, request.params):
        return request.current_prompt, _user_input_yield_response(agent), next_round
    return request.current_prompt, final_response, next_round


# LLM: 工具结果已落账、下一次模型调用之前的安全点（S11）；表达阶段待完成时不让出，免得吞掉必要回复。
#   让出前仍持车道时先标记停放，排队的用户回合拿到车道后才读线程，不会接管这条仍 active 的定时任务。
# 函数用途: 判断这片后台定时工作是否在此把会话车道让给排队的用户消息。
def _yield_lane_to_user_input(agent, params: ToolLoopExecuteParams) -> bool:
    if pending_natural_user_reply(params) is not None:
        return False

    return technical_continuation.yields_to_user_input(agent, params) and technical_continuation.park_for_user_input(agent, params)


# LLM: 宿主自写的让出结束，不调用模型、不带正文；unfinished 保持任务 active，续跑由定时收口发表的唤醒接着做。
# 函数用途: 生成让出车道时的本片结束回复。
def _user_input_yield_response(agent) -> ModelResponse:
    from ..conversation.technical_continuation import (
        USER_INPUT_YIELD_REASON,
        USER_INPUT_YIELD_SOURCE,
    )

    return ModelResponse(
        text="",
        backend=str(getattr(getattr(agent, "backend", None), "name", "") or "tool_loop"),
        runtime_status="unfinished",
        runtime_reason=USER_INPUT_YIELD_REASON,
        runtime_source=USER_INPUT_YIELD_SOURCE,
    )


# LLM: 执行普通工具轮后只处理真实转换；创建子代理不会再触发隐式等待或按产物推断轮结束。
# 函数用途: 运行工具并保存完整配对；必要输入只追加原零工具表达，不再执行业务或直接返回空正文。
def _run_tool_round(agent, request: ToolRoundExecutionRequest):
    return finish_immediate_steps(_run_tool_round_steps(agent, request, park=False))


def _run_tool_round_steps(agent, request: ToolRoundExecutionRequest, *, park):
    if park:
        yield from execute_tool_round_steps(request, park=True)
    else:
        execute_tool_round(request)
    update_runtime_fact_progress_if_enabled(agent, request.params, tool_round=request.tool_rounds)
    append_tool_guardrail_action_block_hint(request)
    # 检索完备性软引导(R5b/R6c 实锤):同一工具系统失败达阈值即提醒枚举未试渠道。
    append_tool_failure_channel_hint(request)
    if prepare_input_wait_reply(agent, request.params):
        return request.tool_rounds, None
    final_response = completion_response_after_tool_round(
        ToolRoundCompletionRequest(
            request.params,
            request.response,
        )
    )
    return request.tool_rounds, final_response


# LLM: 有效轮数上限由原参数策略解析；零表示不限，本函数只判断不改变运行状态。
# 函数用途: 检查当前工具轮数是否已达既有上限。
def _tool_round_limit_reached(agent, params: ToolLoopExecuteParams, tool_rounds: int) -> bool:
    limit = _effective_max_tool_rounds(agent, params)
    return limit > 0 and tool_rounds >= limit


# LLM: 轮限先按直属孩子和当前持久Goal选择交接提示，再调用唯一收口流程；孩子等待优先，不得凭缓存Goal承诺续跑。
# 函数用途: 工具轮数到顶后生成诚实阶段回复，并区分等待子代理、Goal 续跑和普通暂停。
def _final_response_after_tool_limit(agent, params: ToolLoopExecuteParams, tool_rounds: int):
    waiting_for_children = _executed_subagent_orchestration(params)
    if waiting_for_children:
        params.tool_context.append(
            "[tool-system]\n"
            "本轮已达到最大工具轮数限制；请根据真实工具记录简短说明当前阶段，"
            "然后结束本回合等待子代理生命周期事件。不要用 shell sleep 或查询工具轮询；"
            "子代理终态会精确唤醒同一任务，系统不替主代理生成最终结论。"
        )
    elif _active_goal_continuation_available(agent, params):
        params.tool_context.append(
            "[tool-system]\n"
            "本轮已达到最大工具轮数限制，停止继续调用工具。这是一次未完成的阶段交接，不是任务完成。"
            "请只根据真实工具记录说明已经完成的工作、仍未完成的工作和当前限制；"
            "不要把尚未执行的动作写成正在执行或已经完成。"
            "当前显式 Goal 会保留同一任务并按其持久预算继续。"
        )
    else:
        params.tool_context.append(
            "[tool-system]\n"
            "本轮已达到最大工具轮数限制，停止继续调用工具。这是一次未完成的阶段交接，不是任务完成。"
            "请只根据真实工具记录说明已经完成的工作、仍未完成的工作和当前限制；"
            "不要把尚未执行的动作写成正在执行或已经完成。"
            "本次交接后暂停自动推进；"
            "请如实告诉用户：回复『继续』可让我接着做。"
        )
    return _final_response_after_halt(agent, params, tool_rounds)


# LLM: 轮限承诺必须重读 exact thread/task/goal 的 active 状态；缓存编号仅用于定位，不能证明仍有续跑权。
# 函数用途: 生成阶段回复前核对真实目标；完成、暂停、删除、绑定冲突和读取失败均不能承诺自动续跑。
def _active_goal_continuation_available(agent, params: ToolLoopExecuteParams) -> bool:
    try:
        from ..conversation.goal_binding import goal_binding
        from ..runtime_context import current_subagent_run_id

        store = getattr(agent, "conversation_store", None)
        thread_id, task_id, goal_id, _ = goal_binding(agent, params)
        execution_id = current_subagent_run_id(agent) or str(getattr(params, "task_id", "") or "").strip()
        if store is None or not task_id or not thread_id:
            return False
        if execution_id != task_id:
            return False
        goal = store.goals.load(thread_id, goal_id=goal_id, task_id=task_id)
        return bool(
            goal is not None
            and str(getattr(goal, "task_id", "") or "") == task_id
            and (not goal_id or str(getattr(goal, "goal_id", "") or "") == goal_id)
            and str(getattr(goal, "status", "") or "").strip().lower() == "active"
        )
    except Exception:
        return False


# LLM: 同类失败计数默认只生成模型返工提示；只有显式 hard gate 可写 halt，且
# 同批后到的同工具成功必须撤销早到的 halt。修改时同步检查 action guardrail。
# 函数用途: 记录连续工具失败并告诉模型换办法，不把普通失败次数当任务终态。
def _mark_repeated_failure_halt(agent, record: ToolCallRecordParams) -> None:
    """把连续失败变成模型可见返工提示；只有显式硬门才结束 turn。

    会话运行时 会把普通工具错误作为工具结果交还模型，而不是按失败次数替模型终止
    当前工作。本项目保留同类失败统计用于提示和显式 hard gate，但默认路径只
    清理当前失败段并要求换策略。若同一批稍后的同工具调用已经成功，成功事实
    会撤销这个批次里更早写下的 halt，避免并行完成顺序制造假失败。
    """
    if record.result.ok:
        _clear_active_repeated_failure_halt(record.params, record.call.tool_name)
        return
    if record.params.repeated_failure_halt is not None:
        return
    failure_class = failure_class_of_result(record.result)
    # guardrail 自身拦截(TOOL_GUARDRAIL_*_BLOCKED)不是模型错误:不计入连续段,
    # 也不触发 halt(拦截后模型换策略是正常路径)。
    if failure_class.startswith("code:TOOL_GUARDRAIL"):
        return
    count = consecutive_same_failure_count(
        tool_guardrail_records(agent),
        record.call.tool_name,
        failure_class,
    )
    _soft_hint_after_failures(record, count, failure_class)
    if count < configured_repeated_failure_halt_threshold(record.params):
        return
    if _hard_halt_hit(record, count):
        object.__setattr__(
            record.params,
            "repeated_failure_halt",
            (record.call.tool_name, failure_class, count),
        )
        object.__setattr__(record.params, "repeated_failure_halt_exhausted", True)
        record.params.tool_context.append(
            "[tool-system]\n"
            f"工具 {record.call.tool_name} 已连续 {count} 次以同一失败类型({failure_class})失败，"
            "并达到部署者显式启用的硬门阈值。本轮按未完成状态收口；请基于"
            "已有工具结果如实说明已做与未做的工作，等待用户提供新思路后继续。"
        )
        return
    # 默认路径只返工、不收口：清掉本段后继续同一工具循环，让模型读取真实错误
    # 并换参数/工具/步骤。精确同参的机械重试仍由 action 级 guardrail 拦截，
    # 极端失控仍受 max_tool_rounds 最后硬顶保护。
    clear_consecutive_failure_segment(agent, record.call.tool_name, failure_class)
    record.params.tool_context.append(
        "[tool-system]\n"
        f"工具 {record.call.tool_name} 已连续 {count} 次以同一失败类型({failure_class})失败，"
        "这些失败结果已经返回给你，系统不会因此结束当前任务。请停止原样重试，"
        "改参数、换工具、拆小步骤或等待冲突资源释放后继续推进；不要总结或宣告完成。"
    )


# LLM: 成功 ToolResult 是更晚的结构化事实，只能清同工具 active halt，不能误清
# 其它工具或 unknown/safety halt；此函数只改当前回合易失参数。
# 函数用途: 同一批后面已经成功时，撤销该工具前面失败留下的过期硬闸。
def _clear_active_repeated_failure_halt(params: object, tool_name: str) -> None:
    """同一批后到的成功事实撤销该工具先前写下的失败 halt。"""
    halt = getattr(params, "repeated_failure_halt", None)
    if not isinstance(halt, tuple) or not halt or str(halt[0]) != tool_name:
        return
    object.__setattr__(params, "repeated_failure_halt", None)
    object.__setattr__(params, "repeated_failure_halt_exhausted", False)


# LLM: 主代理与子代理共用；连续段按工具结果的原记录顺序更新，任一成功撤销本回合已写下的同调用收口，
#   与同批后到成功撤销早到 halt 的既有规则一致。阈值复用 repeated_failure_halt_threshold（≤0 关闭）。
#   优先级：已写下任何收口（含同一次调用先判的子代理授权阶段收口）时只更新连续段、不再改写收口原因，
#   所以同一次调用两者都满足时按授权阶段收口。命中时沿用 repeated_failure_halt/exhausted 让原有提示与后续标记早退。
#   只改当前回合易失参数，不写持久状态。
# 函数用途: 原样重复同一个失败调用达到上限时，标记本轮在这批工具结果后结束。
def _mark_identical_failure_halt(record: ToolCallRecordParams) -> None:
    params = record.params
    if record.result.ok:
        object.__setattr__(params, "identical_failure_streak", None)
        _clear_identical_failure_halt(params)
        return
    streak = next_identical_failure_streak(getattr(params, "identical_failure_streak", None), record.call.tool_name,
                                           record.call.args_hash, str(record.result.error_code or ""))
    object.__setattr__(params, "identical_failure_streak", streak)
    threshold = configured_repeated_failure_halt_threshold(params)
    if params.repeated_failure_halt is not None or not identical_failure_limit_reached(streak, threshold):
        return
    object.__setattr__(params, "identical_failure_halt", streak)
    object.__setattr__(params, "repeated_failure_halt", (streak.tool_name, f"code:{streak.error_code}", streak.count))
    object.__setattr__(params, "repeated_failure_halt_exhausted", True)


# LLM: 成功 ToolResult 是更晚的结构化事实，只撤销同调用收口本身及它写下的 repeated_failure_halt，不动其它收口。
# 函数用途: 同一批后面已有工具调用成功时，撤销前面写下的同调用收口。
def _clear_identical_failure_halt(params: object) -> None:
    if getattr(params, "identical_failure_halt", None) is None:
        return
    object.__setattr__(params, "identical_failure_halt", None)
    object.__setattr__(params, "repeated_failure_halt", None)
    object.__setattr__(params, "repeated_failure_halt_exhausted", False)


# LLM: 宿主自写的结束回复，不再调用模型。主代理：runtime_status=unfinished 推出 turn_end_reason=interrupted，任务保持活跃；
#   REPEATED_IDENTICAL_TOOL_FAILURE 不在 CONTINUABLE_REASONS，前台 finalization 与后台 Goal 续跑都不会自动开下一轮。
#   子代理（task_local）：沿授权阶段收口同一路径写 blocked + turn_end_reason=blocked，runner 收成 BLOCKED，
#   finalize 从归档复算收口事实交直属父级，不被立即重派。正文只由结构化字段拼出，不作状态来源。
# 函数用途: 生成同调用同失败达上限后的本轮最终回复。
def _identical_failure_response(agent, params: ToolLoopExecuteParams) -> ModelResponse:
    backend = str(getattr(getattr(agent, "backend", None), "name", "") or "tool_loop")
    child = _is_subagent_task_local_run(params)
    text = ""
    if getattr(params, "identical_failure_halt", None) is not None:
        text = identical_failure_closeout_text(params.identical_failure_halt, for_child=child)
    if not str(text or "").strip():
        halt = getattr(params, "identical_failure_halt", None)
        tool_name = getattr(halt, "tool_name", "") or "工具"
        err_code = getattr(halt, "error_code", "") or REPEATED_IDENTICAL_TOOL_FAILURE
        text = f"系统已结束本轮：{tool_name} 连续执行失败（{err_code}）。任务和目标已保留，请调整后重试。"
    return ModelResponse(
        text=text,
        backend=backend,
        runtime_status="blocked" if child else "unfinished",
        runtime_reason=REPEATED_IDENTICAL_TOOL_FAILURE,
        runtime_source="tool_loop",
        turn_end_reason="blocked" if child else "",
    )


# LLM: 只对 task_local 子代理 run 生效；连续段由本 run 已归档的工具事实加当前结果算出（与收口后 finalize
#   从 archive 复算用同一函数、同一数据），阈值复用 repeated_failure_halt_threshold，≤0 时不收口。
#   同批后到的任一成功撤销授权收口；主代理与非授权阶段失败继续走原返工提示，不受影响。
# 函数用途: 子代理被授权门以同一原因连续拦下时停止新的工具调用，改为阻塞交直属父级，避免空转几十分钟。
def _mark_authorization_failure_halt(record: ToolCallRecordParams) -> None:
    params = record.params
    if record.result.ok:
        _clear_authorization_failure_halt(params)
        return
    if params.repeated_failure_halt is not None or not _is_subagent_task_local_run(params):
        return
    threshold = configured_repeated_failure_halt_threshold(params)
    facts = archive_tool_call_facts([*params.archive_tool_calls, _current_call_archive_facts(record)])
    streak = authorization_failure_streak(facts)
    count = streak.get("consecutive_failures")
    if threshold <= 0 or type(count) is not int or count < threshold:
        return
    object.__setattr__(params, "authorization_failure_halt", streak)
    object.__setattr__(
        params,
        "repeated_failure_halt",
        (record.call.tool_name, f"code:{streak.get('error_code') or ''}", count),
    )
    object.__setattr__(params, "repeated_failure_halt_exhausted", True)
    params.tool_context.append(_authorization_halt_context(streak))


# LLM: 与 _clear_active_repeated_failure_halt 同理：成功 ToolResult 是更晚的结构化事实，只撤销授权收口本身；
#   已追加的提示保留在原上下文，不改其它 halt。本函数只改当前回合易失参数。
# 函数用途: 同一批后面已有工具调用成功时，撤销前面写下的授权阶段收口。
def _clear_authorization_failure_halt(params: object) -> None:
    if getattr(params, "authorization_failure_halt", None) is None:
        return
    object.__setattr__(params, "authorization_failure_halt", None)
    object.__setattr__(params, "repeated_failure_halt", None)
    object.__setattr__(params, "repeated_failure_halt_exhausted", False)


# LLM: task_local 是子代理 run_flow 写入的结构化作用域，也是子代理进度账本使用的同一判据；不看角色或正文。
# 函数用途: 判断当前工具循环是否属于子代理执行。
def _is_subagent_task_local_run(params: object) -> bool:
    return str(getattr(params, "context_scope", "") or "").strip().lower() == "task_local"


# LLM: 当前调用尚未归档，按 archive 记录的同名字段组装后交给同一事实适配器，保证与 finalize 复算口径一致；
#   参数只交出键名所在的字典，事实层只保留键名。
# 函数用途: 把本次工具结果整理成与归档记录同形的最小字典。
def _current_call_archive_facts(record: ToolCallRecordParams) -> dict[str, object]:
    return {
        "tool": record.result.tool_name,
        "ok": record.result.ok,
        "error_code": record.result.error_code,
        "failure_stage": record.result.failure_stage,
        "handler_executed": record.result.handler_executed,
        "parameters": dict(record.call.arguments),
    }


# LLM: 文案只由连续段的结构化字段拼出；它是给模型的收口说明，不是状态来源，状态由 runtime_status/reason 承担。
# 函数用途: 告诉子代理为什么本轮停止调用工具、接下来该如实交代什么。
def _authorization_halt_context(streak: dict[str, object]) -> str:
    tools = "、".join(str(item) for item in streak.get("tools") or [streak.get("tool")] if item)
    return (
        "[tool-system]\n"
        f"工具 {tools} 已在授权阶段以同一原因（{streak.get('error_code') or '未知错误码'}）"
        f"连续 {streak.get('consecutive_failures')} 次被拦下，重试不会改变你的访问权限。"
        "本轮停止新的工具调用，按阻塞状态交给直属父级处理；请只基于已有工具结果如实说明被拦下的操作、"
        "已完成与未完成的工作，不要再尝试同类调用。"
    )


# LLM: 显式硬门沿原 unfinished + REPEATED_TOOL_FAILURE_EXHAUSTED；子代理授权阶段收口改为 blocked +
#   REPEATED_TOOL_AUTHORIZATION_FAILURE，并由宿主显式写 turn_end_reason=blocked（收口回复即使被供应商截断也不改判成
#   max-tokens→PENDING），使 runner 收成 BLOCKED 并经原生命周期事件通知直属父级，不再被立即重派。
#   主代理同一调用同一失败达上限时不再追加收口模型调用，直接由宿主按结构化字段结束本轮（见
#   _identical_failure_response）。其余收口仍复用唯一的 _final_response_after_halt。
# 函数用途: 按重复失败收口的原因生成最后一次交接回复。
def _final_response_after_repeated_failure(
    agent,
    params: ToolLoopExecuteParams,
    tool_rounds: int,
):
    if getattr(params, "identical_failure_halt", None) is not None:
        return build_tool_loop_prompt(agent, params), _identical_failure_response(agent, params)
    if is_readonly_stall_halt(params):
        prompt, response = _final_response_after_halt(
            agent, params, tool_rounds,
            reason="subagent_readonly_stall", runtime_reason="SUBAGENT_READONLY_STALL",
        )
        return prompt, replace(response, runtime_status="blocked", turn_end_reason="blocked")
    if params.authorization_failure_halt is None:
        return _final_response_after_halt(
            agent,
            params,
            tool_rounds,
            reason="repeated_failure_exhausted",
            runtime_reason="REPEATED_TOOL_FAILURE_EXHAUSTED",
        )
    prompt, response = _final_response_after_halt(
        agent,
        params,
        tool_rounds,
        reason="repeated_authorization_failure",
        runtime_reason=REPEATED_TOOL_AUTHORIZATION_FAILURE,
    )
    return prompt, replace(response, runtime_status="blocked", turn_end_reason="blocked")


# LLM: 与持久 tool_operations 的 UNKNOWN 恢复规则一致，只读取 effect_outcome；
# 不能凭调用次数或 TOOL_TIMEOUT 声称副作用已确定。已证实退出的超时由 shell 返回 failed。
# 函数用途: 首次遇到真实未知执行结果时记录收口状态并追加一次说明，防止运行中放行、重启却失败。
def _inspect_unknown_original_operation(agent, record):
    """当前快照与原工具账交叉核身份；只点查一次，不重放、结算或授权其它工具。"""
    from ..tooling.models import ToolRuntimeSnapshot
    from ..tooling.runtime_contracts import ToolResult
    from .tool_loop.recovery import runtime_run_scope

    if not isinstance(record.result, ToolResult) or record.result.operation is None:
        return None
    try:
        scope = runtime_run_scope(agent, record.params)
        snapshot = getattr(record.params, 'tool_runtime_snapshot', None)
        operation, call = record.result.operation, record.call
        if (not isinstance(snapshot, ToolRuntimeSnapshot) or snapshot.run_id != scope.run_id
                or scope.owner_id != getattr(getattr(agent, 'home_paths', None), 'owner_id', None)
                or call.run_id != scope.run_id or call.attempt_id != scope.attempt_id
                or operation.operation_id != call.operation_id or operation.args_hash != call.args_hash):
            return {'lookup': 'unavailable', 'reason': 'original_operation_scope_mismatch'}
        runtime = snapshot.runtime(call.tool_name)
        if runtime is None:
            return {'lookup': 'unavailable', 'reason': 'original_handler_not_in_snapshot'}
        store = getattr(getattr(agent, 'tools', None), 'operation_store', None)
        get = getattr(store, 'get_tool_operation', None)
        if not callable(get):
            return {'lookup': 'unavailable', 'reason': 'original_operation_store_unavailable'}
        saved = get(owner_id=scope.owner_id, run_id=scope.run_id, operation_id=operation.operation_id)
        expected_tool = runtime.handler.operation_identity_for(call.arguments)
        if (saved is None or saved.owner_id != scope.owner_id or saved.run_id != scope.run_id
                or saved.task_id != scope.task_id or saved.attempt_id != scope.attempt_id
                or saved.operation_id != call.operation_id or saved.tool != expected_tool
                or saved.args_hash != call.args_hash):
            return {'lookup': 'unavailable', 'reason': 'original_operation_record_mismatch'}
        facts = {'lookup': 'owner_bound_tool_operation_store.get_tool_operation', 'read_only': True,
            'operation_id': saved.operation_id, 'run_id': saved.run_id, 'task_id': saved.task_id,
            'attempt_id': saved.attempt_id, 'canonical_status': saved.status,
            'tool_effect_outcome': 'unknown', 'replay_permitted': False}
        from ..gateway_parts.business_api import inspect_registered_business_receipt
        try:
            business = inspect_registered_business_receipt(runtime, call.arguments)
            if business is not None:
                facts['business_receipt'] = business
                facts['business_query'] = {'action': 'operations.get',
                    'params': {'operation_id': business['operation_id']}}
        except Exception as error:  # noqa: BLE001 查账不能推翻已发生的unknown或让缺源变成功。
            facts['business_query_unavailable'] = {'error_type': type(error).__name__,
                'code': str(getattr(error, 'code', '') or ''),
                'next_action': '核对当前读取权限及原来源记录；原工具仍未知，禁止重新发起原写。'}
        return facts
    except Exception as error:  # noqa: BLE001 仅返回脱敏类型，不泄露原参数、路径或异常正文。
        return {'lookup': 'unavailable', 'error_type': type(error).__name__,
            'reason': 'original_operation_read_unavailable', 'replay_permitted': False}


def _mark_unknown_outcome_halt(agent, record: ToolCallRecordParams) -> None:
    if record.params.repeated_failure_halt is not None:
        return
    if getattr(record.params, "unknown_outcome_halt", None) is not None:
        return
    effect = str(getattr(record.result, "effect_outcome", "") or "").strip().lower()
    if effect != "unknown":
        return
    object.__setattr__(
        record.params,
        "unknown_outcome_halt",
        (
            record.call.tool_name,
            str(
                getattr(record.result, "reported_error_code", "")
                or getattr(record.result, "error_code", "")
                or ""
            ),
            effect,
            bool(getattr(record.result, "handler_executed", False)),
        ),
    )
    inspection = _inspect_unknown_original_operation(agent, record)
    if inspection is not None:
        record.params.tool_context.append('[host-original-operation-inspection]\n' +
            json.dumps(inspection, ensure_ascii=False))
    record.params.tool_context.append(
        "[tool-system]\n"
        f"工具 {record.call.tool_name} 出现副作用结果不确定"
        "(TOOL_OPERATION_OUTCOME_UNKNOWN)，系统无法确认操作是否生效。"
        "按错误合同该结果不可重试、需人工核对。本轮停止发起任何新的工具调用，"
        "按未完成状态如实汇报：给出宿主已经只读查询的原operation_id与事实；"
        "若business_receipt已确认completed/pending及target_refs，分别说明业务已接受/仍待决，"
        "但不能把它升级为原工具unknown已结算。没有确证的部分仍未知。"
        "不要继续尝试、重做或调用其它工具验证。"
    )


# LLM: repeated failure 硬收口不是默认主链；必须由结构化配置显式启用并达到阈值。
# 函数用途: 判断部署者是否明确要求把连续失败升级成人工介入硬门。
def _hard_halt_hit(record: ToolCallRecordParams, count: int) -> bool:
    # L4 真硬门:默认关闭;开启后同类失败达硬阈值即强制收口等用户。
    if not configured_hard_failure_halt_enabled(record.params):
        return False
    return count >= configured_hard_failure_halt_threshold(record.params)


# L1 软提示:同工具同类失败第 2 次即注入按失败类别的恢复指引(只提示一次,
# 不拦调用)。指引按结构化 error_code 前缀分类,不依赖自然语言匹配。
_RECOVERY_HINT_BY_CODE_PREFIX: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("code:TOOL_PARAMETER", "code:TOOL_ARGUMENT", "category:parameter"),
        "工具参数类型或格式不正确。检查参数名称、类型与必填项，参考工具说明重新构造参数；不要原样重试。",
    ),
    (
        ("code:TOOL_PERMISSION", "code:TOOL_AUTHORIZATION", "category:permission"),
        "缺少执行权限或授权。换一个不需要该权限的途径完成任务，或向用户说明需要授权。",
    ),
    (
        ("code:TOOL_EXECUTION_TIMEOUT", "code:TOOL_TIMEOUT", "category:timeout"),
        "执行超时。把操作拆成更小步骤，或换一种实现方式（如直接读写文件代替长时间命令）。",
    ),
    (
        ("code:TOOL_NOT_FOUND", "code:UNKNOWN_TOOL", "code:TOOL_UNKNOWN"),
        "调用了不存在的工具。改用已注册工具，不要继续尝试该工具名。",
    ),
)


# LLM: 只消费当前记录和已有失败分类／次数；提示不改变权限、状态或重试规则。
# 函数用途: 连续两次失败时把原错误合同的换路提示放入当前模型上下文，不再依赖整个Agent。
def _soft_hint_after_failures(
    record: ToolCallRecordParams,
    count: int,
    failure_class: str,
) -> None:
    if count != 2:
        return
    hint = _recovery_hint_for_failure_class(failure_class)
    if not hint:
        return
    record.params.tool_context.append(
        "[tool-system]\n"
        f"工具 {record.call.tool_name} 已连续 {count} 次失败（{failure_class}）。{hint}"
    )


# LLM: 只按既有错误码前缀选择建议，不把提示文本当成重试授权或自动执行策略。
# 函数用途: 为连续工具失败提供对应恢复提示。
def _recovery_hint_for_failure_class(failure_class: str) -> str:
    for prefixes, hint in _RECOVERY_HINT_BY_CODE_PREFIX:
        if failure_class.startswith(prefixes):
            return hint
    return (
        "该工具连续失败。停止原样重试，换一种做法：换工具、拆步骤、或换实现路径。"
    )


# LLM: 在唯一装配点绑定原模型运输和收口响应处理；unknown原因延后读当前halt，保留原顺序与prompt/response归属。
# 函数用途: 为轮限、显式硬门、未知副作用和无动作闸共用收口过程，不新增模型重试或执行工具。
def _final_response_after_halt(
    agent,
    params: ToolLoopExecuteParams,
    tool_rounds: int,
    *,
    reason: str = "",
    runtime_reason: str = "TOOL_ROUND_LIMIT_REACHED",
):
    return generate_tool_loop_closeout(
        build_prompt=partial(build_tool_loop_prompt, agent, params),
        generate_response=lambda prompt: generate_model_response(
            ModelGenerateParams(agent=agent, params=params, prompt=prompt, tool_rounds=tool_rounds)
        ),
        prepare_handoff_response=partial(without_tool_call_after_limit, params, reason=reason),
        read_runtime_reason=lambda: (
            unknown_outcome_runtime_reason(getattr(params, "unknown_outcome_halt", None))
            if reason == "unknown_outcome" else runtime_reason
        ),
    )


# LLM: 顺序即优先级：子代理授权阶段收口先判，同调用同失败上限（主/子代理）次之；命中后原重复失败机制按既有 halt 早退，
#   不再追加相反的返工提示；unknown 副作用收口最后判。只改当前回合易失参数。
# 函数用途: 按固定顺序为一次工具结果更新各类本轮收口标记。
def _mark_tool_call_halts(agent, record: ToolCallRecordParams) -> None:
    _mark_authorization_failure_halt(record)
    _mark_identical_failure_halt(record)
    _mark_repeated_failure_halt(agent, record)
    _mark_unknown_outcome_halt(agent, record)


# LLM: 空正文预算只认「本次实际执行成功、非重放」的进展事实：旧成功回执重放时 ok=True、
#   handler_executed=False、operation.replayed=True，不能算新完成的工作（review36 R36-1）。
#   只读结构化字段，不改 executed_tools 的全局统计口径。
# 函数用途: 判断一条工具结果是否为本次真实执行成功（非重放）。
def _fresh_execution_success(result: object) -> bool:
    if not result.ok or not result.handler_executed:
        return False
    operation = getattr(result, "operation", None)
    if operation is None:
        return True
    return (
        getattr(operation, "status", "") == "succeeded"
        and bool(getattr(operation, "handler_executed", False))
        and not bool(getattr(operation, "replayed", False))
    )


# LLM: 成功工具账分两口径：executed_tools 保持全局原义（含重放成功），fresh_successful_tools
#   只记本次真实执行成功（空正文预算判据，review36 R36-1）。
# 函数用途: 记录一条成功结果的工具账（全局成功列表 + 新鲜成功事实）。
def _record_successful_tool(loop_params, result) -> None:
    loop_params.executed_tools.append(result.tool_name)
    if _fresh_execution_success(result):
        loop_params.fresh_successful_tools.append(result.tool_name)


# LLM: Archive once, then feed the same bounded projection to text and native histories before any
# later compact/window logic; do not let raw result refs bypass this choke point. Optional decision
# hints only append to that shared display and never change results, ledgers or refs.
#   收起的工具被盲调且参数校验失败时，reload_schema_after_blind_call 把它加进下一次请求的临时可见名单并附一行提示。
# 函数用途: 记录一次工具调用、更新运行事实，并把安全结果及可忽略的可选建议续入下一轮模型上下文。
def _record_tool_call(agent, record: ToolCallRecordParams) -> None:

    payload = record.payload
    settle_required_action(
        record.params.effective_contract_snapshot,
        record.call,
        record.result,
    )
    deferred = record.deferred and not record.result.handler_executed
    guardrail_hint = "" if deferred else record_tool_guard_observation(
        agent,
        record.params,
        record.call,
        record.result,
    )
    if not deferred:
        _mark_tool_call_halts(agent, record)
    if record.result.ok:
        _record_successful_tool(record.params, record.result)
    archive_record = archive_tool_call_record(agent, record)
    _load_discovered_tools(record.params, archive_record, agent=agent)
    schema_hint = reload_schema_after_blind_call(agent, record.params, archive_record)
    archive_tool_call_if_enabled(
        agent,
        record.params,
        archive_record,
        tool_round=record.tool_rounds,
        tool_index=record.idx,
    )
    persist_tool_runtime_ledger(agent, archive_record)
    record.params.archive_tool_calls.append(archive_record)
    update_runtime_fact_progress_if_enabled(agent, record.params, tool_round=record.tool_rounds)
    result_rendered = render_tool_result_for_live_prompt(record.result, archive_record)
    result_rendered += _optional_result_hints(agent, record, archive_record) + schema_hint
    # 决策发起的宿主调用换 [host-action-record] 标签并标 actor：text 下同链展示；native 下它不是 IR 承载条目，
    # 会按 runtime.guidance 转发到模型，不伪造 assistant tool_use。
    tag, suffix = ("tool", "") if record.actor == "model" else ("host-action", f" actor={record.actor}")
    record.params.tool_context.append(
        f"[{tag}-record round={record.tool_rounds} index={record.idx}{suffix}]\n"
        f"{render_tool_payload_for_live_prompt(record.model_payload)}\n"
        f"[{tag}-output-record round={record.tool_rounds} index={record.idx}{suffix}]\n"
        f"{result_rendered}"
    )
    # 灰度双轨：native 下同时把这次「调用+结果」记进结构化 IR 历史（与上面的文本
    # tool_context 共存），供出站翻成原生 messages；text 协议下完全不走这里。
    _record_tool_post_archive(agent, record, archive_record, result_rendered)
    record_input_wait(agent, record.params, record.result)
    task_rejected_actions.sync_task_rejected_actions(agent, record.params)
    if guardrail_hint:
        record.params.tool_context.append(f"[tool-loop-guardrail-hint]\n{guardrail_hint}")
    append_long_content_recovery_context(record)
    progress = record_runtime_subagent_tool_progress(agent, record)
    # 使用同次真实阶段产物投影，不能把读工具成功/心跳当作合同进展。
    if not deferred:
        record_readonly_stall(agent, record, stage_progress=progress)
    if progress:
        record.params.tool_context.append(_task_local_progress_context(progress))


# LLM: 搜索展示事实后写，存储失败显式上抛；调用点必须在原工具归档及IR追加之后。
# 函数用途: 保存线程加载名而不让持久化失败丢掉已完成工具的证据。
def _record_tool_post_archive(agent, record, archive_record, result_rendered):

    _record_tool_call_ir_if_native(record, result_rendered)
    tool_discovery.persist_discovered_tools(agent, record.params, archive_record)
    _observe_turn_asset_mutations(agent, record, archive_record)


def _observe_turn_asset_mutations(agent, record, archive_record):
    """把工具完成事实记在当前尝试的账本中，Compact 参数副本共用同一本账。"""
    try:
        if not getattr(getattr(agent, 'config', None), 'enable_self_learning', False):
            return
        params = record.params
        if getattr(params, 'context_scope', '') == 'task_local':
            return
        mutation_book = current_mutation_book(getattr(params, 'run_id', ''), getattr(params, 'attempt_id', ''))
        if mutation_book is None or mutation_book.registered:
            return

        home = agent.home_paths.owner_home_dir
        # 原账本聚合目标、执行与归属，整个尝试只维护同一份聚合状态。
        if not mutation_book.mutations:
            mutation_book.mutations.append({})
        state = mutation_book.mutations[0]

        book = state.setdefault('asset_mutations', {'targets': {}, 'evidence_tags': []})
        members = list(book.get('member_of', []))
        for method_id in getattr(params, 'in_use_method_ids', ())[:32]:
            if isinstance(method_id, str) and method_id.startswith('owner:'):
                members.append({'kind': 'skill', 'id': method_id.partition(':')[2]})
        attrs = getattr(params, 'task_attributes', {}) or {}
        for kind in ('skill', 'workflow'):
            identifier = attrs.get(kind + '_id')
            if isinstance(identifier, str):
                members.append({'kind': kind, 'id': identifier.removeprefix('owner:')})
        book['member_of'] = normalize_member_of(members)
        value = dict(evolution_receipt(getattr(record.result, 'output', {})))
        value.update(ok=record.result.ok, error_code=getattr(record.result, 'error_code', ''))
        args = getattr(record.call, 'arguments', None)
        if not isinstance(args, dict):
            args = archive_record.get('parameters', {})
        AssetMutationLedger().observe(state, getattr(record.call, 'tool_name', '') or archive_record.get('tool', ''),
            args, value, owner_home=home, workspace_root=agent.root,
            call_id=getattr(record.call, 'call_id', '') or archive_record.get('call_id', ''),
            archive_ref=str(archive_record.get('raw_archive_path') or ''))
    except Exception:
        return


# LLM: 三点沿原归档信封消费结构化事实（web_fetch / run_command 验证或成功写入 stale / 插件观察）；
# 交付复核写入与命令共用每条记录一次约束。只追加 text/native 共用后缀，不改结果、归档、refs 或收口，取消上抛。
# 函数用途: 在唯一展示钩子交付原信封及可忽略建议；不加新通道，改动须核对两种协议展示与原事实保持测试。
def _optional_result_hints(agent, record: ToolCallRecordParams, archive_record: dict[str, object]) -> str:

    hints = (
        external_material_order.external_material_order_hint(agent, record, archive_record),
        decision_delivery_quality.delivery_quality_hint(agent, record, archive_record),
        decision_action_candidate.action_candidate_hint(agent, record, archive_record),
    )
    return "".join("\n" + hint for hint in hints if hint)


# LLM: 复用正式搜索/凭据信封的有序投影；顺序保存在原live_archive_state中随replace续轮，旧set读口不变，不授予权限。
# 函数用途: 在下一模型调用前按首次发现顺序追加Schema，不让集合排序改写既有前缀。
def _load_discovered_tools(params: ToolLoopExecuteParams, archive_record: dict[str, object], *,
                           agent: object = None) -> None:

    names = tool_search_state.ordered_carried_loaded_tool_names([archive_record])
    if names and discovery_cache_pinned(agent):
        # 缓存钉住：本段不改下一次请求的原生工具表，定义已随 tool_search 结果给出；线程发现账照旧在归档后登记。
        return
    existing = tool_search_state.ordered_loop_loaded_tool_names(params)
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        state = {}
        params.live_archive_state = state
    ordered = tuple(dict.fromkeys((*existing, *names)))
    state["loaded_tool_order"] = ordered
    loaded = getattr(params, "loaded_tool_names", None)
    if isinstance(loaded, list):
        params.loaded_tool_names = list(ordered)
    elif isinstance(loaded, set):
        loaded.update(names)


# LLM: Native history must carry the reducer output, never the raw executor projection; otherwise
# large-output refs bypass the canonical read_artifact recovery contract. 只有模型发起（actor=model）的调用才有
# 配对的 assistant tool_use，决策发起的宿主调用不进 IR 配对（它经 tool_context 的 [host-action-record] 块转发）。
# 函数用途: 把工具调用与有界、可恢复的结果正文追加到原生模型历史。
def _record_tool_call_ir_if_native(
    record: ToolCallRecordParams,
    result_rendered: str,
) -> None:
    """Append the exact canonical pair with the shared bounded model projection."""
    if record.actor != "model" or not native_tool_use_active(record.params):
        return
    record_tool_call_ir(
        record.params,
        tool_rounds=record.tool_rounds,
        call=record.model_visible_call,
        result=record.result.with_live_prompt_projection(result_rendered),
    )


# LLM: 仅序列化传入的结构化进度与错误，不读取文件或替调用方关闭进度项。
# 函数用途: 将当前任务的进度证据投影为工具上下文文本。
def _task_local_progress_context(progress: dict[str, object]) -> str:
    load_error = progress.get("load_error")
    status_save_error = progress.get("status_save_error")
    return "\n".join(
        [
            "[task-local-progress]",
            f"summary: {progress.get('summary', '')}",
            f"latest_written_path: {progress.get('latest_written_path', '')}",
            f"headings: {progress.get('headings', [])}",
            f"next_action: {progress.get('next_action', '')}",
            f"latest_tool_progress_ref: {progress.get('latest_tool_progress_ref', '')}",
            f"load_error: {load_error}" if isinstance(load_error, dict) else "",
            f"status_save_error: {status_save_error}" if isinstance(status_save_error, dict) else "",
            "policy: follow next_action; avoid duplicating recorded headings. "
            "If next_action mentions output.json, stop product-body writes and close out with structured refs.",
        ]
    )


# LLM: 只检查实际executed_tools记录，不将计划、工具可用性或子代理结果当成已派工。
# 函数用途: 判断本轮是否确实调用过子代理编排工具。
def _executed_subagent_orchestration(params: ToolLoopExecuteParams) -> bool:
    return any(str(item or "") in _ORCHESTRATION_TOOLS for item in params.executed_tools or [])


# LLM: 从本轮状态取走延后调用，按当前工具/协议快照逐条重建；无效项记原错误，不扩张工具权限。
# 函数用途: 恢复可继续执行的延后规范工具调用。
def _pop_pending_deferred_tool_calls(params: ToolLoopExecuteParams) -> list:

    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return []
    value = state.pop("pending_deferred_tool_calls", [])
    if not isinstance(value, list):
        return []
    calls = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict) or not str(item.get("tool") or "").strip():
            continue
        try:
            calls.append(
                runtime_contracts.canonical_tool_call_from_persisted_payload(
                    item,
                    runtime_snapshot=params.tool_runtime_snapshot,
                    protocol_snapshot=params.tool_protocol_snapshot,
                    run_id=params.run_id,
                    turn_id=f"{params.run_id}:deferred-resume",
                    attempt_id=str(
                        params.attempt_id or params.request_id or params.run_id or "attempt"
                    ),
                    fallback_call_id=f"deferred-{index}",
                )
            )
        except ValueError as exc:
            params.tool_context.append(
                "[tool-system:deferred-call-rejected]\n"
                f"{type(exc).__name__}: {exc}"
            )
    return calls


# LLM: 复用原提示构建链；构建失败返回空串给既有收尾流程，不发送模型请求。
# 函数用途: 为清理延后工具调用准备当前提示。
def _deferred_drain_prompt(agent: object, params: ToolLoopExecuteParams) -> str:
    try:
        return build_tool_loop_prompt(agent, params)
    except Exception:
        return ""
