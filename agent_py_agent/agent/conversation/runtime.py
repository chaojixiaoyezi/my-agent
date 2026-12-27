# LLM: 后台稳定 task 身份与逐轮请求分离；唤醒共用 coordinator 软指导，不能生成永久禁写或额外授权。
#   便宜检查由实时配置控制，只跳过可证明无候选的查询，原取消、事件、通知和低频对账每拍保持推进。
# 上下文和历史准备通过独立模块调用，修改执行顺序时同步后台历史、取消、Compact 和投递回归。
# 进度计算和供应退避各有独立实现；本模块保留配置组装、实例寿命、读取时机、租约和持久落账。
# Goal、scheduler run、投递地址与执行 claim 各守原事实源；持久任务续接不虚构聊天请求，来源消费仍归原编排。
# 能力事件开始的工作片也可能完成任务，公开交付须读当前任务状态，不能仅凭原唤醒原因永久静默。
# 原 wake 队列在预扫及领取后重查；历史失败不能绕过已接续子代理的当前状态与未读完成信封。
# 合法冻结交付须先于普通终态工作过滤恢复；任务结束不确认欠发回复，取消抑制和去重仍归原交付层。
# 模块用途: 编排后台唤醒和工作片、共同工具回复槽与已外发补账恢复；actual未结保原来源与租约，不改模型/通知/历史及原权限主链。
from __future__ import annotations

import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import field, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..agent_core.orchestration.coordinator_policy import coordinator_tool_boundary_text
from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..backends.errors import (
    is_provider_transient_error,
    is_provider_usage_limit_error,
)
from ..common import step_looks
from ..common.disk_full import is_disk_full
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..concurrency.daemon_executor import job_result
from ..concurrency.interrupt import is_interrupted as is_interrupted
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_MS
from ..io.sqlite_scope import sqlite_connection_scope, sqlite_owner_lane
from ..runtime_errors import compact_error_message, fallback_error_code
from ..scheduler.monitor_attention import ATTENTION_DELIVERY_WAKE_FIELD, request_attention_flush
from ..settings.config import DEFAULT_EXECUTION_PERSISTENCE
from ..settings.runtime_guard_config import runtime_guard_int
from ..settings.thread_model_selection import is_model_configuration_unavailable
from ..tooling.mcp_surface import HOST_TOOL_SURFACE_KEY, bound_run_tool_surface, recorded_surface
from . import background_claim
from .authority import (
    CONVERSATION_BACKGROUND_SUBAGENT_PHASE_ATTR,
    CONVERSATION_BACKGROUND_WAKE_SIGNAL_IDS_ATTR,
    CONVERSATION_BACKGROUND_WAKE_SNAPSHOT_IDS_ATTR,
    CONVERSATION_EXECUTION_CWD_ATTR,
    CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR,
    CONVERSATION_REQUEST_ID_ATTR,
    CONVERSATION_RUNTIME_WORKSPACE_ROOTS_ATTR,
    CONVERSATION_SESSION_TASK_ID_ATTR,
    CONVERSATION_TASK_TURN_ACTIVE_ATTR,
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
)
from .background_context import (
    BACKGROUND_PENDING_WAKE_PROMPT_LIMIT_COUNT,
    _has_plugin_zero_tool_goal,
    policy_snapshot_from_request,
)
from .background_delivery import (
    ROUTE_EXTERNAL,
    BackgroundDeliveryDependencies,
    _delivery_satisfies_request,
    background_delivery_idempotency_key,
    background_owner_delivery_committed,
    background_route_ownership,
    cached_owner_delivery,
    channel_supports_transcript,
    committed_source_replies,
    frozen_owner_delivery,
    message_tool_delivery_reason,
    mirror_message_tool_deliveries,
    record_background_response,
)
from .background_execution import (
    BackgroundCapacityDeferred,
    BackgroundCompactPreflightDeferred,
    BackgroundCompactSliceYield,
    BackgroundExecutionDependencies,
    BackgroundExecutionResult,
    collect_background_execution_result,
    invoke_background_turn,
)
from .background_goal import (
    GoalContinuationDependencies,
    continue_goal_after_report,
    stop_goal_after_error,
)
from .background_progress_policy import next_no_progress_streak, policy_failure_backoff
from .background_recovery import BackgroundRecoveryGuard
from .background_routing import (
    BackgroundRouteDependencies,
    default_route_target,
    resolve_background_route,
)
from .background_shutdown import (
    BackgroundAdmissionClosed,
    BackgroundCommitRefused,
    background_slice_commit_scope,
    commit_background_slice,
    current_slice_restart_parked,
    current_slice_stopping,
)
from .background_supply_backoff import (
    QUOTA_NOTICE_REPORT_REASON as _QUOTA_NOTICE_REPORT_REASON,
)
from .background_supply_backoff import (
    ProviderSupplyBackoff,
    SupplyNotice,
    SupplyNoticeUnroutable,
    alternate_supply_routes,
    consume_with_supply_guard,
)
from .background_tool_policy import (
    EXTENSION_TOOLS_INHERIT,
    SCHEDULED_WAKE_REASONS,
    SUBAGENT_WORK_PHASES,
    BackgroundToolPolicyRequest,
    background_tool_policy_decision,
)
from .compact_guard import is_provider_quota_failure
from .host_notices import host_notice, queue_host_notice
from .learning_source import LEARNING_SOURCE_KEY, background_projection
from .models import (
    SESSION_MESSAGE_WAKE_REASON,
    SESSION_TASK_WAKE_REASON,
    SUBAGENT_LIFECYCLE_WAKE_REASONS,
    THREAD_TASK_LINK_ACTIVE_STATUS,
    THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES,
    ConversationThread,
    ObservationEvent,
    WakeSignal,
    new_id,
)
from .run_claim import (
    claim_heartbeat_interval_seconds,
    suspend_user_input_lane_view,
    user_input_lane_view,
    user_input_turn_on_lane,
)
from .session_tasks import SESSION_TASK_CANCELLED, SESSION_TASK_TERMINAL_STATUSES
from .store import ConversationStore

# 连续失败次数由原 Store 持久化；普通失败达阈值后停用策略（阈值只在 store_progress 定义一次）。
from .store_layout import ConversationStorage
from .store_observations import ObservationStore
from .store_progress import _POLICY_FAILURE_RETIRE_AFTER_COUNT, ProgressStore
from .store_wakes import (
    WakeStore,
    _kept_db_family_stamp,
    forget_planning_dir_revision,
    install_observation_planner_notifier,
    install_progress_planner_notifier,
    planning_dir_revision,
)
from .technical_continuation import USER_INPUT_YIELD_WAKE_REASON
from .wake_attempt_tracking import _EXPLICIT_BACKGROUND_CLOCK as _EXPLICIT_BACKGROUND_CLOCK
from .wake_attempt_tracking import (
    current_wake_attempt,
    isolate_wake_batch,
    track_wake_attempt,
    wake_attempt_deferred,
    wake_attempt_waiting,
)
from .wake_domain_closeout import WAKE_POISON_NOTICE_SOURCE, close_out_abandoned_source
from .wake_poison import (
    WAKE_ATTEMPT_PATH_CLAIMED,
    WAKE_ATTEMPT_PATH_QUOTA_FALLBACK,
    WAKE_ATTEMPT_PATH_REDELIVERY,
    WAKE_POISON_BACKOFF_MAX_SECONDS,
    WAKE_VERDICT_FAILURE,
    WAKE_VERDICT_NEUTRAL,
    WakePoisonState,
    next_poison_state,
    poison_backoff_seconds,
    quarantine_decision,
    verdict_for_error,
)


# Scheduled wakes resume the same Agent with typed state.  Runtime boundaries
# are authoritative, but the model chooses the work plan and tool sequence.
def _scheduled_continuation_prompt(reason: str) -> str:
    return (
        "This is a continuation turn for the same durable task, not a new user "
        "message. Use the persisted objective, Active Wake Signal, task state, "
        "available tools, and evidence references to decide the next useful action. "
        "When Subagent Completion Inputs are present, consume their bounded final "
        "messages or exact final_report_ref values instead of guessing managed paths. "
        "Cursors, queues, permissions, coverage, cancellation state, and source "
        "references are runtime boundaries; they do not prescribe analysis, "
        "delegation, review, or reporting. Do not repeat work already proved "
        "complete or ask for an answer when no user message is pending. Continue "
        "useful work when possible, yield when the task is genuinely waiting, and "
        "claim completion only when current evidence supports the objective."
        f"\nWake reason: {reason}"
    )


# Child lifecycle facts wake the same Agent; they do not select a workflow.
_SUBAGENT_INTEGRATION_WAKE_PROMPT = (
    "A subagent lifecycle event resumed this same task. Read the typed wake "
    "signal, objective, persisted artifacts, tool records, and evidence "
    "references. Each subagent-completion.v1 envelope carries that child's "
    "bounded completion_message plus exact final_report_ref, declared_output_refs, "
    "and artifact_refs. Consume the current metadata envelope and, when "
    "metadata.events exists, every completion envelope inside that batch; "
    "read final_report_ref before guessing or searching for an output directory. "
    + DEFAULT_EXECUTION_PERSISTENCE
    + " "
    "A host-owned child status is lifecycle authority, while completion prose is "
    "integration evidence and cannot declare the root objective complete. Decide "
    "the next action from current facts "
    "and available capabilities. The runtime does not require a particular "
    "child count, role, review path, integration order, or tool. Current Task "
    "Runtime State and current tool results are authoritative for task identity, "
    "source identity, counts, coverage, and terminal state; never substitute those "
    "facts from child prose, an earlier assistant message, or a derived artifact. "
    "For subagent_capability_request_open, read metadata.capability_request and "
    "metadata.parent_tool_authority as host facts. A capability grant/deny is the "
    "direct parent's scoped control decision, never an end-user TUI approval. If "
    "all_requested_tools_grantable is true, those exact tools are already inside "
    "the parent's authority ceiling. When that fact is true and no typed owner/workspace "
    "conflict exists, resolve it with grant directly; do not deny merely because the "
    "current model-facing catalog hides child-requested tools. If unavailable_tools is "
    "non-empty, grant will fail closed. "
    "后续工具调用仍由当前 owner 的工具权限策略裁决；能力授予不绕过审批，也不意味着已有授权的动作必须再次询问用户。"
    + coordinator_tool_boundary_text()
    + " "
    "If the structured projection says rows were omitted, use the supplied refs "
    "or wait for another lifecycle event before reporting them. Do not ask the user "
    "how to find an already delivered child result when its completion message or "
    "readable report ref is present. Avoid duplicate work and polling. "
    "If known objective gaps remain and the available tools or child capacity can still address "
    "them, continue authorized work instead of returning a partial final report. Report completion "
    "only when the current objective and runtime facts support it. Reconcile the canonical "
    "task_progress plan on every child completion: explicit covers are already credited by the "
    "host; for an unbound child, update only the exact existing item ids that your own delegation "
    "and current evidence prove complete, and do not rely on title similarity alone. Do not create a "
    "duplicate plan or leave proved-complete original items stale before final. Describe unresolved limitations "
    "only when they are genuine current blockers or the user has paused or redirected the task."
)


_GOAL_SUBAGENTS_ACTIVE_PROMPT = (
    "\n\nStructured runtime fact: one or more subagents related to this exact goal task are still "
    "nonterminal. Their lifecycle events will wake this same goal again. Treat this as current "
    "state, not as a required workflow: decide whether to continue parent work, guide, "
    "delegate, wait, or yield from the objective and available evidence. Nonterminal child state "
    "alone cannot prove the goal complete."
)

# LLM: 后台提示只投影本轮冻结的 Goal 与事件；同线程其他目标不成为当前回合的派工需求。
# 函数用途: 根据结构化唤醒生成说明，保留普通后台、目标续跑和子代理回报的既有分流。
def background_prompt(
    reason: str,
    *,
    goal: object | None = None,
    other_goals: tuple[object, ...] = (),
    goal_subagent_phase: str = "",
    wake_signal: dict[str, Any] | None = None,
) -> str:
    normalized_reason = str(reason or "").strip().lower()
    if normalized_reason == "scheduled_job_due":
        wake = wake_signal if isinstance(wake_signal, dict) else {}
        metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
        prompt = str(metadata.get("scheduler_prompt") or "").strip()
        return (
            "这是当前用户先前在同一会话中登记的持久计划，现在已经到点。"
            "把下面的内容当作该用户本轮的真实要求，结合这条会话已有上下文直接执行；"
            "普通回复仍由你根据真实执行结果自然撰写。\n\n" + prompt
        )
    if normalized_reason == USER_INPUT_YIELD_WAKE_REASON:
        wake = wake_signal if isinstance(wake_signal, dict) else {}
        metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
        prompt = str(metadata.get("scheduler_prompt") or "").strip()
        return (
            "这是同一个到点持久计划的续跑：上一片在工具轮边界把会话让给了新到的用户消息，计划还没有做完。"
            "上一片已执行的工具记录随本片保留；不要重复已经完成的动作，从未完成处接着执行，"
            "普通回复仍由你根据真实执行结果自然撰写。\n\n" + prompt
        )
    if goal is not None and normalized_reason in {
        "thread_goal_continue",
        *SUBAGENT_LIFECYCLE_WAKE_REASONS,
    }:
        from .goal_prompting import continuation_prompt

        prompt = continuation_prompt(goal, other_goals=other_goals)
        if goal_subagent_phase == "subagents_active":
            return prompt + _GOAL_SUBAGENTS_ACTIVE_PROMPT
        if goal_subagent_phase == "subagents_terminal":
            return prompt + "\n\n" + _SUBAGENT_INTEGRATION_WAKE_PROMPT + f"\n唤醒原因:{reason}"
        return prompt
    if normalized_reason == "thread_goal_continue":
        return "Continue working toward the active thread goal. Call get_goal first."
    if normalized_reason == "managed_process_exited":
        return ("当前会话先前启动的受管后台命令已结束，退出状态和日志引用在结构化唤醒事实中。"
                "核对相关结果，向用户汇报；若原任务仍进行中则继续相关工作。"
                "命令退出不等于任务验证通过，不重跑原命令，不重新开启已经结束或暂停的目标。")
    if normalized_reason in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return _SUBAGENT_INTEGRATION_WAKE_PROMPT + f"\n唤醒原因:{reason}"
    if normalized_reason in SCHEDULED_WAKE_REASONS:
        return _scheduled_continuation_prompt(reason)
    return (
        "The same Agent was resumed by a structured background event. Use the "
        "persisted user objective, task state, evidence, and currently available "
        "capabilities to decide the next action; the wake reason does not impose "
        f"a workflow.\nWake reason: {reason}"
    )


def wake_signal_payload(signal: WakeSignal | dict[str, Any] | None) -> dict[str, Any] | None:
    if isinstance(signal, WakeSignal):
        return signal.to_dict()
    return dict(signal) if isinstance(signal, dict) else None


# LLM: observation 批次身份必须同时包含 thread 与 root task；同线程旧任务的
# unknown 恢复门不能吞并或阻塞新任务事件。
# 函数用途: 按会话和根任务拆分待处理观察，保持原始到达顺序。
def observations_by_thread_and_task(
    observations: list[ObservationEvent],
) -> dict[tuple[str, str], list[ObservationEvent]]:
    grouped: dict[tuple[str, str], list[ObservationEvent]] = {}
    for observation in observations:
        key = (observation.thread_id, str(observation.root_task_id or ""))
        grouped.setdefault(key, []).append(observation)
    return grouped


def first_root_task_id(observations: list[ObservationEvent]) -> str:
    return next((item.root_task_id for item in observations if item.root_task_id), "")


def now(value: float | None = None) -> float:
    return float(time.time() if value is None else value)


# Conversation runtime channel snapshots


class ChannelMessageRuntime:
    def __init__(self, *, runtime: BackgroundMainAgentRuntime, store: ConversationStore):
        self.runtime = runtime
        self.store = store

    def receive(self, request: dict) -> ConversationThread:
        current = now(request.get("now"))
        thread = self.store.threads.get_or_create(
            {
                "canonical_user_id": request.get("canonical_user_id", ""),
                "channel": request.get("channel", ""),
                "channel_conversation_id": request.get("channel_conversation_id", ""),
                "channel_user_id": request.get("channel_user_id", ""),
                "reuse_latest_for_user": True,
                "owner_id": _agent_owner_id(self.runtime.agent),
                "owner_home": _agent_owner_home(self.runtime.agent),
                "now": current,
            }
        )
        self.store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user",
                "content": request.get("content", ""),
                "channel": request.get("channel", ""),
                "now": current,
            }
        )
        from .goal_progress_fuse import reset_goal_progress_fuse

        reset_goal_progress_fuse(self.store, thread.thread_id)
        request_attention_flush(self.runtime.agent, channel=request.get("channel"),
                                actor_id=request.get("channel_user_id"),
                                conversation_id=request.get("channel_conversation_id"))
        if request.get("run_background", True):
            self.runtime.run_once(
                {
                    "thread_id": thread.thread_id,
                    "reason": "incoming_channel_message",
                    "route_channel": request.get("channel", ""),
                    "route_target": request.get("channel_conversation_id", ""),
                    "now": current,
                }
            )
        latest = self.store.threads.load(thread.thread_id)
        if latest is None:
            raise KeyError(f"unknown conversation thread: {thread.thread_id}")
        return latest


def _agent_owner_id(agent: object) -> str:
    home_paths = getattr(agent, "home_paths", None)
    return str(getattr(home_paths, "owner_id", "") or "")


def _agent_owner_home(agent: object) -> str:
    home_paths = getattr(agent, "home_paths", None)
    return str(getattr(home_paths, "owner_home_dir", "") or "")


# Conversation runtime worker
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from ..agent_core.runtime.loop_models import RunParams
from ..runtime_errors import DataCorruptionError
from .channels import (
    PROACTIVE_PUSH_CHANNELS,
    DeliveryContext,
    DeliveryServiceProtocol,
    FakeDeliveryService,
    ReplyEnvelope,
    project_user_reply,
)
from .models import BackgroundDeliveryCommit as BackgroundDeliveryCommit
from .models import BackgroundMainAgentReport


# LLM: 执行片的会话编号由宿主分配，不能复用稳定 task/wake ID；同片 Compact 仍沿原编号，外发重投保留冻结 metadata。
# 类用途: 绑定一次后台执行的线程、触发事实和会话回合，避免多次续做覆盖此前历史。
@dataclass(frozen=True)
class BackgroundRunRequest:
    thread_id: str
    task_id: str = ""
    reason: str = "scheduled_progress_report"
    route_channel: str = "internal"
    route_target: str = ""
    now: float = 0.0
    wake_signal: dict[str, Any] | None = None
    conversation_turn_id: str = field(default_factory=lambda: new_id("background-turn"))
    host_session_task_id: str = ""
    delivery_context: dict[str, str] | None = field(default=None, kw_only=True)




# LLM: 一次采样冻结精确目标、兄弟目标状态与 child phase；兄弟目标不是本回合的执行范围。
#   durable_task_id/objective 是 _goal_runtime_context 已核实的 Goal 或原 scheduler run 来源，线程和任务必须匹配：
#   这个编号不是普通用户请求，没有对应的历史用户消息；目标是否 active 都保留，供宿主事件区分任务来源与历史请求。
# 类用途: 固定一次后台模型调用所见的目标、任务目录和子代理阶段，避免采样中途漂移。
@dataclass(frozen=True)
class GoalRuntimeContext:
    goal: object | None = None
    task_objective: str = ""
    task_path: str = ""
    subagent_phase: str = ""
    state_error: str = ""
    other_goals: tuple[object, ...] = ()
    durable_task_id: str = ""
    durable_task_objective: str = ""
    session_task_origin: tuple[object, str] | None = None




# LLM: 同一后台轮冻结 Goal/child phase；Goal 与 scheduler run 的持久编号都不是聊天请求，先按原存储核实线程归属。
# 原始用户历史不裁剪；拆开的命名目标不得把整条多目标消息重新作为各自的任务。只读，不改历史或任务账。
# 原 Goal 或 scheduler run 核实的来源记进 durable_task_id/objective；宿主事件与历史查找共用同一份身份。
# 函数用途: 固定后台续接的正确用户要求与子树阶段，避免新任务完成后主代理回去回答旧任务。
def _goal_runtime_context(
    agent: object,
    store: ConversationStore,
    request: BackgroundRunRequest,
) -> GoalRuntimeContext:
    """Resolve one exact goal and freeze the child phase for this background turn."""
    task_id = str(request.task_id or "").strip()
    if not task_id:
        return GoalRuntimeContext()
    task_objective, task_path, link_error = _background_task_continuation_fields(
        store,
        request.thread_id,
        task_id,
    )
    phase = ""
    state_error = link_error
    if str(request.reason or "").strip().lower() in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        phase, phase_error = _goal_subagent_phase(agent, task_id)
        state_error = phase_error or link_error
    try:
        wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
        metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
        goal = store.goals.load(request.thread_id, goal_id=str(metadata.get("goal_id") or ""), task_id=task_id)
    except Exception:
        return GoalRuntimeContext(
            task_objective=task_objective,
            task_path=task_path,
            subagent_phase=phase,
            state_error=state_error or "goal_state_load_error",
        )
    origin_task_id, origin_objective = _durable_goal_origin(goal, request.thread_id, task_id)
    scheduled_run_id = ""
    if not origin_task_id:
        from ..scheduler.execution import execution_run

        scheduled = execution_run(agent, request)
        if scheduled is not None:
            origin_task_id, origin_objective = str(scheduled["run_id"]), str(scheduled["prompt"])
            scheduled_run_id = origin_task_id
    from .execution_threads import lifecycle_session_task_origin

    session_origin = lifecycle_session_task_origin(store, request.thread_id, task_id, request.wake_signal,
        reason=request.reason)
    if session_origin is not None:
        session_task, session_objective = session_origin
        if origin_task_id and origin_task_id != session_task.task_id:
            raise DataCorruptionError('SESSION_TASK_LIFECYCLE_ORIGIN_CONFLICT')
        origin_task_id, origin_objective = session_task.task_id, session_objective
        task_objective = session_objective
    if session_origin is None and not origin_task_id:
        from .execution_threads import lifecycle_session_message_origin

        message_origin = lifecycle_session_message_origin(store, request.thread_id, task_id, request.wake_signal,
            reason=request.reason)
        if message_origin is not None:
            origin_task_id, origin_objective = message_origin
            task_objective = origin_objective
    if not link_error and _is_active_turn_lifecycle_continuation(request, task_objective):
        task_objective = _background_request_objective(
            store, request, durable_task_id=origin_task_id, session_origin=session_origin, origin_resolved=True,
            scheduled_run_id=scheduled_run_id,
        ) or task_objective
    if (
        goal is None
        or str(getattr(goal, "task_id", "") or "").strip() != task_id
        or str(getattr(goal, "status", "") or "").strip().lower() != "active"
    ):
        return GoalRuntimeContext(
            task_objective=task_objective,
            task_path=task_path,
            subagent_phase=phase,
            state_error=state_error,
            durable_task_id=origin_task_id, durable_task_objective=origin_objective,
            session_task_origin=session_origin,
        )
    if not phase and not state_error:
        phase, state_error = _goal_subagent_phase(agent, task_id)
    goals, goals_error = store.goals.list_report(request.thread_id)
    return GoalRuntimeContext(
        goal=goal,
        task_objective=str(goal.objective),
        task_path=task_path,
        subagent_phase=phase,
        state_error=state_error or ("goal_state_load_error" if goals_error else ""),
        other_goals=tuple(item for item in goals if item.goal_id != goal.goal_id),
        durable_task_id=origin_task_id, durable_task_objective=origin_objective,
        session_task_origin=session_origin,
    )


# LLM: Goal 的持久任务编号只有在这个 Goal 属于本线程、且任务编号与本次唤醒任务完全相同时才算已核实；已核实的编号
#   不是普通用户请求，没有对应的历史用户消息。只读已加载的 Goal 对象，不管目标是否 active。
# 函数用途: 给出已核实的 Goal 任务来源（任务编号与目标原文），未核实时返回两个空串。
def _durable_goal_origin(goal: object, thread_id: str, task_id: str) -> tuple[str, str]:
    if (goal is None or str(getattr(goal, "thread_id", "") or "") != thread_id
            or str(getattr(goal, "task_id", "") or "") != task_id):
        return "", ""
    return task_id, str(getattr(goal, "objective", "") or "").strip()


# LLM: Task link owns the durable workspace and the objective of wakes without a request id.
# Lifecycle requests resolve their own user input separately; never overwrite this historical link.
# 函数用途: 读取运行目录和原始登记目标；后续回合的正文须由精确请求另取，不能改写旧登记来凑新目标。
def _background_task_continuation_fields(
    store: ConversationStore,
    thread_id: str,
    task_id: str,
) -> tuple[str, str, str]:
    try:
        link, load_error = store.tasks.load_report(task_id)
    except Exception:
        return "", "", "task_link_load_error"
    if load_error is not None:
        return "", "", "task_link_load_error"
    if link is None:
        return "", "", ""
    if (
        str(getattr(link, "task_id", "") or "").strip() != str(task_id or "").strip()
        or str(getattr(link, "thread_id", "") or "").strip() != str(thread_id or "").strip()
    ):
        return "", "", "task_link_scope_mismatch"
    if str(getattr(link, "status", "") or "").strip().lower() != THREAD_TASK_LINK_ACTIVE_STATUS:
        return "", "", ""
    return (
        str(getattr(link, "goal", "") or "").strip(),
        str(getattr(link, "task_path", "") or "").strip(),
        "",
    )


# LLM: 只从当前线程的 canonical 历史解析普通请求；调用方核实过的 Goal/调度任务没有聊天消息，按精确 ID 排除。
# 分页游标仅用于读取；其他显式请求缺失仍须报损坏，不能因同轮存在持久任务就放过。
# 函数用途: 按普通请求找回用户原话；核实过的持久任务沿原来源读取，不伪造聊天消息或吞掉历史损坏。
# LLM: 委派输入另沿准确 SessionTask ref 解析，不从生命周期正文猜原接单身份。
# LLM: scheduled_run_id 仅由调用方经 execution_run 核实同线程定时运行后传入原根号；该根号及其派生续接号
#   都由调度器生成、没有聊天消息，按结构整体排除；其他编号（含别的定时运行）仍须在历史中找到，缺失照旧报损坏。
def _background_request_objective(
    store: ConversationStore,
    request: BackgroundRunRequest,
    *,
    durable_task_id: str = "",
    session_origin: tuple[object, str] | None = None,
    origin_resolved: bool = False,
    scheduled_run_id: str = "",
) -> str:
    from .execution_threads import delegated_session_task, lifecycle_session_task_origin

    if not origin_resolved:
        session_origin = lifecycle_session_task_origin(store, request.thread_id, request.task_id, request.wake_signal,
            reason=request.reason)
    delegated = delegated_session_task(store, request.thread_id)
    if delegated is not None:
        return delegated.goal
    pending = set(_background_active_turn_request_ids(request))
    if durable_task_id and durable_task_id == request.task_id:
        pending.discard(durable_task_id)
    if scheduled_run_id:
        from ..scheduler.effect_scope import _canonical_scheduled_root

        pending = {item for item in pending if _canonical_scheduled_root(item) != scheduled_run_id}
    if session_origin is not None:
        pending.discard(session_origin[0].task_id)
    if not pending:
        return session_origin[1] if session_origin is not None else ""
    selected: list[str] = []
    before: int | None = None
    while pending:
        page = store.messages.history_page_report(request.thread_id, before=before, limit=80)
        if page.errors:
            raise DataCorruptionError("background request transcript is unreadable")
        for row in reversed(page.rows):
            metadata = row.metadata if isinstance(row.metadata, dict) else {}
            request_id = str(metadata.get(CONVERSATION_REQUEST_ID_ATTR) or metadata.get("gateway_request_id") or "")
            if row.role != "user" or metadata.get("kind") == "active_turn_user_input" or request_id not in pending:
                continue
            if row.thread_id != request.thread_id or not row.content.strip():
                raise DataCorruptionError("background request input is invalid")
            selected.append(row.content)
            pending.remove(request_id)
        if not pending:
            return "\n\n".join(([session_origin[1]] if session_origin is not None else []) + list(reversed(selected)))
        if not page.before or (before is not None and page.before >= before):
            raise DataCorruptionError("background request input is missing from its conversation")
        before = page.before
    return ""


# LLM: 一片后台工作的交付输入必须一次性冻结：模型产出、投递判定、路线能力、工具计数都来自
# 同一片 run，收口阶段不得重新采样；字段用默认值只是为了少写样板，语义上全部必填。
# 类用途: 承载 run_once 收口阶段需要的全部结构化事实。
@dataclass(frozen=True)
class _BackgroundSlicePlan:
    request: BackgroundRunRequest
    delivery_context: DeliveryContext
    channel: str
    target: str
    response: str
    deliver: bool
    delivery_reason: str
    route_supports_transcript: bool = False
    route_ownership: str = ""
    delivery_artifacts: tuple[dict[str, object], ...] = ()
    message_tool_deliveries: tuple[dict[str, object], ...] = ()
    execution_identity: dict[str, str] | None = None
    operation_verification: dict[str, object] | None = None
    assistant_commentaries: tuple[str, ...] = ()
    display_snapshot: dict[str, object] | None = None
    counters: tuple[int, int, int] = (0, 0, 0)
    runtime_status: str = ""
    runtime_reason: str = ""
    local_transcript_only: bool = False
    public_receipt: dict[str, object] | None = None
    # 本片权威工具调用归档计数；恢复或未知结果保持 None，凭据投递门不据此豁免。
    archived_tool_call_count: int | None = None
    goal_tool_progress: dict[str, object] | None = None


# LLM: 空转片判定与熔断完全同源：复用 goal_progress_fuse.slice_has_progress（成功工具调用数、
#   物化进展数、wake 时的 Goal/任务快照比较），不另写一套判据。缺基线按有进展处理，不误伤旧 wake。
# 函数用途: 判断这一片 thread_goal_continue 是否无进展，供交付决策决定是否只做本地转录。
def _background_goal_idle_slice(
    goal: object,
    request: BackgroundRunRequest,
    execution_result: object,
    *,
    agent: object,
    store: ConversationStore,
) -> bool:
    from .goal_progress_fuse import slice_has_progress

    if goal is None or str(request.reason or "").strip().lower() != "thread_goal_continue":
        return False
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    signal = SimpleNamespace(metadata=wake.get("metadata") or {})
    report = SimpleNamespace(
        tool_call_count=int(getattr(execution_result, "tool_call_count", 0) or 0),
        tool_success_count=int(getattr(execution_result, "tool_success_count", 0) or 0),
        material_progress_count=int(getattr(execution_result, "material_progress_count", 0) or 0),
        goal_tool_progress=getattr(execution_result, "goal_tool_progress", None),
    )
    task_status = _background_task_link_status(agent, request, store=store)
    return not slice_has_progress(signal, report, goal, task_status)


# LLM: 只给 thread_goal_continue 片取宿主标量（计数、结构化结束状态/原因），随冻结载荷私有保存，重投时原值还原给
#   续跑判定与扣下提示；不含模型正文、显示快照、凭据值或任意 metadata。凭据投递门的 archived_tool_call_count 不在此。
# 函数用途: 返回这一片 Goal 续跑判定要用的宿主事实；不是 Goal 片时返回 None。
def _goal_slice_facts(plan: _BackgroundSlicePlan) -> dict[str, object] | None:
    if str(plan.request.reason or "").strip().lower() != "thread_goal_continue":
        return None
    from ..turn_end import normalize_turn_end_reason

    tool_calls, tool_successes, material_progress = plan.counters
    return {
        "tool_call_count": tool_calls, "tool_success_count": tool_successes,
        "material_progress_count": material_progress,
        "goal_tool_progress": plan.goal_tool_progress,
        "runtime_status": str(plan.runtime_status or ""), "runtime_reason": str(plan.runtime_reason or ""),
        "turn_end_reason": normalize_turn_end_reason((plan.display_snapshot or {}).get("turn_end_reason")),
    }


# LLM: 冻结载荷里的 Goal 片事实按字段还原；旧载荷缺字段或计数不可读时标为未知，由续跑判定跳过本片计数（不按 0 次成功计）。
# 函数用途: 把冻结的 Goal 片事实转成重投报告的字段。
def _frozen_goal_slice_report_fields(facts: dict[str, object] | None) -> dict[str, object]:
    try:
        counts = {name: int(facts[name]) for name in ("tool_call_count", "tool_success_count", "material_progress_count")}
    except (KeyError, TypeError, ValueError):
        return {"goal_slice_facts_known": False}
    reasons = {name: str(facts.get(name) or "") for name in ("runtime_status", "runtime_reason", "turn_end_reason")}
    from .goal_progress_fuse import goal_read_observations

    progress = facts.get("goal_tool_progress")
    tool_progress = {
        "read_observations": goal_read_observations(progress.get("read_observations")),
        "executed_mutation": progress.get("executed_mutation") is True,
        "unclassified_success": progress.get("unclassified_success") is True,
    } if isinstance(progress, dict) else None
    return {**counts, **reasons, "goal_tool_progress": tool_progress}


# LLM: 空转片的交付改写只发生在“外部投递义务 + 无进展”同时成立时：正文仍落权威会话转录
#   （TUI/历史可见），但不主动推给外部通道；纯本地/TUI 线程本来只进转录，保持原行为。
#   返回值 (deliver, delivery_reason, local_transcript_only) 与 run_once 原内联判定完全一致。
# 函数用途: 计算一片 thread_goal_continue 的最终交付参数，让 run_once 只做一行委托。
def _background_goal_delivery_mode(
    goal: object,
    request: BackgroundRunRequest,
    execution_result: object,
    *,
    agent: object,
    store: ConversationStore,
    deliver: bool,
    delivery_reason: str,
    route_ownership: str,
    user_reply_required: bool = False,
) -> tuple[bool, str, bool]:
    if user_reply_required or getattr(execution_result, "user_reply_accepted", False):
        return deliver, delivery_reason, False
    idle_slice = _background_goal_idle_slice(
        goal, request, execution_result, agent=agent, store=store
    )
    local_transcript_only = bool(idle_slice and route_ownership == ROUTE_EXTERNAL)
    if local_transcript_only and deliver:
        return False, "thread_goal_idle", True
    return deliver, delivery_reason, local_transcript_only


# LLM: 交付收口只有一条路径：能自己外发的走 message-tool 直投镜像，其余交给独立交付入口完成
# canonical 落账与冻结重投；唤醒确认只读结构化提交事实。禁止在这里新增按渠道名的分支。
# 函数用途: 普通片共核原工作attempt/目标后沿冻结出口镜像真实工具回复；委派只留执行线程内部记录并确认已完成原sender结果交接，不把后台模型冒充主sender。
def _complete_background_slice(
    runtime: BackgroundMainAgentRuntime,
    plan: _BackgroundSlicePlan,
) -> BackgroundMainAgentReport:
    return commit_background_slice(
        partial(_commit_background_response, runtime, plan),
        owner=plan.request.thread_id,
        watermark=plan.request.task_id,
    )


def _commit_background_response(runtime: BackgroundMainAgentRuntime, plan: _BackgroundSlicePlan) -> BackgroundMainAgentReport:
    from ..scheduler.notice_reach import result_run

    request = plan.request
    verified = tuple(item for item in committed_source_replies(
        runtime.agent, request, plan.delivery_context, plan.message_tool_deliveries, execution_identity=plan.execution_identity)
        if _delivery_satisfies_request(item))
    dependencies = BackgroundDeliveryDependencies(
        agent=runtime.agent, store=runtime.store, channels=runtime.channels,
        task_status=partial(_background_task_link_status, runtime.agent, store=runtime.store),
    )
    # 工具自己发出的消息没有按监控设置加急和转告；监控要求了这些时，最终回复仍由系统发出，不当作已经通知。
    if verified and not (plan.deliver and project_user_reply(plan.response, finalized=True).content.strip()
                         and result_run(dependencies, request, {}) is not None):
        delivery_reason = message_tool_delivery_reason(request)
        commit = mirror_message_tool_deliveries(
            dependencies, request, plan.delivery_context, verified, delivery_reason=delivery_reason)
        reported_content, delivery_status = commit.content, commit.delivery_status
    else:
        commit = record_background_response(
            dependencies,
            request,
            plan.delivery_context,
            plan.response,
            public_receipt=plan.public_receipt,
            delivery_artifacts=plan.delivery_artifacts,
            operation_verification=plan.operation_verification,
            assistant_commentaries=plan.assistant_commentaries,
            display_snapshot=plan.display_snapshot,
            deliver=plan.deliver,
            delivery_reason=plan.delivery_reason,
            route_supports_transcript=plan.route_supports_transcript,
            local_transcript_only=plan.local_transcript_only,
            tool_call_count=plan.archived_tool_call_count,
            goal_slice_facts=_goal_slice_facts(plan),
        )
        reported_content = commit.content
        delivery_status = commit.delivery_status
        delivery_reason = plan.delivery_reason
    # 唤醒只有在答复真的落到某个权威位置（外发成功或 canonical 记录）时才确认；
    # 有外发义务却未送达的路线留给冻结重投，绝不重跑业务。
    wake_handled = background_owner_delivery_committed(
        request,
        target=plan.target,
        ownership=plan.route_ownership,
        canonical_record=bool(plan.route_supports_transcript or plan.route_ownership != ROUTE_EXTERNAL),
        commit=commit,
    )
    from .im_delegation_delivery import delegated_delivery_task

    delegated = delegated_delivery_task(runtime.agent, request.thread_id, task_id=request.task_id)
    if delegated is not None:
        from .session_task_report import delegated_result_report_pending

        wake_handled = (not delegated_result_report_pending(runtime.agent, request.thread_id, task_id=request.task_id)
                        if delegated.status in {"done", "failed"} else commit.persisted)
    tool_call_count, tool_success_count, material_progress_count = plan.counters
    # 续跑回合交付 final 后，把「最终回复在哪个消息」的结构化指向写回原请求；写失败不影响交付主链路。
    from .continuation_refs import ContinuationDelivery, record_continuation_ref

    record_continuation_ref(runtime, ContinuationDelivery.from_turn(request, plan, commit))
    if (
        getattr(commit, "message_id", "")
        and runtime.store is not None
        and hasattr(runtime.store, "session_tasks")
        and hasattr(runtime.store.session_tasks, "record_turn_reply_linkage")
    ):
        try:
            task = None
            if getattr(request, "task_id", ""):
                task = runtime.store.session_tasks.load(request.task_id)
            if task is None:
                from .session_task_report import task_for_turn

                candidate_turns = (
                    _session_task_run_id(request),
                    _scheduler_run_id(request),
                    _session_message_run_id(request),
                    getattr(request, "conversation_turn_id", ""),
                )
                for candidate_turn in candidate_turns:
                    if candidate_turn:
                        task = task_for_turn(runtime.agent, candidate_turn, include_terminal=True)
                        if task is not None:
                            break
            if task is not None and (
                getattr(task, "target_thread_id", "") == request.thread_id
                or getattr(task, "sender_thread_id", "") == request.thread_id
            ):
                runtime.store.session_tasks.record_turn_reply_linkage(
                    task.task_id, reply_message_id=commit.message_id
                )
        except Exception:  # best-effort: turn reply linkage is non-fatal metadata indexing
            pass
    return BackgroundMainAgentReport(
        thread_id=request.thread_id,
        task_id=request.task_id,
        reason=request.reason,
        response=reported_content,
        route_channel=plan.channel,
        route_target=plan.target,
        created_at=request.now,
        tool_call_count=tool_call_count,
        tool_success_count=tool_success_count,
        goal_continuation_allowed=(plan.display_snapshot or {}).get("goal_continuation_allowed") is True,
        material_progress_count=material_progress_count,
        goal_tool_progress=plan.goal_tool_progress,
        delivery_status=delivery_status,
        delivery_reason=delivery_reason,
        wake_handled=wake_handled,
        task_status=_background_task_link_status(runtime.agent, request, store=runtime.store),
        runtime_status=plan.runtime_status,
        runtime_reason=plan.runtime_reason,
        commit_kind=commit.commit_kind,
        message_id=commit.message_id,
        route_ownership=plan.route_ownership,
        turn_end_reason=str((plan.display_snapshot or {}).get("turn_end_reason") or ""),
    )


# LLM: 只提供结构化的本片准入失败；wake_handled仅取耐久收口/原结果事实，不把旧执行说成not_started。
# 函数用途: 为插件旧工作返回零模型、零工具的后台报告，失败时由原wake重试补账。
def _plugin_unavailable_report(request, *, handled=False, task_status='', detail=''):
    return BackgroundMainAgentReport(thread_id=request.thread_id, task_id=request.task_id, reason=request.reason,
        response='', route_channel='internal', route_target='', created_at=request.now,
        delivery_status='suppressed', delivery_reason=detail or 'plugin_async_adapter_unavailable',
        wake_handled=handled, task_status=task_status, runtime_status='failed', runtime_reason='HOST_NOT_READY')


# LLM: 当前claim须来自词法宿主绑定且匹配可信request的root和原claim scope；runtime_authority/原execution ref存在时不在此结案，过期不等于死亡。
# 函数用途: 判断本片是否独占未启动工作的收口；预留恢复还须匹配原任务回合的结束claim。
def _plugin_closeout_owns_claim(store, thread_id, task, *, request, reserved=False):
    from .claim_execution_binding import current_claim_execution

    binding = current_claim_execution()
    if binding is None:
        claim, error = store.claims.load_report(thread_id)
        return not reserved and not error and (not claim or claim.get('status') != 'running')
    if binding.claims is not store.claims or binding.thread_id != thread_id:
        return False
    expected_scope = _background_claim_scope_id(store, thread_id, request.task_id) or thread_id
    if (binding.claim_scope_id or thread_id) != expected_scope:
        return False
    claim, error = store.claims.load_report(thread_id, claim_scope_id=binding.claim_scope_id)
    if (error or claim.get('claim_id') != binding.claim_id or claim.get('thread_id') != thread_id
            or str(claim.get('task_id') or '') != request.task_id
            or claim.get('status') != 'running' or claim.get('cancel_requested') is True
            or float(claim.get('expires_at') or 0) <= time.time() or claim.get('runtime_authority')):
        return False
    if not reserved:
        return True
    previous = claim.get('previous_claim') or {}
    turn_id = task.conversation_request_id
    return bool(turn_id and previous.get('task_id') == turn_id
        and previous.get('claim_id') and previous.get('status') in {'finished', 'failed', 'cancelled', 'yielded'})


# LLM: task/body两份canonical身份必须吻合；pending只动准确body回执。reserved仅在原claim恢复归属和排他收口范围证明后走原reject_pending，不释放正文或碰submitted。
# 函数用途: 关闭旧插件任务尚未提交的原正文，保留不确定投递。
def _reject_plugin_task_body(store, task, *, request):
    receipt = store.guidance.receipt(task.body_dedupe_key) if task.body_dedupe_key else None
    if receipt is None:
        if task.body_guidance_id:
            raise DataCorruptionError('plugin task body receipt missing')
        return True
    entry, metadata = receipt.entry, receipt.entry.metadata
    if (entry.guidance_id != task.body_guidance_id or entry.target_type != 'thread'
            or entry.target_id != task.target_thread_id or entry.sender != task.sender_thread_id
            or metadata.get('origin_thread_id') != task.sender_thread_id
            or metadata.get('session_task_id') != task.task_id or metadata.get('origin_kind') != 'session_task'):
        raise DataCorruptionError('plugin task body scope mismatch')
    if receipt.status == 'pending':
        return store.guidance.mark_status(task.body_dedupe_key, 'rejected').status == 'rejected'
    if receipt.status == 'reserved':
        turn_id = task.conversation_request_id
        if (metadata.get('expected_turn_id') != turn_id
                or not _plugin_closeout_owns_claim(store, task.target_thread_id, task, request=request, reserved=True)
                or not _plugin_body_is_only_turn_input(store, task, turn_id)):
            return False
        result = store.guidance.recovery.reject_pending(turn_id, reject_reserved=True,
            release_task_body=False, target=('thread', task.target_thread_id))
        if result['errors']:
            raise DataCorruptionError('plugin task reserved closeout incomplete')
        return store.guidance.receipt(task.body_dedupe_key).status == 'rejected'
    return receipt.status == 'rejected'


# LLM: 原批量恢复API会结算同turn/target所有输入；历史claim已结束且本片独占车道时，仍须读取原队列/回执证明没有其它可变输入，否则仅阻断模型并保留账本。
# 函数用途: 禁止插件正文收口连带拒绝或释放同回合的其它消息。
def _plugin_body_is_only_turn_input(store, task, turn_id):
    entries, errors = store.guidance.recent_report('thread', task.target_thread_id, limit=0)
    if errors:
        return False
    for candidate in entries:
        if candidate.guidance_id == task.body_guidance_id:
            continue
        key = str((candidate.metadata or {}).get('dedupe_key') or '')
        other = store.guidance.receipt(key) if key else None
        canonical = other.entry if other is not None else candidate
        if (canonical.metadata.get('expected_turn_id') == turn_id
                and (other is None or other.status in {'pending', 'reserved'})):
            return False
    return True


# LLM: 原任务、原sender插件绑定、目标和owner是唯一出处；不读前缀/正文/模型metadata。关闭/报告中断返回wake未处理，重入只补账，不经普通异常释放正文重跑模型。
# 函数用途: 在任何Goal或模型准备前拦截已排队的旧插件业务SessionTask。
def _retire_business_wake(runtime, thread, request):
    from ..user_space.owner_maintenance import archive_retired_wake
    from .retired_business import legacy_business_assignment, legacy_business_thread
    from .session_task_report import report_task_result

    task_id = _session_task_run_id(request)
    task = runtime.store.session_tasks.load(task_id) if task_id else None
    if not (legacy_business_thread(thread) or (task is not None and legacy_business_assignment(task))):
        return None
    home = runtime.agent.home_paths
    # 早期线程记录没有 owner_id（读出为空串），与维护归档一样按本 owner 旧记录处理。
    if (thread.owner_id not in ("", str(home.owner_id))
            or (task is not None and task.target_thread_id != thread.thread_id)):
        raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
    task = archive_retired_wake(home, runtime.store, thread, task)
    terminal = task is not None and task.status in SESSION_TASK_TERMINAL_STATUSES
    reason = "legacy_business_result_preserved" if terminal else "legacy_business_effect_unknown"
    handled = report_task_result(runtime.agent, task) if terminal else True
    return BackgroundMainAgentReport(
        thread_id=thread.thread_id, task_id=request.task_id, reason=request.reason,
        response="", route_channel="internal", route_target="", created_at=time.time(),
        delivery_status="suppressed", delivery_reason=reason, wake_handled=handled,
        task_status=task.status if task is not None else "",
    )


def _refuse_plugin_session_task(runtime, thread, request):
    from .business_contracts import BusinessExecutionContext
    from .host_actor import is_plugin_business_source_thread
    from .session_task_report import report_task_result
    from .session_tasks import (
        SESSION_TASK_FAILED,
        SESSION_TASK_TERMINAL_STATUSES,
        SessionTaskUpdate,
    )

    identifier = _session_task_run_id(request)
    if not identifier:
        return None
    store, owner = runtime.store, str(runtime.agent.home_paths.owner_id)
    task = store.session_tasks.require(identifier)
    source = store.threads.require(task.sender_thread_id)
    if (task.task_id != identifier or task.target_thread_id != thread.thread_id
            or thread.owner_id != owner or source.owner_id != owner):
        raise PermissionError('PLUGIN_TASK_SCOPE_MISMATCH')
    if not is_plugin_business_source_thread(store, source.thread_id, owner_id=owner):
        return None
    context = task.metadata.get('business_context')
    if context is not None:
        context = BusinessExecutionContext.from_dict(context)
        if context.task_id != task.task_id or context.owner_id != owner:
            raise PermissionError('PLUGIN_TASK_SCOPE_MISMATCH')
    try:
        if task.status in SESSION_TASK_TERMINAL_STATUSES:
            # 原有历史结果绝不重写；本补丁失败且缺正文拒绝时只补原回执。
            if task.status == SESSION_TASK_FAILED and task.failure_code == 'HOST_NOT_READY':
                if not _reject_plugin_task_body(store, task, request=request):
                    return _plugin_unavailable_report(request, task_status=task.status)
            handled = report_task_result(runtime.agent, task)
            return _plugin_unavailable_report(request, handled=handled, task_status=task.status,
                detail='plugin_original_result_preserved')
        if task.task_run_id or not _plugin_closeout_owns_claim(store, thread.thread_id, task, request=request):
            return _plugin_unavailable_report(request, task_status=task.status, detail='plugin_prior_effects_preserved')
        if task.status == 'accepted' and (not task.conversation_request_id
                or context is None
                or not _plugin_closeout_owns_claim(store, thread.thread_id, task, request=request, reserved=True)):
            return _plugin_unavailable_report(request, task_status=task.status, detail='plugin_prior_effects_preserved')
        if task.conversation_request_id and task.status != 'accepted':
            return _plugin_unavailable_report(request, task_status=task.status, detail='plugin_prior_effects_preserved')
        if not _reject_plugin_task_body(store, task, request=request):
            return _plugin_unavailable_report(request, task_status=task.status, detail='plugin_prior_effects_preserved')
        closed = store.session_tasks.advance(task.task_id,
            SessionTaskUpdate(status=SESSION_TASK_FAILED, failure_code='HOST_NOT_READY'))
        handled = report_task_result(runtime.agent, closed)
        return _plugin_unavailable_report(request, handled=handled, task_status=closed.status)
    except Exception:  # noqa: BLE001 - 原wake只重试耐久收口，禁止落进释放正文的模型失败路径。
        return _plugin_unavailable_report(request, task_status=task.status, detail='plugin_closeout_pending')


# LLM: 只通过原wake的准确guidance回执取源/目标，复用task/guidance来源分类；仅pending可拒，已提交/预留不明保留，宿主终态报告正常处理。
# 函数用途: 阻止旧插件session_message在任何提示或模型准备前进入owner运行。
def _refuse_plugin_session_message(runtime, thread, request):
    from .host_actor import HostActorError, is_plugin_business_instruction
    from .session_messaging import SESSION_MESSAGE_KEY_FIELD

    if request.reason != SESSION_MESSAGE_WAKE_REASON:
        return None
    metadata = (request.wake_signal or {}).get('metadata') or {}
    key = str(metadata.get(SESSION_MESSAGE_KEY_FIELD) or '')
    if not key:
        return None
    receipt = runtime.store.guidance.receipt(key)
    if receipt is None:
        raise DataCorruptionError('session message receipt missing')
    entry = receipt.entry
    owner = str(runtime.agent.home_paths.owner_id)
    if (thread.owner_id != owner or entry.target_type != 'thread' or entry.target_id != thread.thread_id
            or metadata.get('origin_thread_id') != entry.metadata.get('origin_thread_id')):
        raise PermissionError('PLUGIN_MESSAGE_SCOPE_MISMATCH')
    try:
        blocked = is_plugin_business_instruction(runtime.store, entry, owner_id=owner)
    except HostActorError:
        blocked = True
    if not blocked:
        return None
    try:
        if receipt.status == 'pending':
            receipt = runtime.store.guidance.mark_status(key, 'rejected')
        return _plugin_unavailable_report(request, handled=receipt.status in {'rejected', 'consumed'},
            detail='plugin_message_admission_unavailable')
    except Exception:  # noqa: BLE001 - 失败只补原回执，不启动模型或释放输入。
        return _plugin_unavailable_report(request, detail='plugin_closeout_pending')


# LLM: 唤醒准备与投递共用唯一 store；执行委托独立工作片模块，修改时核对历史和外发事务回归。
# 类用途: 连接原后台请求、执行与收口投递；不拥有调度租约，actual未结不改作普通失败。
class BackgroundMainAgentRuntime:
    # LLM: 绑定唯一会话存储，可能更新 Agent 的 store 引用；不能在执行/投递时另建状态源。
    # 函数用途: 装配后台编排所需的 Agent、会话账和渠道投递能力。
    def __init__(
        self,
        *,
        agent: object,
        store: ConversationStore,
        channels: DeliveryServiceProtocol | None = None,
    ):
        self.agent = agent
        self.store = store
        # 收口、Goal 工具、原生历史与调度对账必须使用这一个会话存储。
        if getattr(agent, "conversation_store", None) is not store:
            agent.conversation_store = store
        if channels is None:
            default_channels = FakeDeliveryService()
            self._default_channels: DeliveryServiceProtocol | None = default_channels
            self.channels = default_channels
        else:
            self._default_channels = None
            self.channels = channels

    # LLM: 原wake需处理义务先只通知、不重业务；加载canonical目标后先拒旧插件task/message，trusted学习wake保持原路；普通工作仍沿原身份与结果链。
    # 函数用途: 执行后台工作或恢复原必要通知，沿同一冻结投递结束原失败片，不能将静默当已通知。
    def run_once(self, params: dict) -> BackgroundMainAgentReport:
        request = _run_request(params)
        from .required_user_action import deliver_required_notice, required_notice
        if required_notice(self.agent, request) is not None:
            signal = self.store.wakes.pending_one(request.wake_signal["wake_signal_id"])
            if signal is not None and cached_owner_delivery(signal) is not None:
                return self.redeliver_cached_wake(signal, channel=request.route_channel, target=request.route_target, now=request.now)
            return commit_background_slice(
                partial(deliver_required_notice, self, request), owner=request.thread_id, watermark=request.task_id,
            )
        if callable(getattr(getattr(self.store, 'threads', None), 'load_report', None)):
            thread, load_error = self.store.threads.load_report(request.thread_id)
            if load_error is not None:
                raise DataCorruptionError(str(load_error))
        else:
            thread = self.store.threads.load(request.thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation thread: {request.thread_id}")
        if request.reason == "task_learning_completion":
            from .session_tasks import retry_completed_task_learning

            metadata = (request.wake_signal or {}).get("metadata") or {}
            task = self.store.session_tasks.require(str(metadata.get("session_task_id") or ""))
            proof = task.metadata.get("trusted_task_completion") or {}
            if (thread.owner_id != str(self.agent.home_paths.owner_id) or task.target_thread_id != thread.thread_id
                    or proof.get("completion_ref") != metadata.get("completion_ref")):
                raise PermissionError("COMPLETION_WAKE_SCOPE_MISMATCH")
            result = retry_completed_task_learning(self.agent, task.task_id)
            if result["status"] == "pending":
                raise BackgroundCapacityDeferred(result["reason"])
            return BackgroundMainAgentReport(thread_id=thread.thread_id, task_id=request.task_id, reason=request.reason,
                response="", route_channel="internal", route_target="", created_at=time.time(),
                delivery_status="suppressed", delivery_reason="task_learning_queue_only", wake_handled=True)
        retired = _retire_business_wake(self, thread, request)
        if retired is not None:
            return retired
        refused = _refuse_plugin_session_task(self, thread, request) or _refuse_plugin_session_message(self, thread, request)
        if refused is not None:
            return refused
        channel, target = _resolve_delivery_route(
            thread,
            request,
            supports_proactive=getattr(self.channels, "supports_proactive", None),
        )
        from ..scheduler.execution import resolve_delivery

        owner_thread, channel, target = resolve_delivery(self.agent, thread, request, channel, target)
        route_supports_proactive = bool(target and self.channels.supports_proactive(channel))
        route_supports_transcript = channel_supports_transcript(self.channels, channel)
        # 归属只读声明级事实：外发能力此刻是否可用不改变这条路线欠不欠一次真实外送。
        route_ownership = background_route_ownership(self.channels, channel)
        goal_context = _goal_runtime_context(self.agent, self.store, request)
        from .background_im_progress import background_delivery_context

        delivery_context = background_delivery_context(self.agent, thread, channel=channel, target=target,
            owner_thread_id=owner_thread.thread_id, task_id=request.task_id, request=request,
            idempotency_key=background_delivery_idempotency_key(request))
        execution_result = self._run_agent(
            thread,
            request,
            goal_context=goal_context,
            proactive_delivery_available=route_supports_proactive,
            transcript_delivery_available=route_supports_transcript,
        )
        if required_notice(self.agent, request) is not None:
            return commit_background_slice(
                partial(deliver_required_notice, self, request, execution_result),
                owner=request.thread_id, watermark=request.task_id,
            )
        from .guidance_reply_obligations import pending

        reply_input_ids = pending(self.store.storage, request.thread_id, request.task_id)
        deliver, delivery_reason = _background_delivery_decision(
            self.agent,
            request,
            store=self.store,
            user_reply_accepted=bool(reply_input_ids) or execution_result.user_reply_accepted,
        )
        from .technical_continuation import suppress_intermediate

        identity = getattr(execution_result, "execution_identity", None) or {}
        if suppress_intermediate(self.store, task_id=request.task_id,
                                 run_id=identity.get("run_id", ""),
                                 attempt_id=identity.get("attempt_id", "")):
            deliver, delivery_reason = False, "technical_cutoff_pending"
        deliver, delivery_reason, local_transcript_only = _background_goal_delivery_mode(
            goal_context.goal, request, execution_result, agent=self.agent,
            store=self.store, deliver=deliver, delivery_reason=delivery_reason,
            route_ownership=route_ownership,
            user_reply_required=bool(reply_input_ids),
        )
        return _complete_background_slice(
            self,
            _BackgroundSlicePlan(
                request=request,
                delivery_context=delivery_context,
                channel=channel,
                target=target,
                response=execution_result.response,
                public_receipt=execution_result.public_receipt,
                delivery_artifacts=execution_result.delivery_artifacts,
                message_tool_deliveries=execution_result.message_tool_deliveries,
                execution_identity=getattr(execution_result, "execution_identity", None),
                operation_verification=execution_result.operation_verification,
                assistant_commentaries=execution_result.assistant_commentaries,
                display_snapshot=execution_result.display_snapshot,
                deliver=deliver,
                delivery_reason=delivery_reason,
                route_supports_transcript=route_supports_transcript,
                route_ownership=route_ownership,
                counters=(
                    execution_result.tool_call_count,
                    execution_result.tool_success_count,
                    execution_result.material_progress_count,
                ),
                runtime_status=execution_result.runtime_status,
                runtime_reason=execution_result.runtime_reason,
                local_transcript_only=local_transcript_only,
                archived_tool_call_count=getattr(execution_result, "archived_tool_call_count", None),
                goal_tool_progress=getattr(execution_result, "goal_tool_progress", None),
            ),
        )

    # LLM: 未sent必要通知沿同claim新热轮核freshness/末门；已sent只补canonical零新core，普通缓存/模型/业务不变。
    # 函数用途: 为原唤醒补投或落账，必要通知交付后结束defer的失败工作片。
    def redeliver_cached_wake(
        self,
        signal: WakeSignal,
        *,
        channel: str,
        target: str,
        now: float,
    ) -> BackgroundMainAgentReport | None:
        return commit_background_slice(
            partial(self._redeliver_cached_wake, signal, channel=channel, target=target, now=now),
            owner=signal.thread_id, watermark=signal.wake_signal_id,
        )

    def _redeliver_cached_wake(self, signal: WakeSignal, *, channel: str, target: str,
                              now: float) -> BackgroundMainAgentReport | None:
        prepared = cached_owner_delivery(signal)
        if prepared is None:
            return None
        request = BackgroundRunRequest(
            thread_id=signal.thread_id,
            task_id=signal.root_task_id,
            reason=signal.reason,
            route_channel=channel,
            route_target=target,
            now=now,
            wake_signal=signal.to_dict(),
        )
        from ..scheduler.execution import resolve_delivery

        thread = self.store.threads.require(signal.thread_id)
        owner_thread, channel, target = resolve_delivery(self.agent, thread, request, channel, target)
        from .background_im_progress import background_delivery_context

        delivery_context = background_delivery_context(self.agent, thread, channel=channel, target=target,
            owner_thread_id=owner_thread.thread_id, task_id=signal.root_task_id, request=request,
            idempotency_key=background_delivery_idempotency_key(request))
        route_supports_transcript = channel_supports_transcript(self.channels, channel)
        ownership = background_route_ownership(self.channels, channel)
        frozen = frozen_owner_delivery(prepared)
        from .required_user_action import (
            _undelivered_report,
            notice_is_current,
            required_notice,
            settle_notice_task,
        )
        notice = required_notice(self.agent, request)
        from contextlib import nullcontext

        from .host_notification_scope import notification_scope
        scope = notification_scope(self.agent, request) if notice is not None and not frozen.external_sent else nullcontext()
        with scope:
            if notice is not None and not frozen.external_sent and not notice_is_current(self.agent, request):
                return _undelivered_report(self.agent, request, 'required_action_superseded')
            commit = record_background_response(
                BackgroundDeliveryDependencies(
                    agent=self.agent, store=self.store, channels=self.channels,
                    task_status=partial(_background_task_link_status, self.agent, store=self.store),
                ),
                request,
                delivery_context,
                frozen.content,
                delivery_artifacts=frozen.delivery_artifacts,
                assistant_commentaries=frozen.assistant_commentaries,
                deliver=True,
                delivery_reason="cached_owner_delivery_retry",
                route_supports_transcript=route_supports_transcript,
                frozen_retry=frozen,
            )
            wake_handled = background_owner_delivery_committed(
                request,
                target=target,
                ownership=ownership,
                canonical_record=bool(route_supports_transcript or ownership != ROUTE_EXTERNAL),
                commit=commit,
            )
            if notice is not None and wake_handled:
                settle_notice_task(self.agent, request)
            return BackgroundMainAgentReport(
                thread_id=signal.thread_id,
                task_id=signal.root_task_id,
                reason=signal.reason,
                response=commit.content,
                route_channel=channel,
                route_target=target,
                created_at=now,
                delivery_status=commit.delivery_status,
                delivery_reason="cached_owner_delivery_retry",
                wake_handled=wake_handled,
                goal_continuation_allowed=frozen.message_metadata.get("goal_continuation_allowed") is True,
                task_status=_background_task_link_status(self.agent, request, store=self.store),
                commit_kind=commit.commit_kind,
                message_id=commit.message_id,
                route_ownership=ownership,
                **_frozen_goal_slice_report_fields(frozen.goal_slice_facts),
            )

    # LLM: GoalRuntimeContext 是唯一采样；返回的显示快照只供 final 持久化，不能注入模型或改变 child phase。
    # 函数用途: 准备冻结上下文并执行；actual未结原样退出不收输入，其它工具/历史/显示沿原结果。
    # LLM: 原claim活范围内先补canonical委派终态交接，补账绝不重新调用模型/业务；正常执行、typed及取消路径保持。
    # 函数用途: 执行后台主模型并局部捕获末次工作身份；同源重入只修原sender回报，不从结果字典授权。
    def _run_agent(
        self,
        thread,
        request: BackgroundRunRequest,
        *,
        goal_context: GoalRuntimeContext | None = None,
        proactive_delivery_available: bool | None = None,
        transcript_delivery_available: bool | None = None,
    ) -> BackgroundExecutionResult:
        from .session_task_report import recover_delegated_result

        recovered = recover_delegated_result(self.agent, thread.thread_id, task_id=request.task_id)
        if recovered is not None:
            return recovered
        from .background_failed_task import recover_failed_task_result

        recovered = recover_failed_task_result(self.agent, thread.thread_id, _session_task_run_id(request) or request.task_id)
        if recovered is not None:
            return recovered
        resolved_goal_context = goal_context or _goal_runtime_context(
            self.agent,
            self.store,
            request,
        )
        execution_identity: dict[str, str] = {}

        # LLM: 只捕获本次执行器交回的正式身份副本；不读业务结果、显示快照或任务latest投影。
        # 函数用途: 在原工作范围保存最终尝试身份，通知新轮不能覆盖它。
        def retain_completed_run(params: RunParams) -> None:
            execution_identity.update({key: getattr(params, key) for key in (
                "request_id", "run_id", "task_id", "attempt_id")})

        # 宿主自起的回合不经 /ask：按它所接续工作的宿主事实绑定接入面（见 _host_turn_tool_surface），
        #   工具表、tool_search、直呼与本回合派出的子代理都按同一绑定冻结；收尾统计也在同一绑定内读快照。
        with bound_run_tool_surface(_host_turn_tool_surface(self.agent, request, resolved_goal_context)):
            try:
                result, display_snapshot = _invoke_background_main_agent(
                    self,
                    thread,
                    request,
                    resolved_goal_context,
                    (proactive_delivery_available, transcript_delivery_available),
                    completed_run_callback=retain_completed_run,
                )
            except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
                raise
            except (BackgroundCompactSliceYield, BackgroundCapacityDeferred, BackgroundCompactPreflightDeferred):
                raise
            except Exception as exc:
                commit_background_slice(partial(_settle_unconsumed_background_turn_input, self.agent, request, exc),
                                        owner=request.thread_id, watermark=request.task_id)
                raise
            # 回报会话任务和后续外发保持同一次提交准入。
            return commit_background_slice(
                partial(_finalize_background_execution, self.agent, request, result, display_snapshot,
                        execution_identity=execution_identity), owner=request.thread_id, watermark=request.task_id,
            )


# LLM: 宿主自起回合的接入面只取它所接续工作记录上的宿主事实，不读正文、摘要、模型参数或请求体：
#   - 持续目标续跑（thread_goal_continue）读本回合已按线程、任务编号核实的活跃目标记录（goal_context.goal），取创建回合
#     冻结快照写进 metadata 的接入面；旧目标没有该键即通用接入面。
#   - 子代理生命周期唤醒（完成、能力申请/授予、活动通知）按唤醒信封里宿主写入的子代理编号（主信号、同因批次 events、观察
#     回退 source_agent_ids）读 canonical 任务记录的 tool_surface；全部记录可读且一致才采用。
#   其余原因、任一读不出或彼此不一致都按通用接入面，只会更窄。
# 函数用途: 计算宿主自起后台回合应绑定的工具接入面。
def _host_turn_tool_surface(agent: object, request: BackgroundRunRequest, goal_context: GoalRuntimeContext) -> str:
    reason = str(request.reason or "").strip().lower()
    if reason == "thread_goal_continue":
        metadata = getattr(getattr(goal_context, "goal", None), "metadata", None)
        return recorded_surface(metadata.get(HOST_TOOL_SURFACE_KEY) if isinstance(metadata, dict) else "")
    if reason not in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return ""
    run_ids = _wake_child_run_ids(request.wake_signal)
    manager = getattr(agent, "subagents", None)
    if not run_ids or manager is None:
        return ""
    surfaces = set()
    for run_id in run_ids:
        try:
            task = manager.load(run_id)
        except Exception:  # 读不出的记录不能证明接入面：整轮按通用接入面（更窄），不打断唤醒。
            return ""
        surfaces.add(recorded_surface(getattr(task, "tool_surface", "")))
    return surfaces.pop() if len(surfaces) == 1 else ""


# LLM: 只收集宿主写入的子代理编号字段，保持出现顺序去重；不认识的形状返回空元组（按通用接入面）。
# 函数用途: 从子代理生命周期唤醒信封里取出触发本回合的全部子代理编号。
def _wake_child_run_ids(wake: object) -> tuple[str, ...]:
    if not isinstance(wake, dict):
        return ()
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    events = metadata.get("events") if isinstance(metadata.get("events"), list) else []
    fallback = wake.get("source_agent_ids") if isinstance(wake.get("source_agent_ids"), list) else []
    values = [wake.get("source_agent_id"), *fallback,
              *(event.get("source_agent_id") for event in events if isinstance(event, dict))]
    return tuple(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


# LLM: 后台片正常返回模型调用结果后，取消可能在本片进入模型调用之后才到；调用返回时这一片的答复
#   不得交付，任务也不许按“正常完成”收口。这里是纵深防线，不是常规停法：常规停法有两道，都在它之前——
#   ①停止控制把旗立到本线程后，在途模型调用在等待关卡里看到旗就丢掉结果并抛中断
#     （tool_model_generation._wait_for_generation_result）；②调用返回后 run_with_heartbeat 的二次检查
#   会把认领结算成 cancelled。判据不能用本线程的 is_interrupted()（per-thread，停止旗不在本线程时读不到），
#   只能读持久的结构化事实：这条会话任务是否已被取消（cancelled 是终态，跨线程可见、不会被撤销）。
#   判据按任务号读（不按绑定反查），所以开跑后、第一次认领正文之前到的取消（任务还没绑定回合）也在这里兜住：
#   那一次没有正文的模型调用已经发生（已知代价），答复在这里丢弃，随后按同一判据结案唤醒。
# 函数用途: 收尾正常后台执行，结合宿主显式身份收集结果；保取消兜底和会话任务回报副作用。
def _finalize_background_execution(
    agent: object,
    run_request: BackgroundRunRequest,
    result: object,
    display_snapshot: object,
    *, execution_identity: dict[str, str] | None = None,
) -> BackgroundExecutionResult:
    if _session_task_turn_was_cancelled(agent, run_request):
        raise InterruptedError("后台回合在交付前发现任务已取消")
    execution = collect_background_execution_result(
        agent, result, display_snapshot, execution_identity=execution_identity,
        observe_goal_tools=run_request.reason == "thread_goal_continue")
    # LLM: 会话间派活：本次回合若属于某条会话任务，就在这里推进到终态并把结构化结果回报给发送方。
    #   只读结构化字段（唤醒信封的回合号 + 任务记录里的绑定），不解析正文；回报失败不影响本回合交付。
    #   回合号必须与注入正文时用的同一个，所以按与 _run_params 相同的来源算，而不是另取一路。
    _close_out_session_task_turn(
        agent,
        run_request,
        execution,
        turn_id=_scheduler_run_id(run_request) or _session_task_run_id(run_request) or _session_message_run_id(run_request),
    )
    return execution


# LLM: 后台片没有正常结束（模型调用失败、被取消或中断）时，对这一片的精确回合号走与前台终态（request_execution.
#   _settle_pending_gateway_guidance）同一条收尾 reject_pending(turn_id, reject_reserved=True)：会话消息释放回 pending
#   （方案 A，按次计数，满上限转 rejected），插话 rejected，已提交/已消费不动。派活正文看结构化任务状态：任务已取消
#   （_session_task_turn_was_cancelled，与交付前取消判定同源）照旧 rejected；否则退回 pending，只让同一任务号的重跑认领
#   （release_task_body）。否则唤醒回合认领的消息永远卡在
#   reserved：重跑回合看不到它，前台回合也认领不了。Compact 公平让出不走这里（调用方先放行）：那是同一回合换片续跑，
#   预留已由 compact 续跑退回 pending 等续跑认领。只收自带精确回合号的片（定时 run、派活、会话消息唤醒），与 _run_params
#   注入时用的回合号同源；task_id 兜底的回合号不收。此时本片已结束、仍持有执行租约，同一回合不会有并发尝试。
#   只在 _invoke_background_main_agent 抛异常时收尾，前提是认领只发生在紧接着那次模型调用的请求组装里
#   （inject_pending_turn_input）：认领和调用之间的退出都会抛异常（调用失败、发送前放弃、中断）；模型返回之后才抛的错
#   （交付前取消判定、run_once 之后的二次检查）发生时，带着它的调用已返回确认，回执是 consumed，无需收尾。以后若在认领和
#   调用之间加了不抛异常的退出路径，要同步在那里收尾。不在正常结束时收尾：派活回合会跨好几片共用同一个回合号（例如等子代理
#   完成），正常结束一片就收尾会把发给这个进行中任务的插话提前拒掉。
#   failure 是这一片抛出的异常，只决定这次释放计不计次（与前台终态同一判据 failure_counts_toward_release_limit：
#   只有会让回合崩溃的失败计次，超时、连接、环境故障、中断不计次）。
#   收尾失败只吞掉，不能盖住原异常；回执留在原状态。副作用：写补充消息回执、删回合索引。
# LLM: 辅助收尾自身的actual来源拒绝也必须原对象上抛，不改为尽力成功；普通收尾故障仍保原失败。
# 函数用途: 仅普通失败收尾补充消息；actual未结由调用方绕过，持久责任不提前清掉。
def _settle_unconsumed_background_turn_input(agent: object, request: BackgroundRunRequest, failure: Exception) -> None:
    turn_id = _scheduler_run_id(request) or _session_task_run_id(request) or _session_message_run_id(request)
    store = getattr(agent, "conversation_store", None)
    if not turn_id or store is None:
        return
    try:
        store.guidance.recovery.reject_pending(
            turn_id, reject_reserved=True, release_task_body=not _session_task_turn_was_cancelled(agent, request),
            failure=failure,
        )
    except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
        raise
    except Exception:  # best-effort: 收尾失败不能覆盖正在向上抛出的原执行异常。
        pass


# LLM: 只从唤醒信封里取**结构化**字段（reason 与 metadata.session_task_id）组装一个最小请求对象，
#   供"这条唤醒对应的会话任务是否已取消"的判定使用；不读正文、不解析摘要、不猜任务号。
# 函数用途: 把一条唤醒信号转成取消判定所需的回合请求。
def _background_run_request_for_wake(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    reason: str,
    now: float,
) -> BackgroundRunRequest:
    return BackgroundRunRequest(
        thread_id=signal.thread_id,
        task_id=signal.root_task_id,
        reason=reason,
        now=now,
        wake_signal=signal.to_dict() if hasattr(signal, "to_dict") else None,
    )


# LLM: 按将要执行的唤醒信封算这一片的精确回合号，判据与 _run_params 注入时完全同源（定时 run、派活、会话消息唤醒三种，
#   其余为空串）；批次传首条——_batched_wake_signal 以首条为 primary，沿用它的 wake_signal_id、reason 与 metadata。
#   只读信封结构化字段。写进尝试账的在途记录，进程中途死亡时 C6 按它收尾那一片认领的补充消息。
# 函数用途: 算出一条唤醒将要执行的那一片的回合号。
def _wake_turn_id(signal: WakeSignal) -> str:
    request = BackgroundRunRequest(
        thread_id=signal.thread_id, task_id=signal.root_task_id, reason=str(signal.reason or ""), now=0.0,
        wake_signal=signal.to_dict(),
    )
    return _scheduler_run_id(request) or _session_task_run_id(request) or _session_message_run_id(request)


# LLM: 派活回合的取消判定只有这一个：开跑前（_retire_cancelled_task_wake）、交付前（_run_agent，停止旗不在本线程时的纵深防线）、
#   后台片收尾（_settle_unconsumed_background_turn_input 决定派活正文退不退）、跑完一片后的唤醒结案都用它。必须读**跨线程可见且不可撤销**
#   的事实，而不是本线程的 is_interrupted()（per-thread，停止旗不在本线程时读不到）：唯一的权威事实是会话任务记录，cancelled 是终态，
#   状态机不允许它回到 done。按派活唤醒信封自带的 session_task_id（_session_task_run_id，与 _run_params 注入正文时的回合号同源）
#   直接 session_tasks.load 读，不按"任务绑在这一片的回合号上"反查：任务可能还没绑定回合（排队中取消，或开跑后、第一次认领正文
#   之前取消），按号精确读一次，也不用扫全部会话任务。不是派活回合（定时 run、会话消息唤醒）返回 False：它们跑的是自己的活，
#   R-b 之后也认领不到派活正文。任务不存在或记录读不出返回 False（不因为读不到就当成取消，避免误伤正常交付）。
#   已知代价：开跑后、第一次认领正文之前到的取消，派活回合认领不到已撤回的正文，那一次模型调用照样发生，答复在交付前按这里
#   读到 cancelled 丢弃、唤醒结案（ae 探针 ra-residual-window）。
# 函数用途: 判断这个后台回合所属的派活任务是否已经被取消。
def _session_task_turn_was_cancelled(agent: object, request: BackgroundRunRequest) -> bool:
    task_id = _session_task_run_id(request)
    if not task_id:
        return False
    tasks = getattr(getattr(agent, "conversation_store", None), "session_tasks", None)
    if tasks is None:
        return False
    try:
        task = tasks.load(task_id)
    except (OSError, ValueError, TypeError):
        return False
    return str(getattr(task, "status", "") or "") == SESSION_TASK_CANCELLED


# LLM: 命中条件全部结构化：任务绑定的 conversation_request_id 与本次 request 的 task_id 一致。
#   不在派活回合、任务已终态、或读账失败都安静返回（不改任何状态、不影响交付）。
#   摘要取本回合的最终答复（结构化字段 response），让发送方的回报带上"目标到底说了什么"，
#   不解析正文、不复制任务正文；答复为空时留空，回报照样发出。
# LLM: 收口回调若抛actual未知不得吞掉；不由确认文案或一般error_code补成功。
# 函数用途: 收口真正完成的任务；委派终态必须补原sender回报，失败保原wake，不重执业务；普通附加回报仍沿原边界。
def _close_out_session_task_turn(
    agent: object,
    request: BackgroundRunRequest,
    execution: BackgroundExecutionResult,
    *,
    turn_id: str = "",
) -> None:
    from .session_task_report import TaskTurnOutcome, close_out_turn

    if execution.runtime_status == "unfinished":
        return

    # 回合号必须与注入正文时用的同一个：定时/派活唤醒来自结构化唤醒信封，
    # 其余后台片回落到 request.task_id（原来唯一来源）。
    resolved_turn_id = str(turn_id or "").strip() or str(getattr(request, "task_id", "") or "").strip()
    if not resolved_turn_id:
        return
    from .im_delegation_delivery import delegated_delivery_task

    delegated = delegated_delivery_task(agent, request.thread_id, task_id=request.task_id)
    from .background_failed_task import closed_failure_without_handlers

    identity = getattr(execution, "execution_identity", None) or {}
    store = getattr(agent, "conversation_store", None)
    session_tasks = getattr(store, "session_tasks", None) if store is not None else None
    original_task = (
        session_tasks.load(identity.get("task_id", ""))
        if session_tasks is not None and identity.get("task_id")
        else None
    )
    failed_without_handlers = bool(original_task is not None and original_task.target_thread_id == request.thread_id
        and closed_failure_without_handlers(agent, original_task, identity))
    try:
        closed = close_out_turn(
            agent,
            resolved_turn_id,
            TaskTurnOutcome(
                ok=not failed_without_handlers and not bool(getattr(execution, "error", None))
                   and execution.runtime_status not in {"failed", "error"},
                summary=str(getattr(execution, "response", "") or "").strip(),
                result_refs=tuple(str(item['path']) for item in getattr(execution, 'delivery_artifacts', ())
                                  if isinstance(item.get('path'), str)),
                result_artifacts=delivery_result_artifacts(execution),
                delivery_artifact_diagnostics=tuple(getattr(execution, 'delivery_artifact_diagnostics', ()) or ()),
            ),
        )
        if closed is not None:
            from .session_task_report import result_report_key

            if store is not None and hasattr(store, "session_tasks") and hasattr(store.session_tasks, "record_turn_reply_linkage"):
                try:
                    store.session_tasks.record_turn_reply_linkage(
                        closed.task_id,
                        reply_message_id=f"reply-{closed.task_id}" if getattr(execution, "response", None) else "",
                        result_report_receipt=result_report_key(closed),
                    )
                except Exception:  # best-effort: turn reply linkage is non-fatal metadata indexing
                    pass

        if identity.get("run_id") and identity.get("attempt_id"):
            from .session_tasks import (
                confirm_background_task_completion,
                retry_completed_task_learning,
            )

            repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
            if repo is not None and repo.business_context_for_execution(
                    owner_id=str(agent.home_paths.owner_id), run_id=identity["run_id"], attempt_id=identity["attempt_id"]) is not None:
                completion = confirm_background_task_completion(agent, run_id=identity["run_id"], attempt_id=identity["attempt_id"])
                if completion is not None:
                    retry_completed_task_learning(agent, completion.task_id)
        from .session_task_report import delegated_result_report_pending

        if delegated is not None:
            current = delegated_delivery_task(agent, request.thread_id, task_id=request.task_id)
            if current.status == "cancelled":
                raise InterruptedError("委派任务已取消")
            if current.status not in {"done", "failed"} or delegated_result_report_pending(agent, request.thread_id, task_id=request.task_id):
                raise BackgroundCapacityDeferred('delegated_result_report_pending')
    except (InterruptedError, BackgroundCapacityDeferred, BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
        raise
    except Exception:  # noqa: BLE001 - 普通附加回报仍沿旧边界；委派失败保留原wake重试。
        if delegated is not None:
            raise BackgroundCapacityDeferred('delegated_result_report_pending') from None
        return


# LLM: 后台从原run解析固定/继承来源；完成回调仅在同宿主范围交接精确RunParams，不修改业务结果或typed turn-end。
# 函数用途: 为普通与定时后台工作绑定模型，继承模型在安全请求边界采用显式变更。
def _invoke_background_main_agent(
    runtime: BackgroundMainAgentRuntime,
    thread: ConversationThread,
    request: BackgroundRunRequest,
    goal_context: GoalRuntimeContext,
    delivery_availability: tuple[bool | None, bool | None],
    *, completed_run_callback: Callable[[RunParams], None] | None = None,
) -> tuple[object, dict[str, object]]:
    from ..backends.provider_availability import one_attempt
    from ..scheduler.execution import scheduled_model_scope
    from ..settings.model_scope import provider_availability_key

    with scheduled_model_scope(runtime.agent, thread, request), one_attempt(
        provider_availability_key(runtime.agent, getattr(runtime.agent, "config", None))
    ):
        try:
            return _invoke_background_main_agent_with_model(
                runtime, thread, request, goal_context, delivery_availability,
                completed_run_callback=completed_run_callback)
        except Exception as exc:
            # 预压缩和探针也可能在主采样前失败；只在原模型仍绑定时补齐路线。
            from ..model_request_selection import bind_background_failure

            bind_background_failure(runtime.agent, exc)
            raise


# LLM: 后台整片复用模型快照；精确完成身份沿宿主回调透传，不进模型参数；已核实Goal/调度来源仍透传宿主事件。
#   _background_model_inputs 给出的回合触发类型原样交给执行层，每次模型尝试都写进本片 RunParams。
# 函数用途: 用当前选定模型继续后台主代理，子代理仍从创建时的配置继承。
def _invoke_background_main_agent_with_model(
    runtime: BackgroundMainAgentRuntime,
    thread: ConversationThread,
    request: BackgroundRunRequest,
    goal_context: GoalRuntimeContext,
    delivery_availability: tuple[bool | None, bool | None],
    *, completed_run_callback: Callable[[RunParams], None] | None = None,
) -> tuple[object, dict[str, object]]:
    proactive_delivery_available, _ = delivery_availability
    wake_prompt = background_prompt(
        request.reason,
        goal=goal_context.goal,
        other_goals=goal_context.other_goals,
        goal_subagent_phase=goal_context.subagent_phase,
        wake_signal=request.wake_signal,
    )
    user_prompt, continuation_injection, turn_trigger = _background_model_inputs(
        request,
        task_objective=goal_context.task_objective,
        wake_prompt=wake_prompt,
        task_origin=(goal_context.durable_task_id, goal_context.durable_task_objective),
    )
    execution = BackgroundExecutionDependencies(
        agent=runtime.agent,
        store=runtime.store,
        prepare_run=partial(
            _run_params, request=request, agent=runtime.agent, goal_context=goal_context,
            proactive_delivery_available=proactive_delivery_available,
        ),
    )
    return invoke_background_turn(
        execution, thread, request, user_prompt=user_prompt,
        continuation_injection=continuation_injection,
        proactive_delivery_available=proactive_delivery_available,
        turn_trigger=turn_trigger, completed_run_callback=completed_run_callback,
    )


# LLM: 会话运行时 keeps child completion inside the originating active turn. When an exact task
# objective exists, the objective stays the run's user_prompt (recall, root prompt, compaction), the
# synthetic wake instruction stays a soft runtime injection, and a typed lifecycle TurnTrigger makes the
# slice open with a host event instead of a second "# User Task". Other background kinds keep their
# one-shot prompt; a generic wake trigger carries only preload identity, not lifecycle presentation.
# Host decisions read the trigger/wake_signal fields, never this prose.
# The third item is an agent_core.runtime.turn_trigger.TurnTrigger or None. task_origin is the Goal or scheduler run
# source already validated by _goal_runtime_context: that id is task-origin, not a historical request, so it
# never enters origin_request_ids and its objective travels as origin_task. Its scheduled continuation-derived
# ids ({root}-continue-<8hex>[-visit-n]) have no chat message either and count as the same task origin.
# With no request id at all the resolved objective travels as origin_task as well.
# 函数用途: 选择后台模型的用户任务、追加唤醒说明和回合触发类型，子代理回报后本片记为宿主事件而不是新的用户请求。
def _background_model_inputs(
    request: BackgroundRunRequest,
    *,
    task_objective: str,
    wake_prompt: str,
    task_origin: tuple[str, str] = ("", ""),
) -> tuple[str, list[str], object | None]:
    from .lifecycle_wake_event import lifecycle_wake_turn_trigger

    # 会话间派活优先按结构化唤醒信封分流：它既不是用户轮、也不是子代理生命周期片，
    #   任务正文已经在目标队列里（guidance 宿主事件），这里只负责让回合开头是宿主事件。
    session_task_trigger = _session_task_turn_trigger(request)
    if session_task_trigger is not None:
        return str(wake_prompt or ""), [], session_task_trigger

    objective = str(task_objective or "").strip()
    if not _is_active_turn_lifecycle_continuation(request, objective):
        return str(wake_prompt or ""), [], _background_tool_preload_trigger(request)
    from ..scheduler.effect_scope import _canonical_scheduled_root

    origin_task_id, origin_objective = task_origin
    wake_ids = _background_active_turn_request_ids(request)
    # 与 _background_request_objective 同一结构规则：任务来源本身及其定时续接派生号都没有聊天消息，按任务来源处理。
    origin_ids = {item for item in wake_ids
                  if origin_task_id and (item == origin_task_id or _canonical_scheduled_root(item) == origin_task_id)}
    history_ids = [item for item in wake_ids if item not in origin_ids]
    origin_task = (origin_objective or objective) if origin_ids else ("" if history_ids else objective)
    trigger = lifecycle_wake_turn_trigger(request.reason, request.wake_signal, history_ids, origin_task)
    return objective, ["[active-turn-continuation]\n" + str(wake_prompt or "").strip()], trigger


# LLM: 只按唤醒信封的结构化 metadata 判断"本片是不是会话间派活"；reason 字符串不参与判定。
#   缺 session_task_id 时返回 None（按普通后台片处理），不凭空造派活回合。
# 函数用途: 由派活唤醒信封生成派活回合触发；不是派活唤醒时返回 None。
def _session_task_turn_trigger(request: BackgroundRunRequest) -> object | None:
    from ..agent_core.runtime.turn_trigger import session_task_turn_trigger

    return session_task_turn_trigger(request.wake_signal)


# 函数用途: 判断一条结构化唤醒是否应沿用原主任务的用户目标与工具历史。
def _is_active_turn_lifecycle_continuation(
    request: BackgroundRunRequest,
    task_objective: str,
) -> bool:
    return (
        bool(str(task_objective or "").strip())
        and (str(request.reason or "").strip().lower() in SUBAGENT_LIFECYCLE_WAKE_REASONS
             or request.reason in {"task_input_resolved", USER_INPUT_YIELD_WAKE_REASON})
    )


# LLM: Goal continuation is a real 会话运行时 turn, so its terminal assistant message must enter
# the canonical owner transcript even while the Goal remains active. Child lifecycle/capability
# wakes are still internal control events; current child facts and unread envelopes, not the
# slice-start snapshot, determine whether the integration response is ready to publish.
# 能力控制片完成根任务后允许原模型回复进入交付；旧失败遇到已接续的源 run 也读当前子树和邮箱。
# 这里只读结构化状态，正文/附件过滤与幂等仍归交付层；同步当前失败、能力完成和旧信封交错回归。
# 函数用途: 决定后台模型回复是否进入用户会话；原开始快照不能吞掉长工作片已吸收结果后的最终汇报。
def _background_delivery_decision(agent: object, request: BackgroundRunRequest, *,
        store: ConversationStore | None = None, user_reply_accepted: bool = False) -> tuple[bool, str]:
    deliver, reason = _base_background_delivery_decision(agent, request, store=store)
    # 仅在子代理等待抑制时，允许本轮已接收的用户输入覆盖交付决定。
    if not deliver and user_reply_accepted and reason in {
        "thread_goal_lifecycle_internal", "partial_subagent_success",
        "subagent_capability_request_open_internal", "subagent_capability_granted_internal",
    }:
        return True, "active_turn_user_reply"
    return deliver, reason


def _base_background_delivery_decision(
    agent: object,
    request: BackgroundRunRequest,
    *,
    store: ConversationStore | None = None,
) -> tuple[bool, str]:
    """Keep partial child integration internal and publish one fresh terminal turn."""
    task_status = _background_task_link_status(agent, request, store=store)
    reason = str(request.reason or "").strip().lower()
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    goal_status = _matching_goal_status(store, request)
    if goal_status == "complete":
        return True, "thread_goal_completion"
    if goal_status in {"blocked", "budget_limited", "usage_limited"}:
        return True, f"thread_goal_{goal_status}"
    if task_status in {"abandoned", "cancelled", "interrupted", "superseded"}:
        return False, f"task_{task_status}"
    # 用户问题在本轮被实际接收后，最初的后台唤醒原因不能吞掉模型答复。
    # 取消与目标终态由上面的原合同处理。
    task_completed = task_status == "completed"
    if reason == "thread_goal_continue":
        if task_completed:
            return True, "thread_goal_completion"
        # 会话运行时 starts an ordinary turn when an active Goal continues while the thread is idle.
        # The turn may keep the Goal active, but its final assistant item still belongs to the
        # rollout and remains visible. Suppressing it here made the provider spend/output tokens
        # while the owner saw only a finished thinking block and an apparently vanished main row.
        return True, "thread_goal_progress"
    if goal_status == "active" and reason in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return False, "thread_goal_lifecycle_internal"
    if reason in {"subagent_capability_request_open", "subagent_capability_granted"}:
        if task_completed:
            return True, "capability_lifecycle_completion"
        # 会话运行时 treats child approvals as active-turn control events, not assistant replies.
        # Our durable wake still lets the parent route the request or continue the exact child,
        # but publishing that intermediate model draft races the child runner and can place an
        # already-stale "still waiting" paragraph below newer TUI activity.  The live child panel
        # remains the owner-visible progress source; the terminal runner wake owns the final report.
        return False, f"{reason}_internal"
    if reason == "user_guidance" and not task_completed:
        # /btw already has a deterministic control acknowledgement.  Applying the
        # guidance is an internal continuation; a second model status paragraph is
        # noisy and can be stale before the next task checkpoint.
        return False, "user_guidance_applied_internal"
    if reason in SCHEDULED_WAKE_REASONS and _internal_subagent_continuation(request):
        # wait/自动巡场只是内部续推面，不是用户通知面。即使最后一个 child 恰好在本轮
        # 结束前转为终态，也不能把模型的调度碎碎念送进普通聊天；runner completion
        # 的 wake（或 observation fallback）才是首选整合入口。只有本轮 runtime 已把
        # 精确任务链接转为 completed，才发送模型的自然最终回复。
        if task_completed:
            return True, "internal_scheduled_completion"
        return False, "internal_scheduled_continuation"
    if reason == "technical_cutoff_continue":
        related, state_error = _related_subagent_runs(agent, request.task_id)
        if state_error and state_error != "subagent_root_not_found":
            return False, state_error
        from ..subagents.models import SUBAGENT_ENDED_STATUSES, task_status_in

        children = [task for task in related if str(getattr(task, "id", "")) != request.task_id]
        if any(not task_status_in(getattr(task, "status", ""), SUBAGENT_ENDED_STATUSES) for task in children):
            return False, "technical_continuation_children_active"
        return True, "technical_continuation_completion"
    if reason != "subagent_runner_finished":
        return True, "non_subagent_completion"
    status = str(metadata.get("status") or "").strip().upper()
    root_task_id = str(wake.get("root_task_id") or request.task_id or "").strip()
    if not root_task_id:
        return True, "subagent_root_unknown"
    related, state_error = _related_subagent_runs(agent, root_task_id)
    if status != "DONE" and not state_error:
        continued, state_error = _completion_sources_have_continued(related, wake)
        if not continued and not state_error:
            return True, "subagent_non_success_terminal"
    if state_error:
        # A broken or missing child record cannot prove that the current task tree
        # has settled.  Keep the model's integration turn internal unless the exact
        # durable root-task link already reached completed.  This mirrors the same
        # terminal-state gate used when all child rows are readable and prevents an
        # unrelated historical parse error from leaking partial child chatter.
        if task_completed:
            return True, f"root_task_completed_with_{state_error}"
        return False, state_error
    from ..subagents.models import SUBAGENT_ENDED_STATUSES, task_status_in

    if any(
        not task_status_in(getattr(task, "status", ""), SUBAGENT_ENDED_STATUSES) for task in related
    ):
        return False, "partial_subagent_success"
    return _terminal_subagent_delivery_decision(agent, store, wake, root_task_id)


# LLM: 只读本次 canonical 根查询和信封成员；当前失败及时通知，缺失/未知沿原收口错误规则，不退回历史状态。
# 函数用途: 判断失败事件的全部来源是否已接续，覆盖普通批次及观察后备，保留仍需处理的真实失败。
def _completion_sources_have_continued(
    related: list[object], wake: dict[str, Any],
) -> tuple[bool, str]:
    from ..subagents.models import (
        SUBAGENT_ENDED_STATUSES,
        SUBAGENT_REUSABLE_STATUSES,
        task_status_in,
    )

    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    events = metadata.get("events")
    envelopes = [wake, *(item for item in events if isinstance(item, dict))] if isinstance(events, list) else [wake]
    run_ids = set()
    for envelope in envelopes:
        sources = envelope.get("source_agent_ids")
        if isinstance(sources, list):
            run_ids.update(str(item).strip() for item in sources if str(item).strip())
        source_id = str(envelope.get("source_agent_id") or "").strip()
        if source_id:
            run_ids.add(source_id)
    current = {str(getattr(task, "id", "")): task for task in related}
    if not run_ids or not run_ids.issubset(current):
        return False, "subagent_completion_source_unknown"
    statuses = [getattr(current[run_id], "status", "") for run_id in run_ids]
    if not all(task_status_in(status, SUBAGENT_ENDED_STATUSES | SUBAGENT_REUSABLE_STATUSES) for status in statuses):
        return False, "subagent_state_unknown"
    if any(task_status_in(status, SUBAGENT_ENDED_STATUSES - {"DONE"}) for status in statuses):
        return False, ""
    return True, ""


# LLM: Owner delivery follows the same durable mailbox barrier as task closeout.
# Only the exact active batch is sampled; any other same-root lifecycle envelope
# suppresses this draft without interpreting child prose or terminal tree shape.
# 函数用途: 根据当前批次之外是否还有未读信封，决定抑制或发送最终汇总。
def _terminal_subagent_delivery_decision(
    agent: object,
    store: ConversationStore | None,
    wake: dict[str, Any],
    root_task_id: str,
) -> tuple[bool, str]:
    from .task_promotion import conversation_task_has_unseen_lifecycle_wakes

    pending = conversation_task_has_unseen_lifecycle_wakes(
        store or getattr(agent, "conversation_store", None),
        root_task_id,
        active_wake_signal_ids=_background_wake_signal_ids(wake),
    )
    return (
        (False, "subagent_completion_mailbox_pending")
        if pending
        else (True, "root_subagents_terminal")
    )


# LLM: 读取 exact wake goal/task；冲突和损坏是未知状态，不得当作没有目标或推断完成。
# 函数用途: 为后台结果投影读取真实目标状态，不修改生命周期。
def _matching_goal_status(
    store: ConversationStore | None,
    request: BackgroundRunRequest,
) -> str:
    if store is None:
        return ""
    try:
        wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
        metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
        goal = store.goals.load(request.thread_id, goal_id=str(metadata.get("goal_id") or ""), task_id=str(request.task_id or "").strip())
    except Exception:
        return "state_conflict"
    if goal is None:
        return ""
    if str(getattr(goal, "task_id", "") or "").strip() != str(request.task_id or "").strip():
        return ""
    return str(getattr(goal, "status", "") or "").strip().lower()


def _background_task_link_status(
    agent: object,
    request: BackgroundRunRequest,
    *,
    store: ConversationStore | None = None,
) -> str:
    """Read the durable root-task state without inferring cancellation from model text."""
    from .task_promotion import conversation_task_lineage_status

    task_id = str(request.task_id or "").strip()
    selected_store = store or getattr(agent, "conversation_store", None)
    if not task_id or selected_store is None:
        return ""
    try:
        link, error = selected_store.tasks.link_report(request.thread_id, task_id)
    except Exception:
        return ""
    if error is not None or link is None:
        return ""
    # 已结束回合被换代续作（含本唤醒自己的工作工具）时按继任链的当前代次判断，不当作被新请求取代。
    return conversation_task_lineage_status(selected_store, link)


def _internal_subagent_continuation(request: BackgroundRunRequest) -> bool:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    return str(wake.get("registered_by_tool") or "").strip() in {
        "goal_progress_continuation",
        # 历史数据兼容: wait 工具下架前登记的进度监督 policy 仍按内部续跑处理。
        "wait",
    }


def _goal_subagent_phase(agent: object, root_task_id: str) -> tuple[str, str]:
    """Return a structured child phase for one exact goal task."""
    related, state_error = _related_subagent_runs(agent, root_task_id)
    if state_error == "subagent_root_not_found":
        return "no_subagents", ""
    if state_error:
        return "subagent_state_unknown", state_error
    from ..subagents.models import SUBAGENT_ENDED_STATUSES, task_status_in

    active_count = sum(
        1
        for task in related
        if not task_status_in(getattr(task, "status", ""), SUBAGENT_ENDED_STATUSES)
    )
    if active_count:
        return "subagents_active", ""
    return "subagents_terminal", ""


def _task_stop_fenced(agent: object, task_id: str) -> bool:
    """只读复核主代理任务当前执行轮是否已挂起持久停止围栏。"""
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    checker = getattr(repo, "main_agent_run_stop_fenced", None)
    if not task_id or not callable(checker):
        return False
    try:
        return bool(checker(task_id))
    except Exception:  # noqa: BLE001 - 运行账读取暂不可用时不提前丢弃，交执行前权威闸核验。
        return False


def _wake_signal_is_stale(
    agent: object,
    store: ConversationStore,
    signal: WakeSignal,
    lifecycle_reason: str,
) -> bool:
    """Drop only wakes whose exact durable task/goal is already terminal."""
    reason = str(lifecycle_reason or "").strip().lower()
    task_id = str(getattr(signal, "root_task_id", "") or "").strip()
    if reason == "thread_goal_continue":
        metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
        try:
            goal = store.goals.load(
                signal.thread_id,
                goal_id=str(metadata.get("goal_id") or "").strip(),
            )
        except Exception:
            return False
        return (
            goal is None
            or str(getattr(goal, "goal_id", "") or "").strip()
            != str(metadata.get("goal_id") or "").strip()
            or str(getattr(goal, "task_id", "") or "").strip() != task_id
            or str(getattr(goal, "status", "") or "").strip().lower() != "active"
            or _task_stop_fenced(agent, task_id)
        )
    if not task_id:
        return False
    if reason in SCHEDULED_WAKE_REASONS or reason == "task_ledger_resume":
        return _task_stop_fenced(agent, task_id) or _signal_task_link_is_terminal(agent, store, signal, reason)
    if reason not in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return False
    if _task_stop_fenced(agent, task_id):
        return True
    # LLM: 真机复现(2026-09-11, 受控场景)修复"父级已空闲、孩子等裁决"的双向等待：
    # 能力申请类唤醒进到这里时，父代理**自己那一轮已经 done**，于是
    # _signal_task_link_is_terminal 判"父 task terminal"→把唤醒当过期丢弃
    # （实测 created_at 与 handled_at 只差 0.8 秒、父代理零新回合，子代理永久 BLOCKED）。
    # 但"父轮次结束"恰恰是子代理在等它的前提：只有父代理真的再跑一轮才能裁决。
    # 因此只要源子代理仍有 OPEN 能力申请/gap，这类唤醒就不得按过期丢弃。
    # 判据只看结构化字段；不解析子代理正文，也不猜测阻塞原因。
    if reason in {
        "subagent_capability_request_open",
        "subagent_runner_finished",
    } and _source_child_awaits_parent_decision(agent, signal):
        return False
    if _delegated_session_task_closed(agent, store, signal):
        return True
    return _signal_task_link_is_terminal(agent, store, signal, reason)


# LLM: 委派根的终态权威是 canonical SessionTask；它 failed/cancelled 后 TaskLink 可能仍 active，孩子迟到的生命周期
#   唤醒没有接收方，lifecycle_session_task_origin 会按身份无效拒绝，5 次后被隔离成“数据损坏”（真机 2026-11-16 22:08）。
#   只读精确任务；读失败、非本线程任务或仍欠原 sender 结果回报时按未终态处理，原补账入口不受影响。
# 函数用途: 判断生命周期唤醒所属的委派会话任务是否已失败或取消且无待补回报。
def _delegated_session_task_closed(agent: object, store: ConversationStore, signal: WakeSignal) -> bool:
    task_id = str(getattr(signal, "root_task_id", "") or "").strip()
    tasks = getattr(store, "session_tasks", None)
    if not task_id or tasks is None:
        return False
    try:
        task = tasks.load(task_id)
    except Exception:  # noqa: BLE001 - 读不到原任务时保持原判定，不放宽也不丢唤醒
        return False
    if (task is None or str(getattr(task, "target_thread_id", "") or "") != str(signal.thread_id or "")
            or str(getattr(task, "status", "") or "") not in {"failed", "cancelled"}):
        return False
    from .session_task_report import delegated_result_report_pending

    try:
        return not delegated_result_report_pending(agent, signal.thread_id, task_id=task_id)
    except Exception:  # noqa: BLE001 - 回报状态未知时保留唤醒，交原补账路径处理
        return False


# LLM: 从唤醒信号的源子代理读结构化申请状态；读不到一律返回 False（保持原过期判定，不放宽唤醒）。
# 函数用途: 判断该唤醒的源子代理是否仍在等待父级裁决。
def _source_child_awaits_parent_decision(agent: object, signal: object) -> bool:
    manager = getattr(agent, "subagents", None)
    run_id = str(getattr(signal, "source_agent_id", "") or "").strip()
    if manager is None or not run_id:
        return False
    try:
        task = manager.load(run_id)
    except Exception:
        return False
    return _child_awaits_parent_decision(task)


def _child_awaits_parent_decision(task: object | None) -> bool:
    if task is None:
        return False
    from ..subagents.model_capabilities import capability_request_requires_parent_resolution

    for request in getattr(task, "capability_requests", []) or []:
        if capability_request_requires_parent_resolution(getattr(request, "status", "OPEN")):
            return True
    # 真机实测(2026-09-11)：route 完成后 request 会进入终态 GAP（"无匹配能力"），
    # 真正等待父级的是它留下的 OPEN capability_gap（需要 triage）。只查 request 会漏掉这一整类。
    return any(
        str(getattr(gap, "status", "")).strip().upper() == "OPEN"
        for gap in getattr(task, "capability_gaps", []) or []
    )


def _signal_task_link_is_terminal(
    agent: object,
    store: ConversationStore,
    signal: WakeSignal,
    reason: str,
) -> bool:
    task_id = str(getattr(signal, "root_task_id", "") or "").strip()
    if not task_id:
        return False
    status = _background_task_link_status(
        agent,
        BackgroundRunRequest(
            thread_id=signal.thread_id,
            task_id=task_id,
            reason=reason,
        ),
        store=store,
    )
    return status.upper() in _TASK_LINK_TERMINAL_STATUSES


# LLM: 调度器仅按精确 Goal 唤醒、未读插话和子代理状态决定等待；修改须联测父子能力申请与恢复。
# 函数用途: 有子代理继续执行时抑制空转，有插话或待处理能力申请时放行父级。
def _goal_wake_waits_for_child_event(
    agent: object,
    store: ConversationStore,
    signal: WakeSignal,
    lifecycle_reason: str,
) -> bool:
    """A plain goal continuation does not poll while exact related children are active."""
    if str(lifecycle_reason or "").strip().lower() != "thread_goal_continue":
        return False
    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    if str(metadata.get("guidance_id") or "").strip():
        return False
    task_id = str(getattr(signal, "root_task_id", "") or "").strip()
    try:
        if store.guidance.pending("task", task_id, limit=1):
            return False
    except Exception:
        return False
    # LLM: 互等死锁修复(2026-09-11 真机实测)。子代理"等父级裁决"时在状态上仍是 active，
    # 若这里一律跳过父级唤醒，就会出现"父级等孩子结束、孩子等父级授权"的双向等待：
    # 实测父代理整轮卡死 20 分钟以上。因此只要存在**需要父级处理的 OPEN 能力申请**，
    # 就必须放行唤醒——这正是父级唯一能推进的动作。
    # 函数用途: 有孩子等待父级裁决时不再抑制父级唤醒。
    if _related_children_need_parent_decision(agent, task_id):
        return False
    phase, state_error = _goal_subagent_phase(agent, task_id)
    return not state_error and phase == "subagents_active"


# LLM: 判据只看结构化事实——孩子的 capability_requests 里是否有需要父级裁决的 OPEN 项；
# 不解析子代理正文，也不猜测阻塞原因。
# 函数用途: 判断某个 goal 任务下是否有子代理正在等待父级裁决。
def _related_children_need_parent_decision(agent: object, root_task_id: str) -> bool:
    try:
        related, state_error = _related_subagent_runs(agent, root_task_id)
    except Exception:
        return False
    if state_error:
        return False
    from ..subagents.model_capabilities import capability_request_requires_parent_resolution

    for task in related:
        for request in getattr(task, "capability_requests", []) or []:
            if capability_request_requires_parent_resolution(getattr(request, "status", "OPEN")):
                return True
        if any(str(getattr(gap, "status", "")) == "OPEN" for gap in getattr(task, "capability_gaps", []) or []):
            return True
    return False


def _wake_signal_should_skip(
    agent: object,
    store: ConversationStore,
    signal: WakeSignal,
    lifecycle_reason: str,
) -> bool:
    from .technical_continuation import (
        USER_INPUT_YIELD_WAKE_REASON,
        WAKE_REASON,
        claim_wake,
        user_input_yield_wake_valid,
    )
    if lifecycle_reason == WAKE_REASON:
        return not claim_wake(agent, store, signal)
    if lifecycle_reason == USER_INPUT_YIELD_WAKE_REASON:
        return not user_input_yield_wake_valid(store, signal)
    return _wake_signal_is_stale(
        agent,
        store,
        signal,
        lifecycle_reason,
    ) or _goal_wake_waits_for_child_event(agent, store, signal, lifecycle_reason)


_LEGACY_AUDIT_EVENT_TYPES = frozenset({"audit_finding", "audit_capacity_alert"})


def _is_legacy_audit_event(event_type: str, metadata: object) -> bool:
    return (
        str(event_type or "").strip().lower() in _LEGACY_AUDIT_EVENT_TYPES
        or (isinstance(metadata, dict) and metadata.get("audit_source_worker") is True)
    )


def _is_legacy_audit_wake(signal: WakeSignal) -> bool:
    return _is_legacy_audit_event(signal.reason, signal.metadata)


# LLM: Runtime lifecycle checks prefer the indexed root lookup that reloads exact canonical runs.
# Legacy/fake managers without that adapter retain one full-scan compatibility path; production
# scheduling must never deepcopy unrelated historical trees on each readiness tick.
# 函数用途: 读取一个根任务的真实子代理状态，供完成合批、投递和续跑判断复用。
def _related_subagent_runs(agent: object, root_task_id: str) -> tuple[list[object], str]:
    if not root_task_id:
        return [], "subagent_root_unknown"
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return [], "subagent_state_unavailable"
    try:
        root_reader = getattr(manager, "list_runs_for_root_report", None)
        if callable(root_reader):
            report = root_reader(root_task_id)
            if list(getattr(report, "load_errors", []) or []):
                return [], "subagent_state_load_error"
            tasks = list(getattr(report, "runs", []) or [])
        elif callable(getattr(manager, "list_runs_report", None)):
            report = manager.list_runs_report()
            if list(getattr(report, "load_errors", []) or []):
                return [], "subagent_state_load_error"
            tasks = list(getattr(report, "runs", []) or [])
        else:
            tasks = list(manager.list_runs())
    except Exception:
        return [], "subagent_state_load_error"
    related = [
        task
        for task in tasks
        if str(getattr(task, "id", "") or "") == root_task_id
        or str(getattr(task, "root_id", "") or "") == root_task_id
    ]
    return (related, "") if related else ([], "subagent_root_not_found")


# 后台主代理产出的投递路由。只有"内部/无真实外部路由"(子代理事件叫回、定时巡检默认走 internal)才
# 尝试升级成主动外呼:若该会话绑过可主动外呼的通道(飞书)就投到那个通道,这样"叫回来产出的汇总"才发
# 得到用户所在真渠道、不进内部黑洞。显式外部路由(feishu/wechat/chat…进度策略或入站消息带来的)一律
# 原样尊重,不改既有语义;没有可外呼绑定则保持原路由(internal → 单机/CLI 行为不变)。
_INTERNAL_ROUTE_CHANNELS = frozenset({"internal", ""})


# LLM: internal 路由只能按原 proactive capability 升级；飞书按 canonical group owner 选群，其它用户选原发起人，显式路由不变。
# 函数用途: 为后台回复选择原用户或原群目标，不混淆飞书 chat_id 与 open_id。
def _resolve_delivery_route(
    thread: object,
    request: BackgroundRunRequest,
    *,
    supports_proactive: Callable[[str], bool] | None = None,
) -> tuple[str, str]:
    channel = str(getattr(request, "route_channel", "") or "")
    route_target = str(getattr(request, "route_target", "") or "")
    if channel in _INTERNAL_ROUTE_CHANNELS:
        binding = _latest_proactive_binding(thread, supports_proactive=supports_proactive)
        if binding is not None:
            from .channels import binding_delivery_target

            return binding.channel, binding_delivery_target(binding.channel, binding.channel_user_id, binding.channel_conversation_id,
                group='/groups/' in str(getattr(thread, 'owner_id', '') or ''))
    return channel, route_target or default_route_target(thread, channel)


# LLM: 候选绑定按结构化 capability 和目标存在性过滤，再以 last_active_at 选最近通道。
# 函数用途: 返回会话中最近可主动外呼的通道绑定。
def _latest_proactive_binding(
    thread: object,
    *,
    supports_proactive: Callable[[str], bool] | None = None,
):
    capability_check = supports_proactive or _supports_builtin_proactive
    candidates = [
        binding
        for binding in getattr(thread, "channel_bindings", ()) or ()
        if capability_check(str(getattr(binding, "channel", "") or ""))
        and (
            getattr(binding, "channel_user_id", "")
            or getattr(binding, "channel_conversation_id", "")
        )
    ]
    if not candidates:
        return None
    return max(
        candidates, key=lambda binding: float(getattr(binding, "last_active_at", 0.0) or 0.0)
    )


# LLM: 只在没有注入真实 DeliveryService 时使用内置默认，生产运行优先读取 registry 能力。
# 函数用途: 判断内置默认通道是否支持主动外呼。
def _supports_builtin_proactive(channel: str) -> bool:
    return str(channel or "").strip().lower() in PROACTIVE_PUSH_CHANNELS


# LLM: 只投影宿主领取参数，委派原 SessionTask ref 随生命周期片传递；不从文本推断或复制任务状态。
# 函数用途: 构造本片后台请求，保持执行线程、来源与稳定会话任务身份。
# LLM: 冻结宿主入站投递投影的独立副本，后续调用方改字典不能换话题；旧参数缺省None。
# 函数用途: 规范后台请求及该片的冻结运输字段。
def _run_request(kwargs: dict[str, Any]) -> BackgroundRunRequest:
    current = now(kwargs.get("now"))
    return BackgroundRunRequest(
        thread_id=str(kwargs.get("thread_id") or ""),
        task_id=str(kwargs.get("task_id") or ""),
        reason=str(kwargs.get("reason") or "scheduled_progress_report"),
        route_channel=str(kwargs.get("route_channel") or "internal"),
        route_target=str(kwargs.get("route_target") or ""),
        now=current,
        wake_signal=wake_signal_payload(kwargs.get("wake_signal")),
        host_session_task_id=str(kwargs.get("host_session_task_id") or ""),
        delivery_context=dict(kwargs['delivery_context']) if kwargs.get('delivery_context') is not None else None,
    )


# LLM: 后台执行使用精确持久任务作为输入回合编号；定时任务保留自己的 run ID，attempt 仍逐次独立。
#   生命周期续跑的携带记录读不全时，task_attributes 带结构化不完整事实（见 _active_turn_carry_records）。
#   原因通过typed触发对象独立携带，不能为工具预载把调度正文复制进task_attributes。
# 函数用途: 构造后台模型参数，按原任务恢复宿主发起人，让插话、归档和续跑共享真实身份。
def _run_params(
    thread_id: str,
    request: BackgroundRunRequest,
    agent: object | None = None,
    *,
    goal_context: GoalRuntimeContext | None = None,
    proactive_delivery_available: bool | None = None,
    thread: ConversationThread | None = None,
    history_seed: object | None = None,
) -> RunParams:
    from .background_context import tool_policy_request
    from .host_actor import background_host_actor

    config = getattr(agent, "config", None)
    conversation_store = getattr(agent, "conversation_store", None)
    resolved_goal_context = goal_context or (
        _goal_runtime_context(agent, conversation_store, request)
        if agent is not None and conversation_store is not None
        else GoalRuntimeContext()
    )
    # 定时唤醒与派活唤醒都能提供精确回合号；两者都为空时保持原来的 task_id 兜底。
    scheduler_run_id = _scheduler_run_id(request) or _session_task_run_id(request) or _session_message_run_id(request)
    task_attributes = _background_task_attributes(
        thread_id,
        request,
        agent,
        sampled_subagent_phase=resolved_goal_context.subagent_phase,
        thread=thread,
    )
    if resolved_goal_context.goal is not None and isinstance(task_attributes, dict):
        task_attributes["thread_goal_id"] = resolved_goal_context.goal.goal_id
    # 授权决策与首轮展示读同一份线程状态：thread_goal_id 表示 active goal，goal_subagent_phase 表示根任务已有子代理。
    subagent_phase = _background_subagent_phase(agent, request, resolved_goal_context)
    if subagent_phase in SUBAGENT_WORK_PHASES and isinstance(task_attributes, dict):
        task_attributes["goal_subagent_phase"] = subagent_phase
    effect_policy = ""
    scheduled = None
    if agent is not None and str(request.task_id or "").startswith("srun_"):
        from ..scheduler.execution import execution_run

        scheduled = execution_run(agent, request)
        if scheduled is not None and (
            scheduled.get("effect_policy") == "read_only" or scheduled.get("trigger") == "failure_investigation"
        ):
            effect_policy = "read_only"
    # absent: 只供展示的替身没有执行账，也就没有被强杀的上一步。
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    killed = repo.told_by_killed_step(request.task_id) if repo is not None and request.task_id else None
    carried_tool_calls = _active_turn_carry_records(
        task_attributes, _background_active_turn_tool_calls(request, resolved_goal_context, scheduled, killed),
    )
    _extend_background_slice_tool_budget(task_attributes, len(carried_tool_calls))
    return RunParams(
        save=False,
        source="background_main_agent",
        workspace_ref=_background_thread_workspace_ref(agent, thread),
        turn_trigger=_background_tool_preload_trigger(request),
        request_id=scheduler_run_id or request.task_id,
        run_id=scheduler_run_id or request.task_id or f"bg-main-{thread_id}",
        # A conversation thread identifies where this turn runs; it is not a
        # durable task.  Internal events without an exact task must stay
        # taskless, otherwise a tool such as ``wait`` can bind the thread id as
        # a new task and recursively create a progress-watch task.  Scheduled
        # jobs already carry their own structured run identity.
        task_id=request.task_id or scheduler_run_id,
        # 后台轮与前台轮必须携带同一份结构化会话任务引用。否则 FinalizationService
        # 不知道该关闭哪条 active task link，完成
        # 的任务会被定时 policy 反复叫醒。只在 request 有明确 task_id 时绑定，
        # 普通无任务后台消息不会被误升格成任务。
        task_attributes=task_attributes,
        host_channel_actor=(background_host_actor(agent, thread_id, request.task_id or _session_task_run_id(request))
                            if agent is not None and conversation_store is not None and (request.task_id or _session_task_run_id(request)) else None),
        allowed_tools=_background_run_allowed_tools(
            agent,
            config,
            replace(
                tool_policy_request(agent, request,
                    proactive_delivery_available=proactive_delivery_available),
                policy_snapshot=_background_policy_snapshot(
                    request,
                    resolved_goal_context.goal,
                    store=conversation_store,
                ),
                active_goal=resolved_goal_context.goal is not None,
                goal_subagent_phase=subagent_phase,
            ),
            effect_policy=effect_policy,
        ),
        write_boundary={"effect_policy": effect_policy} if effect_policy else None,
        root_user_prompt=(
            resolved_goal_context.task_objective
            if _is_active_turn_lifecycle_continuation(
                request,
                resolved_goal_context.task_objective,
            )
            else ""
        ),
        carried_archive_tool_calls=carried_tool_calls,
        # 与前台同源的会话历史：后台切片不再只带一份有界摘要指针。
        conversation_history_seed=history_seed,
        business_context=_business_context_from_wake(
            agent, thread_id, request, session_origin=resolved_goal_context.session_task_origin, origin_resolved=True,
            scheduled=scheduled, scheduled_resolved=True),
    )


def _business_context_from_wake(agent, thread_id: str, request: BackgroundRunRequest, *,
                                session_origin=None, origin_resolved=False,
                                scheduled=None, scheduled_resolved=False):
    from ..scheduler.execution import execution_run
    from ..scheduler.execution_policy import scheduled_business_context
    from .business_contracts import BusinessExecutionContext

    if not scheduled_resolved and agent is not None and str(getattr(request, 'task_id', '') or '').startswith('srun_'):
        scheduled = execution_run(agent, request)
    if scheduled is not None:
        return scheduled_business_context(agent, scheduled)
    session_task_id = _session_task_id_from_wake(request)
    if agent is None:
        return None
    if not session_task_id:
        from .execution_threads import lifecycle_session_task_origin

        origin = session_origin if origin_resolved else lifecycle_session_task_origin(
            agent.conversation_store, thread_id, request.task_id, request.wake_signal, reason=request.reason)
        session_task_id = origin[0].task_id if origin is not None else ""
    if not session_task_id:
        return None
    task = (session_origin[0] if session_origin is not None
            else agent.conversation_store.session_tasks.load(session_task_id))
    if task is None or "business_context" not in task.metadata:
        return None
    context = BusinessExecutionContext.from_dict(task.metadata["business_context"])
    thread = agent.conversation_store.threads.require(thread_id)
    if (task.target_thread_id != thread_id or task.task_id != context.task_id
            or context.owner_id != str(agent.home_paths.owner_id) or thread.owner_id != context.owner_id
            or task.status in {"cancelled", "failed"}):
        raise ValueError("business wake context identity mismatch")
    return context


# LLM: Only child lifecycle events continue the originating active turn. Restore rows by the
# child envelope's conversation request id; the durable task id is only a legacy fallback.
#   原回合的工具事实分两处：前台 Gateway 轮写在 owner 根自己的索引（owner 由任务 run_workspace.json 的结构化
#   owner_home 给出，且任务根必须位于其内），唤醒片写在任务 work 索引。两处都按精确 conversation_request_id 流式
#   过滤；owner 索引的记录已随前台轮写进会话历史，只标记为运行时状态（去重、已执行工具、工具轮数），不进本片工具账。
#   读不到的来源不再当成空历史：结果的 unreadable_sources 如实列出，由 _active_turn_carry_records 写成不完整事实。
#   返回值是 memory_archive.compact_tool_output_refs.CarriedToolCallRead。
# 函数用途: 为子代理完成后的主代理工作片恢复原用户回合的工具调用、去重键和执行轨迹，并报告是否读全。
def _background_active_turn_tool_calls(
    request: BackgroundRunRequest,
    context: GoalRuntimeContext,
    scheduled: dict | None = None,
    killed: dict | None = None,
) -> object:
    from ..memory_archive.compact_tool_output_refs import CarriedToolCallRead

    if killed:
        # 上一步被强杀：不管由哪条唤醒接着做，它做过的都要让这一步看到；核对时有、现在读不到的，如实记为没读全。
        own, before = _background_active_turn_tool_calls(request, context, scheduled), killed_step_carry(killed)
        known = {row["operation_id"] for row in before.records if "operation_id" in row}
        lost = [{"source": "killed_step", "error_type": "records_missing"}] if set(killed["operations"]) - known else []
        return CarriedToolCallRead([*before.records, *(row for row in own.records if row.get("operation_id") not in known)],
                                   unreadable_sources=(*before.unreadable_sources, *own.unreadable_sources, *lost))
    # 被重启打断、由同一唤醒再次领取的定时轮次：上一次已经做过的工具同样交给模型，它才不会再做一遍。
    resumed = (scheduled is not None and request.reason == "scheduled_job_due" and scheduled["claim_epoch"] > 1)
    if not resumed and not _is_active_turn_lifecycle_continuation(request, context.task_objective):
        return CarriedToolCallRead()
    task_id = str(request.task_id or "").strip()
    task_path = str(context.task_path or "").strip()
    if not task_id or not task_path:
        return CarriedToolCallRead()
    task_root = Path(task_path).expanduser().resolve(strict=False)
    try:
        active_turn_request_ids = (task_id,) if resumed else _background_active_turn_request_ids(request)
        if not active_turn_request_ids:
            return _legacy_task_carry(task_root, task_id)
        return _request_scoped_carry(task_root, active_turn_request_ids)
    except (RuntimeError, ValueError) as exc:
        return CarriedToolCallRead(unreadable_sources=({"source": "active_turn_carry", "error_type": type(exc).__name__},))


# LLM: 只取这一步的执行（含上下文满了换过的、被强杀后接着做的）；目标可能已经走了上千次调用，更早做完的步骤在会话历史里，
#   一起交下去会把真正没说清的几次挤出有界的交接。运行编号可能是建任务前那次提问的，所以只按任务和执行认。
# 函数用途: 读被强杀的一步做过的工具；核对执行账和告诉下一步用的是同一份。
def killed_step_carry(told: dict) -> object:
    from ..memory_archive.compact_tool_output_refs import (
        CarriedToolCallRead,
        carried_tool_call_records,
    )

    try:
        rows = carried_tool_call_records(Path(told["root"]).expanduser().resolve(strict=False) / "work", {"task_id": told["task"]})
    except (OSError, RuntimeError, ValueError) as exc:
        return CarriedToolCallRead(unreadable_sources=({"source": "task_index", "error_type": type(exc).__name__},))
    return CarriedToolCallRead([row for row in rows if row["attempt_id"] in told["attempts"]])


# LLM: 旧唤醒没有请求编号时只按 task_id 读任务索引；读不到记为 task_index 不完整，不再静默返回空。
# 函数用途: 读取旧式唤醒的任务工具索引，并如实报告能否读全。
def _legacy_task_carry(task_root: Path, task_id: str) -> object:
    from ..memory_archive.compact_tool_output_refs import (
        CarriedToolCallRead,
        carried_tool_call_records,
    )

    try:
        return CarriedToolCallRead(carried_tool_call_records(task_root / "work", {"run_id": task_id, "task_id": task_id}))
    except OSError as exc:
        return CarriedToolCallRead(unreadable_sources=({"source": "task_index", "error_type": type(exc).__name__},))


# LLM: owner 根只取任务 run_workspace.json 的 owner_home 且必须包含任务根；身份文件存在却给不出这样的 owner 时，
#   前台轮记录的位置未知，记为 owner_index 不完整。两处索引各自读取，一处失败不影响另一处。只读。
# 函数用途: 按精确请求编号读取 owner 根与任务两处工具索引，并汇总读不到的来源。
def _request_scoped_carry(task_root: Path, request_ids: list[str]) -> object:
    from ..memory_archive.compact_tool_output_refs import (
        CarriedIndexSource,
        carried_tool_call_records_for_requests,
    )
    from ..user_space.run_workspace import run_workspace_owner_home

    owner_home = run_workspace_owner_home(task_root)
    owner = [CarriedIndexSource(owner_home, "owner_index", runtime_only=True)] if owner_home is not None else []
    read = carried_tool_call_records_for_requests([*owner, CarriedIndexSource(task_root / "work", "task_index")], request_ids)
    if owner_home is None and (task_root / "work" / "run_workspace.json").exists():
        unusable = {"source": "owner_index", "error_type": "run_workspace_identity_unusable"}
        return replace(read, unreadable_sources=(unusable, *read.unreadable_sources))
    return read


# LLM: 携带记录读不全时，把读不到的来源写进本片 task_attributes 的结构化不完整事实
#   （CONVERSATION_ACTIVE_TURN_CARRY_INCOMPLETE_ATTR），一次性编排去重据此 fail-closed；读全时不写这个键。
# 函数用途: 把携带读取结果拆成可放进 RunParams 的记录列表，并如实留下“没读全”的事实。
def _active_turn_carry_records(task_attributes: object, carry: object) -> list[dict[str, object]]:
    from .authority import CONVERSATION_ACTIVE_TURN_CARRY_INCOMPLETE_ATTR

    unreadable = tuple(getattr(carry, "unreadable_sources", ()) or ())
    if unreadable and isinstance(task_attributes, dict):
        task_attributes[CONVERSATION_ACTIVE_TURN_CARRY_INCOMPLETE_ATTR] = [dict(item) for item in unreadable]
    return list(getattr(carry, "records", ()) or ())


# LLM: A durable task id and an originating conversation turn id are distinct. Child wake
# metadata owns the latter; batched wakes may name several exact turns and must never infer
# one from the task id or completion prose.
# 函数用途: 从子代理完成信封中读取本轮工具历史所属的普通用户请求编号，供后台续接精确恢复。
def _background_active_turn_request_ids(
    request: BackgroundRunRequest,
) -> tuple[str, ...]:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    envelopes: list[dict[str, object]] = [metadata]
    events = metadata.get("events")
    for event in events if isinstance(events, list) else ():
        if not isinstance(event, dict):
            continue
        event_metadata = event.get("metadata")
        if isinstance(event_metadata, dict):
            envelopes.append(event_metadata)
    values = [
        str(envelope.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip() for envelope in envelopes
    ]
    return tuple(dict.fromkeys(value for value in values if value))


# LLM: One background turn may sample a coalesced mailbox slice. These ids are
# delivery/finalization authority and must come only from the typed wake envelope;
# the primary id is retained even if older records lack the explicit batch list.
# 函数用途: 读取当前后台轮已经纳入提示的精确唤醒编号，供事件去重和任务收口使用。
def _background_wake_signal_ids(wake: object) -> tuple[str, ...]:
    row = wake if isinstance(wake, dict) else {}
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    raw_batch = metadata.get("batched_wake_signal_ids")
    values = raw_batch if isinstance(raw_batch, list) else []
    primary = str(row.get("wake_signal_id") or "").strip()
    selected = [str(item).strip() for item in values if str(item).strip()]
    if primary and primary not in selected:
        selected.insert(0, primary)
    return tuple(dict.fromkeys(selected))


# LLM: Capture every same-root lifecycle envelope that predates this sampling
# boundary. Items omitted from the active batch remain durable for a later full
# turn and must not be consumed by the slim mid-turn event injection path.
# 函数用途: 冻结后台轮开始时已经排队的同任务生命周期信封编号。
def _background_lifecycle_wake_snapshot_ids(
    agent: object | None,
    task_id: str,
) -> tuple[str, ...]:
    store = getattr(agent, "conversation_store", None)
    selected = str(task_id or "").strip()
    if store is None or not selected:
        return ()
    try:
        loader = getattr(getattr(store, 'wakes', None), 'pending_report', None)
        if callable(loader):
            signals, load_errors = loader(limit=0)
            if load_errors:
                return ()
        else:
            signals = store.wakes.pending(limit=0)
    except Exception:
        return ()
    return tuple(
        str(signal.wake_signal_id)
        for signal in signals
        if str(getattr(signal, "root_task_id", "") or "").strip() == selected
        and str(getattr(signal, "reason", "") or "").strip().lower()
        in SUBAGENT_LIFECYCLE_WAKE_REASONS
        and str(getattr(signal, "wake_signal_id", "") or "").strip()
    )


# LLM: 只取真实唤醒的编号和原因，既不复制metadata也不改变权限；background_wake不匹配生命周期/派活渲染分支。
#   生命周期和输入恢复仍由_background_model_inputs核验任务正文后决定触发类型，缺正文时不能补造类型。
# 函数用途: 让工具策略得到后台唤醒原因，同时保留普通后台轮原有提示与推荐行为。
def _background_tool_preload_trigger(request: BackgroundRunRequest) -> object | None:
    from ..agent_core.runtime.turn_trigger import TurnTrigger

    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    wake_id = str(wake.get("wake_signal_id") or "").strip()
    reason = str(request.reason or wake.get("reason") or "").strip().lower()
    if not wake_id or reason in SUBAGENT_LIFECYCLE_WAKE_REASONS or reason == "task_input_resolved":
        return None
    return TurnTrigger(
        kind="background_wake",
        reason=reason,
        wake_signal_id=wake_id,
    )


# LLM: Background wake identity has one authoritative projection into per-turn
# attributes. Keep generic scheduler ids singular; lifecycle mail additionally
# carries the active batch and pre-sampling queue fence used by closeout/safe points.
#   工具预载仅投影非空的显式工具字段，禁止把唤醒metadata/调度正文复制进DecisionBinding；原因由RunParams独立携带。
# 函数用途: 把当前后台唤醒及其生命周期邮箱快照写入运行参数。
def _apply_background_wake_attributes(
    attributes: dict[str, object],
    request: BackgroundRunRequest,
    agent: object | None,
) -> None:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    task_id = str(request.task_id or "").strip()
    lifecycle_reason = str(request.reason or "").strip().lower()
    wake_signal_id = str(wake.get("wake_signal_id") or "").strip()
    if not wake_signal_id:
        return
    attributes["background_wake_signal_id"] = wake_signal_id
    wake_tools_only: dict[str, object] = {
        key: wake[key]
        for key in ("tool_names", "required_tools", "tool_name")
        if wake.get(key)
    }
    from .background_tool_policy import credential_wake_preload_tools, tool_names

    cred_preload = credential_wake_preload_tools(wake, reason=lifecycle_reason)
    if cred_preload:
        wake_tools_only["tool_names"] = list(
            dict.fromkeys([*tool_names(wake_tools_only.get("tool_names")), *cred_preload])
        )
    if wake_tools_only:
        attributes["background_wake_signal"] = wake_tools_only
    if not task_id or lifecycle_reason not in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return
    attributes[CONVERSATION_BACKGROUND_WAKE_SIGNAL_IDS_ATTR] = list(
        _background_wake_signal_ids(wake)
    )
    attributes[CONVERSATION_BACKGROUND_WAKE_SNAPSHOT_IDS_ATTR] = list(
        _background_lifecycle_wake_snapshot_ids(agent, task_id)
    )


# LLM: 会话间派活唤醒在 metadata 里带 session_task_id（由 create_session_task 的 raise_signal 写入）。
#   只读结构化字段，不看正文、不看 reason 字符串；非派活唤醒返回空串。
# 函数用途: 从唤醒信封取本次派活的任务编号。
def _session_task_id_from_wake(request: BackgroundRunRequest) -> str:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    return str(metadata.get("session_task_id") or "").strip()


# LLM: background_max_tool_rounds is a per-slice allowance. Carried calls count as the
# reconstructed baseline, so extend the absolute limit by the same count to preserve the
# configured number of fresh rounds without resetting same-turn history.
# 函数用途: 恢复旧工具历史后，把后台工作片的新增轮数额度保持为原配置值。
def _extend_background_slice_tool_budget(
    attributes: dict[str, object] | None,
    carried_count: int,
) -> None:
    if not isinstance(attributes, dict) or carried_count <= 0:
        return
    try:
        current = int(attributes.get("max_tool_rounds") or 0)
    except (TypeError, ValueError):
        return
    if current > 0:
        attributes["max_tool_rounds"] = current + carried_count


def _scheduler_run_id(request: BackgroundRunRequest) -> str:
    if str(request.reason or "").strip().lower() != "scheduled_job_due":
        return ""
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    return str(metadata.get("scheduler_run_id") or "").strip()


# LLM: 派活唤醒必须像定时唤醒一样自带精确回合号，否则本片 request_id/run_id/task_id 全为空串：
#   正文注入的 `if entries and turn_id` 会短路（正文永不认领、永不确认），收尾的
#   `_close_out_session_task_turn` 也会因空 turn_id 直接返回——目标空闲时既不接单也不回报。
#   委派续片优先取 canonical 线程已校验的 host_session_task_id，其余仅取原唤醒信封，不从正文推断。
# 函数用途: 让委派孩子生命周期片和原派活片持续引用同一接单回合。
def _session_task_run_id(request: BackgroundRunRequest) -> str:
    if request.host_session_task_id:
        return request.host_session_task_id
    if str(request.reason or "").strip().lower() != "session_task":
        return ""
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    return str(metadata.get("session_task_id") or "").strip()


# LLM: 会话消息唤醒和派活一样没有 request_id/task_id/run_id，若不补一个真实回合号，
#   注入层的 `if entries and turn_id` 会短路——消息只作为后台上下文显示给模型，
#   **不认领、不确认**，回执一直 pending，到目标下一轮前台回合又被认领注入一遍（同一消息处理两次）。
#   这里只读唤醒信封自带的**结构化身份**（wake_signal_id，宿主为每次投递生成、天然唯一），
#   不解析正文、不伪造 task_id、不猜会话任务号。
# 函数用途: 从会话消息唤醒信封读出这一片的回合号。
def _session_message_run_id(request: BackgroundRunRequest) -> str:
    if str(request.reason or "").strip().lower() != SESSION_MESSAGE_WAKE_REASON:
        return ""
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    return str(wake.get("wake_signal_id") or "").strip()


# LLM: 合并唤醒快照与目标Goal的插件零工具标记，防止插件目标线程在暂停或被其它后台唤醒时绕过零工具边界。
# 函数用途: 生成包含关联Goal工具限制的后台策略快照。
def _background_policy_snapshot(
    request: BackgroundRunRequest,
    goal: object | None,
    *,
    store: object | None = None,
) -> dict[str, Any]:
    snapshot = dict(policy_snapshot_from_request(request))
    goal_meta = getattr(goal, "metadata", None) if goal is not None else None
    if isinstance(goal_meta, dict) and (goal_meta.get("plugin_origin") or goal_meta.get("tool_policy") == "none"):
        snapshot.setdefault("tool_policy", "none")
        return snapshot
    if goal is None and _has_plugin_zero_tool_goal(store, str(request.thread_id or "").strip(), "", str(request.task_id or "").strip()):
        snapshot.setdefault("tool_policy", "none")
    return snapshot


# LLM: 后台续跑白名单 = 策略决策的核心目录 + （decision.extension_tools=inherit 时）注册表当前的插件/普通 MCP
#   代理工具名。扩展名来自 ToolRegistry.extension_tool_names 的结构化类型事实，不按名称前缀猜；显式配置或任务
#   白名单（extension_tools=none）不并入。真实断链：子代理生命周期唤醒后的 attempt 只拿到 17 个核心工具，模型继续
#   调用前台刚用过的插件工具被判 TOOL_UNAVAILABLE 三次后整轮中断（2026-09-24 combo4 run3）。
# 函数用途: 算出这次后台模型轮能看见、能调用的工具名单；定时任务返回 None 表示完整目录。
def _background_run_allowed_tools(
    agent: object | None,
    config: object | None,
    request: BackgroundToolPolicyRequest,
    *,
    effect_policy: str = "",
) -> list[str] | None:
    decision = background_tool_policy_decision(config, request=request)
    if decision.profile == "plugin_goal_zero_tools":
        return []
    if effect_policy == "read_only":
        # 冻结当前有声明的工具。混合工具按参数裁决，写操作只能提出审批请求。
        registry = getattr(agent, "tools", None)
        snapshot = getattr(registry, "runtime_snapshot", None)
        return [runtime.model_spec.name for runtime in snapshot().runtimes] if callable(snapshot) else []
    # A durable user schedule is a fresh turn of the same owner agent, not the
    # internal wait/progress lane.  通道运行时 follows the same full-agent-turn
    # model; registry owner policy still removes disabled tools fail-closed.
    if str(request.reason or "").strip().lower() in {"scheduled_job_due", USER_INPUT_YIELD_WAKE_REASON}:
        # 让出续跑接着同一定时执行，工具目录与原定时片相同（S11）。
        return None
    tools = list(decision.allowed_tools)
    if decision.extension_tools == EXTENSION_TOOLS_INHERIT:
        tools.extend(name for name in _registry_extension_tool_names(agent) if name not in tools)
    return tools


# LLM: 子代理阶段只读子代理运行索引的结构化记录；Goal 上下文已采样时沿用同一份不重读，读失败返回未知阶段不抛出。
#   无任务的后台片没有根任务，不推断子代理状态。
# 函数用途: 为每个带任务的后台唤醒给出根任务的子代理阶段，供工具目录按线程状态而非唤醒原因组成。
def _background_subagent_phase(
    agent: object | None,
    request: BackgroundRunRequest,
    goal_context: GoalRuntimeContext,
) -> str:
    if goal_context.subagent_phase:
        return goal_context.subagent_phase
    task_id = str(request.task_id or "").strip()
    if agent is None or not task_id:
        return ""
    phase, _state_error = _goal_subagent_phase(agent, task_id)
    return phase


# LLM: 只在工具总开关开启且注册表提供 extension_tool_names 时读取；读取会触发一次与新运行相同的连接准备，
#   必须在本次 run 冻结快照之前调用。异常按"暂无扩展目录"退回核心目录并记录异常类型，不抛给后台调度；
#   运行自身的 prepare 会再试并在快照里留下不可用事实。
# 函数用途: 从当前 owner 的工具注册表取插件/MCP 工具名，供后台白名单并入。
def _registry_extension_tool_names(agent: object | None) -> list[str]:
    config = getattr(agent, "config", None)
    if config is not None and not getattr(config, "enable_tools", True):
        return []
    names = getattr(getattr(agent, "tools", None), "extension_tool_names", None)
    if not callable(names):
        return []
    try:
        return [str(name) for name in names()]
    except Exception as exc:  # noqa: BLE001 扩展目录同步失败不能拖垮后台续跑；运行自身 prepare 会再试
        logging.getLogger("agent.conversation.runtime").warning(
            "后台续跑扩展工具目录暂不可读：%s", type(exc).__name__
        )
        return []


# LLM: Every durable wake keeps the original task identity and typed mode facts;
# child lifecycle turns also freeze the pre-sampling tree phase so a stale
# partial-progress turn cannot close a tree that settled while sampling.
# 函数用途: 为后台续跑构造任务身份和子代理阶段快照，保留工作区和事件的原任务身份。
def _background_task_attributes(
    thread_id: str,
    request: BackgroundRunRequest,
    agent: object | None,
    *,
    sampled_subagent_phase: str = "",
    thread: ConversationThread | None = None,
) -> dict[str, object] | None:
    # 原session_message键仅定位主sender本轮结果，消费与权限仍读canonical guidance及原claim。
    attributes: dict[str, object] = {}
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    scheduler_run_id = str(metadata.get("scheduler_run_id") or "").strip()
    # 派活唤醒同样自带精确回合号；本片也必须带上自己的会话身份，thread 邮箱才查得到正文。
    session_task_run_id = _session_task_run_id(request)
    # 会话消息唤醒和派活一样要带上本片的会话身份，否则 thread 邮箱查不到目标队列里那条消息：
    #   消息既不认领也不确认，回执一直 pending，到目标下一轮前台回合又被注入一遍（同一消息处理两次）。
    session_message_run_id = _session_message_run_id(request)
    task_id = str(request.task_id or "").strip()
    lifecycle_reason = str(request.reason or "").strip().lower()
    _apply_internal_background_tool_budget(attributes, request, agent)
    if thread_id and (task_id or scheduler_run_id or session_task_run_id or session_message_run_id):
        attributes["conversation_thread_id"] = str(thread_id).strip()
    _apply_background_wake_attributes(attributes, request, agent)
    if lifecycle_reason == "session_message":
        from .session_messaging import SESSION_MESSAGE_KEY_FIELD

        attributes["host_session_message_key"] = str(metadata.get(SESSION_MESSAGE_KEY_FIELD) or "")
    # 会话间派活：本回合由哪条任务触发，只从唤醒信封的结构化 metadata 取；链深守卫据此回溯上级任务。
    session_task_id = _session_task_id_from_wake(request)
    if session_task_id:
        attributes[CONVERSATION_SESSION_TASK_ID_ATTR] = session_task_id
    if task_id:
        # 过程和 final 由 background_delivery 提交，save=False 仅避免重复写回复；
        # 本片仍归属原线程，执行期间的 Compact 必须推进同一 canonical 代次。
        attributes[CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR] = True
        active_turn_request_ids = _background_active_turn_request_ids(request)
        attributes.update(
            {
                "conversation_task_id": task_id,
                # A durable background turn is another execution of this exact
                # task, not a new lineage. Descendants and audit ledgers must
                # keep the original task id across wakeups.
                CONVERSATION_REQUEST_ID_ATTR: (
                    active_turn_request_ids[0] if active_turn_request_ids else task_id
                ),
                # The scheduler acquired the thread claim before constructing
                # these params, so this background turn is the current task's
                # live executor rather than a competing executor.  Keep that
                # ownership as typed, per-turn state; the normal execution
                # blocker still rejects every other turn that lacks this flag.
                CONVERSATION_TASK_TURN_ACTIVE_ATTR: True,
            }
        )
        if agent is not None and lifecycle_reason in SUBAGENT_LIFECYCLE_WAKE_REASONS:
            attributes[CONVERSATION_BACKGROUND_SUBAGENT_PHASE_ATTR] = (
                _sampled_or_current_subagent_phase(agent, task_id, sampled_subagent_phase)
            )
        _apply_background_task_link_attributes(
            attributes,
            agent=agent,
            thread_id=str(thread_id or "").strip(),
            task_id=task_id,
        )
        if str(request.reason or "").strip().lower() == "thread_goal_continue":
            goal_id = str(metadata.get("goal_id") or "").strip()
            if goal_id:
                attributes["thread_goal_id"] = goal_id
    if scheduler_run_id:
        attributes.update(
            {
                "scheduler_job_id": str(metadata.get("scheduler_job_id") or "").strip(),
                "scheduler_run_id": scheduler_run_id,
                "scheduler_trigger": str(metadata.get("scheduler_trigger") or "").strip(),
            }
        )
        skill_refs = metadata.get("scheduler_skill_refs")
        if isinstance(skill_refs, list) and skill_refs:
            attributes["skill_snapshot_refs"] = skill_refs
    _apply_background_thread_workspace_attributes(attributes, thread=thread, agent=agent)
    return attributes or None


def _background_thread_workspace_ref(agent, thread):
    """只冻结原领取线程明示并通过宿主核验的执行目录，供当前模型和 claim 共用。"""
    if agent is None or not getattr(thread, "cwd", ""):
        return None
    from ..tooling.registry_workspace import freeze_workspace_ref
    from ..user_space.owner_access import is_local_admin_owner
    from .claim_execution_binding import current_claim_execution
    from .workspace_context import validated_main_workspace_roots

    claim = current_claim_execution()
    if claim is None or claim.thread_id != getattr(thread, "thread_id", None):
        return None
    roots = list(dict.fromkeys((thread.cwd, *(getattr(thread, "runtime_workspace_roots", ()) or ()))))
    mode = str(getattr(getattr(agent, "config", None), "access_mode", "")).lower().replace("_", "-")
    valid = validated_main_workspace_roots(agent, roots, allow_home_ancestor=(
        mode == "full-access" and is_local_admin_owner(getattr(agent, "home_paths", None))))
    if valid != roots:
        return None
    reference = freeze_workspace_ref(thread.cwd, roots=valid)
    if reference is None or [str(root) for root in reference.roots] != roots:
        return None
    return reference


# LLM: 后台与前台共享可信 thread cwd，未指定时使用 canonical owner home；run_workspace 只是归档身份。
# 显式外部 cwd 仍由既有 Tool Gateway owner/Full Access 门裁决，本入口不从 task path 扩展权限。
# 函数用途: 后台唤醒后保持用户实际工作位置，不再把内部运行记录目录当成相对路径起点。
def _apply_background_thread_workspace_attributes(
    attributes: dict[str, object],
    *,
    thread: ConversationThread | None,
    agent: object | None,
) -> None:
    if not str(attributes.get("conversation_thread_id") or "").strip():
        return
    cwd = str(getattr(thread, "cwd", "") or "").strip()
    attributes[CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR] = bool(
        cwd or getattr(thread, "runtime_workspace_roots", ()))
    if not cwd and agent is not None and getattr(agent, "root", None) is not None:
        from ..user_space.runtime_paths import runtime_owner_root

        cwd = str(runtime_owner_root(agent).expanduser().resolve(strict=False))
    if not cwd:
        return
    roots: list[str] = []
    for value in (cwd, *(getattr(thread, "runtime_workspace_roots", ()) or ())):
        text = str(value or "").strip()
        if text and text not in roots:
            roots.append(text)
    attributes[CONVERSATION_EXECUTION_CWD_ATTR] = cwd
    attributes[CONVERSATION_RUNTIME_WORKSPACE_ROOTS_ATTR] = roots


# LLM: sampled phase 存在时必须原样复用；只有没有上层快照的直接调用才允许读取当前树。
# 函数用途: 为后台运行参数选择本轮冻结的子代理阶段，并兼容无快照调用方。
def _sampled_or_current_subagent_phase(
    agent: object,
    task_id: str,
    sampled_subagent_phase: str,
) -> str:
    phase = str(sampled_subagent_phase or "").strip()
    if phase:
        return phase
    phase, _state_error = _goal_subagent_phase(agent, task_id)
    return phase


# LLM: exact task link 只恢复运行归档、标题和结构化工作属性，不能授予权限或选择用户文件的执行 cwd。
# 函数用途: 让后台唤醒继续使用原任务记录，用户工作位置由独立的 thread/home 入口处理。
def _apply_background_task_link_attributes(
    attributes: dict[str, object],
    *,
    agent: object | None,
    thread_id: str,
    task_id: str,
) -> None:
    link = _background_conversation_task_link(agent, thread_id, task_id)
    if link is None:
        return
    goal = str(getattr(link, "goal", "") or "").strip()
    work_name = str(getattr(link, "work_name", "") or "").strip()
    if work_name:
        attributes["task_title"] = work_name
    elif goal:
        attributes["task_title"] = goal
    task_path = str(getattr(link, "task_path", "") or "").strip()
    if task_path:
        root = Path(task_path).expanduser().resolve(strict=False)
        if root.exists():
            # 这些路径只供内部归档和运行恢复使用，不作为用户工具的 cwd 或权限根。
            attributes["run_workspace"] = {
                "task_root": str(root),
                "output_dir": str(root / "output"),
                "work_dir": str(root / "work"),
            }
    for field, attr_name in (
        ("work_kind", "conversation_work_kind"),
        ("work_name", "conversation_work_name"),
        ("duration_seconds", "conversation_work_duration_seconds"),
        ("cancellation_scope", "conversation_cancellation_scope"),
    ):
        value = getattr(link, field, None)
        if value not in {None, ""}:
            attributes[attr_name] = value


# LLM: 写进 attributes["max_tool_rounds"] 的是“每片新增额度”，_run_params 随后由 _extend_background_slice_tool_budget
#   按携带条数平移。background_max_tool_rounds 写 0 时回落全局 AgentConfig.max_tool_rounds：正数 M 同样写成片上限
#   （新增额度就是 M）；0（不限制）、留空（宿主缺省 5000）或非法值不写，_effective_max_tool_rounds 的原有口径不变。
#   外部消息与到点计划任务不套本预算。改语义要同步 test_background_active_turn_carry 的预算矩阵和 runtime_guard_config.yaml 注释。
# 函数用途: 给内部后台唤醒片写工具轮上限和执行批大小；只改传入的 attributes 字典，不读写文件。
def _apply_internal_background_tool_budget(
    attributes: dict[str, object],
    request: BackgroundRunRequest,
    agent: object | None,
) -> None:
    """Bound one internal wake slice with the existing typed tool-loop limits."""
    if agent is None:
        return
    reason = str(request.reason or "").strip().lower()
    if reason in {"incoming_channel_message", "scheduled_job_due"}:
        return
    policy = getattr(agent, "runtime_guard_policy", None)
    rounds = runtime_guard_int(
        "background_max_tool_rounds",
        32,
        policy=policy,
    )
    calls = runtime_guard_int(
        "background_max_tool_calls_per_round",
        4,
        policy=policy,
    )
    if rounds <= 0:
        try:
            rounds = int(getattr(getattr(agent, "config", None), "max_tool_rounds", None) or 0)
        except (TypeError, ValueError):
            rounds = 0
    if rounds > 0:
        attributes["max_tool_rounds"] = rounds
    if calls > 0:
        attributes["max_tool_calls_per_round"] = calls


def _background_conversation_task_link(agent: object | None, thread_id: str, task_id: str):
    store = getattr(agent, "conversation_store", None) if agent is not None else None
    if store is None or not thread_id or not task_id:
        return None
    try:
        link, error = store.tasks.link_report(thread_id, task_id)
    except Exception:
        return None
    return link if error is None else None


def ledger_open_progress_item_count(agent: object | None, task_id: str) -> int:
    """Return unfinished work from the one durable task-progress ledger.

    ``items`` and ``coverage.targets`` are two projections of the same plan.
    Earlier code counted only coverage, so item-only plans silently lost their
    continuation wake after children reached terminal states.
    """
    if agent is None or not str(task_id or "").strip():
        return 0
    try:
        from ..agent_core.runtime.owner_roots import runtime_owner_root
        from ..task_progress import read_task_progress

        progress = read_task_progress(runtime_owner_root(agent), str(task_id).strip())
        item_counts = progress.get("counts") if isinstance(progress, dict) else None
        open_items = 0
        if isinstance(item_counts, dict):
            open_items = sum(
                max(0, int(item_counts.get(status) or 0))
                for status in ("pending", "in_progress", "blocked", "unknown")
            )
        coverage = progress.get("coverage") if isinstance(progress, dict) else None
        counts = coverage.get("counts") if isinstance(coverage, dict) else None
        open_targets = (
            max(0, int(counts.get("targets_incomplete") or 0)) if isinstance(counts, dict) else 0
        )
        return max(open_items, open_targets)
    except Exception:
        return 0


# Conversation runtime scheduler
import errno
import logging
import threading

from ..settings.defaults import default_config_int
from .models import ProgressPolicy

# 后台 claim 心跳是 daemon 线程，其异常必须结构化落日志而非裸崩 stderr 杀线程。
_HEARTBEAT_LOGGER = logging.getLogger("agent.conversation.background_claim_heartbeat")

# 任务续跑 wake 冷却(秒):距上次落 wake 不足此值时不再重复催促——子代理正在跑/
# 主代理 turn 还在推进的窗口内,重复拉起只有模型调用成本没有新信息(真机 celery
# 46 分钟 18 次 task_ledger_resume)。死停最长 cooldown 内被发现(H 批前是 6h)。
_TASK_RESUME_COOLDOWN_SECONDS = 900
# 五分钟只查未结任务和字条。历史关联只在启动和每日自愈时分页读取。
# 热层每 tick 只消费 wake_queue 到期字条(索引查询)。长期助手 分频同款。
_WAKE_RECONCILE_INTERVAL_SECONDS = 300.0
_WAKE_RECONCILE_RETRY_REASONS = frozenset({"source_changed", "task_lock_busy", "runtime_db_busy"})
_WAKE_RECONCILE_PARTIAL_REASONS = _WAKE_RECONCILE_RETRY_REASONS | {"source_unreadable"}
# R1-03 孤儿 attempt 回收频率：tick ~2min 一次，回收 5min 一趟
_ORPHAN_RECLAIM_INTERVAL_SECONDS = 300
# Gateway 规划拍在单线程守护执行器上发现，完整发现后才在规划线程分片应用。
_WAKE_RECONCILE_DISCOVERY_EXECUTOR = None
_WAKE_RECONCILE_DISCOVERY_LOCK = threading.Lock()


# 函数用途: 取（或建）唤醒对账发现段专用的单线程守护执行器；不登记退出等待，卡住不拖停机。
def _wake_reconcile_discovery_executor():
    global _WAKE_RECONCILE_DISCOVERY_EXECUTOR
    with _WAKE_RECONCILE_DISCOVERY_LOCK:
        if _WAKE_RECONCILE_DISCOVERY_EXECUTOR is None:
            from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

            _WAKE_RECONCILE_DISCOVERY_EXECUTOR = DurableDaemonThreadPoolExecutor(
                max_workers=1, thread_name_prefix="wake-reconcile-discovery",
                idle_timeout_seconds=60.0)
        return _WAKE_RECONCILE_DISCOVERY_EXECUTOR


def _with_one_set_of_connections(work, args: tuple = ()):
    with sqlite_connection_scope(True):
        return work(*args)


# 函数用途: 把一片维护工作交给上面那条线程。这一片里反复读写同一个人的库只开一次，做完就关，不给冷用户留连接。
def submit_maintenance_slice(work, args: tuple = ()):
    return _wake_reconcile_discovery_executor().submit(partial(_with_one_set_of_connections, work, args))


# 冷观察索引沿原迁移事务补齐；规划拍至多投递一个维护片，不在读路径拿重建锁。
_OBSERVATION_PLANNING_REPAIR_SLOT = threading.BoundedSemaphore(1)


def _repair_observation_planning_page(observations, after) -> None:
    from .observation_index import ObservationIndexIncomplete

    try:
        observations.planning_pending_page(limit=1, after=after)
    except ObservationIndexIncomplete:
        return  # 部分覆盖时，原事务已提交已经核对的进度。


def _submit_observation_planning_repair(scheduler, after) -> None:
    future = getattr(scheduler, "_gateway_observation_repair_future", None)
    if future is not None:
        if not future.done():
            return
        scheduler._gateway_observation_repair_future = None
        try:
            job_result(future)
        except Exception:
            _HEARTBEAT_LOGGER.warning("observation planning repair failed", exc_info=True)
        return  # 下一拍再竞争维护工位。
    slot = _OBSERVATION_PLANNING_REPAIR_SLOT
    if not slot.acquire(blocking=False):
        return
    try:
        future = submit_maintenance_slice(_repair_observation_planning_page, (scheduler.store.observations, after))
    except Exception:
        slot.release()
        _HEARTBEAT_LOGGER.warning("observation planning repair submit failed", exc_info=True)
        return
    scheduler._gateway_observation_repair_future = future
    future.add_done_callback(lambda _: slot.release())


# SQLite 结算和关闭可能跨越整拍。整个进程最多向原维护执行器投递一个孤儿回收片。
_ORPHAN_RECLAIM_SLOT = threading.BoundedSemaphore(1)


def submit_round_maintenance(callback):
    """轮次退出核验和孤儿收尾共用原有单工位，满载不在队列里积压。"""
    if not _ORPHAN_RECLAIM_SLOT.acquire(blocking=False):
        return None
    try:
        future = _wake_reconcile_discovery_executor().submit(callback)
    except BaseException:
        _ORPHAN_RECLAIM_SLOT.release()
        raise
    future.add_done_callback(lambda _: _ORPHAN_RECLAIM_SLOT.release())
    return future


@dataclass(frozen=True)
class _OrphanReclaimSweep:
    now: float
    after: str | None = ""
    pending: tuple[str, ...] = ()
    # 子代理残留段游标："" 从头读，None 表示本轮已走完；attempt 段走完后才推进。
    subagent_after: str | None = ""


def _settle_orphan_attempt(repo, attempt_id: str) -> None:
    from ..runtime_db.operations import RuntimeConflictError

    try:
        result = repo.reclaim_orphaned_attempt(
            attempt_id, operator="wake-tick-orphan-reclaim", reason="orphan_reclaim_tick",
        )
    except RuntimeConflictError as exc:
        _HEARTBEAT_LOGGER.info("orphan reclaim skipped: %s", exc)
        return
    if result.get("reclaimed"):
        _HEARTBEAT_LOGGER.info("orphan attempt reclaimed: %s -> %s", attempt_id, result.get("status"))


# LLM: 先按执行权锁过期回收孤儿 attempt，再交子代理残留段：前段把过期执行轮封存成运行账终态，后段同一轮即可据此结清；
#   两段共用本片预算与游标，到期即带游标返回。subagents 为空（直接调度器或非托管）时只跑原 attempt 段。
# 函数用途: 推进一片 Gateway 孤儿回收，返回续扫快照；None 表示本轮已走完。
def _run_orphan_reclaim_slice(owner_home: Path, sweep: _OrphanReclaimSweep, budget: float,
                              subagents=None, stale_after_seconds=None):
    from ..runtime_db.recovery_guard import classify_sqlite_operational_error
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import runtime_db_path

    path = runtime_db_path(owner_home)
    if not path.is_file():
        return None
    repo = RuntimeRepository(path, existing_only=True)
    deadline = time.monotonic() + budget
    pending, after = sweep.pending, sweep.after
    if not pending and after is not None:
        # 看一页只借他正在用的仓库；真要回收时才用上面那个不等人的写入口。
        reader = repo if subagents is None or subagents.runtime_db is None else subagents.runtime_db
        try:
            rows, after = reader.find_orphaned_attempts_page(
                now=sweep.now, after=after, limit=PENDING_WAKE_CONSUME_LIMIT_COUNT, deadline=deadline,
            )
        except Exception as exc:
            if classify_sqlite_operational_error(exc) == "bounded_backoff":
                return sweep
            raise
        pending = tuple(str(row["attempt_id"]) for row in rows)
    for index, attempt_id in enumerate(pending):
        if time.monotonic() >= deadline:
            return _OrphanReclaimSweep(sweep.now, after, pending[index:], sweep.subagent_after)
        try:
            _settle_orphan_attempt(repo, attempt_id)
        except Exception as exc:
            if classify_sqlite_operational_error(exc) == "bounded_backoff":
                return _OrphanReclaimSweep(sweep.now, after, pending[index:], sweep.subagent_after)
            _HEARTBEAT_LOGGER.warning("orphan reclaim deferred attempt=%s", attempt_id, exc_info=True)
    if after is not None:
        return _OrphanReclaimSweep(sweep.now, after, (), sweep.subagent_after)
    lifecycle = getattr(subagents, "lifecycle", None)
    if lifecycle is None or sweep.subagent_after is None:
        return None
    if time.monotonic() >= deadline:
        return _OrphanReclaimSweep(sweep.now, None, (), sweep.subagent_after)
    following = lifecycle.settle_orphaned_running_page(
        owner_home=owner_home, after=sweep.subagent_after, deadline=deadline,
        limit=PENDING_WAKE_CONSUME_LIMIT_COUNT, stale_after_seconds=stale_after_seconds,
    )
    return None if following is None else _OrphanReclaimSweep(sweep.now, None, (), following)


# 类用途: 应用段开始时冻结的一份对账快照：未完成任务、待处理字条涉及的任务、输入期限字条涉及的任务与排好序的候选。
@dataclass(frozen=True)
class _WakeReconcileSnapshot:
    complete: bool
    unfinished: frozenset[str]
    pending_wakes: dict[str, list[dict]]
    deadline_tasks: frozenset[str]
    candidates: tuple[str, ...]


@dataclass(frozen=True)
class _WakeReconcileWork:
    context: tuple
    queue: Any


# 类用途: 运行时对象上唯一在途的唤醒对账作业：发现段 future、应用段快照与游标；运行时重建即丢弃，从头再来。
class _WakeReconcileJob:
    __slots__ = ("work", "future", "snapshot", "cursor")

    # 函数用途: 保存本轮维护结果和待应用的位置。
    def __init__(self, work, future) -> None:
        self.work = work
        self.future = future
        self.snapshot: _WakeReconcileSnapshot | None = None
        self.cursor = 0


# 函数用途: 把同轮核实的候选和原字条交给应用段，排除未能核实的任务。
def _wake_reconcile_snapshot(work, receipt) -> _WakeReconcileSnapshot:
    pending_wakes: dict[str, list[dict]] = {}
    deadline_tasks = set()
    deferred = frozenset(getattr(receipt, "deferred_task_ids", ()))
    pending = work.queue.pending.values() if receipt.complete else ()
    for row in pending:
        task_id = str(row.get("root_task_id") or "")
        if task_id and task_id not in deferred and row.get("status") == "pending":
            pending_wakes.setdefault(task_id, []).append(row)
            if row.get("kind") == "task_input_deadline":
                deadline_tasks.add(task_id)
    unfinished_ids = frozenset(str(task_id) for task_id in receipt.task_ids if str(task_id or "")) - deferred
    return _WakeReconcileSnapshot(
        complete=receipt.complete,
        unfinished=unfinished_ids,
        pending_wakes=pending_wakes,
        deadline_tasks=frozenset(deadline_tasks),
        candidates=tuple(sorted(unfinished_ids | pending_wakes.keys())),
    )


# 函数用途: 首片冻结一页待处理字条，后续页和关联读取共用发现游标。
def _scan_wake_reconcile(work, cursor):
    from ..owner_wake_discovery import unfinished_task_ids_slice

    agent, repo, owner_home, tasks_dir = work.context
    config = getattr(agent, "config", None)
    limit = _wake_reconcile_slice_setting(config, "retention_scan_slice_entries")
    if cursor is None:
        limit = max(1, limit - work.queue.read_page(repo, limit))
    return unfinished_task_ids_slice(
        Path(owner_home),
        cursor=cursor,
        reader=repo,
        entry_limit=limit,
        time_budget=_wake_reconcile_slice_setting(config, "retention_scan_slice_ms") / 1000.0,
        conversation_tasks_dir=tasks_dir,
        queue=work.queue,
    )


# 函数用途: 一片归还连接后再排到维护队尾，规划器只接收整轮结果。
def _wake_reconcile_queue_slice(context, cursor, result):
    # 函数用途: 退场时队列里可能还有一片，取到工位后先看本轮是否仍有效。
    def read():
        if not result.cancelled():
            return _scan_wake_reconcile(context, cursor)

    # 函数用途: 续点交给维护线程，末页或读取错误交给下一次规划。
    def finished(part):
        if result.cancelled():
            return
        if part.cancelled():
            result.cancel()
            return
        error = part.exception()
        if error is None:
            receipt = part.result()
            if not receipt.complete and receipt.cursor is not None:
                try:
                    _wake_reconcile_queue_slice(context, receipt.cursor, result)
                    return
                except RuntimeError as exc:
                    error = exc
        if result.set_running_or_notify_cancel():
            if error is None:
                result.set_result(receipt)
            else:
                result.set_exception(error)

    submit_maintenance_slice(read, ()).add_done_callback(finished)


def _wake_reconcile_write_repo(repo):
    from ..runtime_db.repository import RuntimeRepository

    return RuntimeRepository(repo.db_path, existing_only=True, existing_write_busy_timeout_ms=0)


def _retire_reconciled_wakes(repo, wakes, thread_id: str) -> bool:
    from ..runtime_db.input_lifecycle import _same_wake

    removed = False
    with _wake_reconcile_write_repo(repo).transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for wake in wakes:
            if (wake["status"] == "pending" and wake["root_thread_id"] in ("", thread_id)
                    and _same_wake(conn, wake)):
                conn.execute("DELETE FROM wake_queue WHERE wake_id = ?", (wake["wake_id"],))
                removed = True
    return removed


def _insert_missing_goal_wake(repo, task_id: str, next_due_at: float) -> None:
    # 未出现于有界 pending 页并不能证明任务没有待处理或已认领的字条。
    created_at = time.time()
    with _wake_reconcile_write_repo(repo).transaction() as conn:
        inserted = conn.execute(
            "INSERT INTO wake_queue (wake_id, root_task_id, kind, next_due_at, created_at, updated_at) "
            "SELECT ?, ?, 'goal_tick', ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM wake_queue WHERE root_task_id = ? AND status != 'woke')",
            (uuid.uuid4().hex, task_id, next_due_at, created_at, created_at, task_id),
        ).rowcount
    if inserted:
        repo._wake_changed()


def _defer_runtime_wake_failure(repo, wake, error, *, now):
    from ..user_space.owner_quota import OwnerQuotaLockContention
    from .runtime_wake import _WakeSourceReadError

    if isinstance(error, _WakeSourceReadError):
        reason = f'source_read:{error.error_type}'
        generation = error.generation
        transient = error.transient
    else:
        verdict = verdict_for_error(error)
        reason = verdict.reason_code
        generation = ()
        transient = verdict.kind == WAKE_VERDICT_NEUTRAL or isinstance(error, OwnerQuotaLockContention)
    identity = (wake['kind'], wake['root_thread_id'], wake['root_run_id'], wake['next_due_at'], generation)
    fingerprint = sha256(repr(identity).encode()).hexdigest()
    failure = f'consume_failed:{reason}:{fingerprint}'
    new_cause = wake['last_error'] != failure
    attempts = 1 if new_cause else wake['attempt_count'] + 1
    delay = 5.0 if transient else poison_backoff_seconds(attempts)
    if not repo.settle_runtime_wake(wake, retry_after=now + delay, last_error=failure, reset_attempts=new_cause):
        return
    if new_cause or (not transient and delay == WAKE_POISON_BACKOFF_MAX_SECONDS
                     and poison_backoff_seconds(attempts - 1) < delay):
        _HEARTBEAT_LOGGER.warning(
            'RuntimeDB 唤醒转换延期 wake=%s cause=%s attempts=%s retry_at=%s，来源修复后自动重试',
            wake['wake_id'], reason, attempts, now + delay,
        )


# 函数用途: 读唤醒对账应用段的正整数切片配置；布尔、非数字或非正数按 AgentConfig 默认值，只读不改配置。
def _wake_reconcile_slice_setting(config: object, key: str) -> int:
    from ..settings.defaults import default_config_int

    default = default_config_int(key, minimum=1)
    value = getattr(config, key, default)
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default

_TASK_LINK_TERMINAL_STATUSES = frozenset(
    {
        "ABANDONED",
        "CANCELLED",
        "CHANNEL_ERROR",
        "COMPLETED",
        "DONE",
        "FAILED",
        "INTERRUPTED",
        "SUPERSEDED",
        "TAKEN_OVER",
        "TIMEOUT",
    }
)

# policy 退休用终态(⊇ 上面那套):BLOCKED 的子代理不会再自动推进,watch 它只会
# 每 interval 空转一次唤醒(真机 2026-08-09:BLOCKED fixer 的 300s policy 等到
# 2h stale 窗口才退休)。不能并入 _TASK_LINK_TERMINAL_STATUSES:那里还被 wake
# 信号过期判定复用,BLOCKED 子代理的 lifecycle 事件必须唤醒父代理去处理,
# 误判终态会把「子代理卡住」的信号当 stale 丢弃。BLOCKED 只在这里(=有 policy
# 挂它)当终态:父代理靠 BLOCKED 事件链唤醒,不靠 watch policy。
_POLICY_RETIRE_TERMINAL_STATUSES = frozenset(_TASK_LINK_TERMINAL_STATUSES | {"BLOCKED"})
# 进度策略至少落后 7200 秒（2 小时）才触发追平：避免频繁补扫。
_MIN_PROGRESS_POLICY_CATCHUP_SECONDS = 7200
# 进度策略追平最多 4 个间隔：防止一次补扫过多。
_MAX_PROGRESS_POLICY_CATCHUP_INTERVALS_COUNT = 4

# 陈旧账本 gc 节奏:tick ~2 分钟一次,这里最多 6 小时跑一趟归档(问题8)。


# LLM: 只在 scheduler 构造时读取原配置并交付数值，Gateway/CLI 的实例寿命保持；联测供应冷却和就绪筛选。
# 函数用途: 为当前调度器创建会话冷却状态，不把完整 Agent 或配置热更新逻辑带入状态组件。
def _supply_backoff_from_agent(agent: object) -> ProviderSupplyBackoff:
    guard_policy = getattr(agent, "runtime_guard_policy", None)
    return ProviderSupplyBackoff(
        agent=agent, store=getattr(agent, "conversation_store", None), destination=partial(_supply_chat, agent),
        base_seconds=runtime_guard_int(
            "provider_supply_backoff_base_seconds", 30, policy=guard_policy
        ),
        max_seconds=runtime_guard_int(
            "provider_supply_backoff_max_seconds", 900, policy=guard_policy
        ),
    )


def _supply_chat(agent, thread_id):
    from .background_delivery import attention_route

    route = attention_route(agent, {"thread_id": thread_id}, decision=True)
    return sha256(route[3].encode()).hexdigest() if route else ""


def _supply_task_label(agent, notice: SupplyNotice, run) -> str:
    if run and run.get("job_id"):
        job = agent.scheduler_repository.get_job(run["job_id"], include_deleted=True) or {}
        name = str(job.get("name") or job.get("alias") or "").strip()
        if name:
            return f"监控「{name[:60]}」"
    if notice.task_id:
        link, error = agent.conversation_store.tasks.link_report(notice.thread_id, notice.task_id)
        if link and not error and (name := link.work_name.strip()):
            return f"后台任务「{name[:60]}」"
    return ""


def _supply_notice_label(labels, affected, truncated):
    if not labels:
        if truncated:
            return "多项后台任务"
        return f"{affected} 项后台任务" if affected > 1 else "一项后台任务"
    names = "、".join(labels)
    if truncated:
        return names + "等多项任务"
    return names + (f"等 {affected} 项" if affected > len(labels) else "")


def _has_other_supply_route(agent, thread_id, run) -> bool:
    from ..settings.model_profiles import execute_model_profile_operation
    from .execution_threads import execution_origin_thread

    try:
        load = agent.conversation_store.threads.load
        thread = load(thread_id)
        if thread is None:
            return False
        origin = execution_origin_thread(load, thread)
        view = execute_model_profile_operation(
            agent, "list", {}, thread_id=(run or {}).get("origin_thread_id") or origin.thread_id,
            read_only=True, blocking=False,
        )
    except (OSError, ValueError, RuntimeError):
        return False  # 模型目录暂不可读时，不承诺有其他路线，也不丢弃断供提醒。
    policy = (run or {}).get("execution") or {}
    current = policy.get("profile_id") if policy.get("model_policy") == "fixed" else view.get("selected")
    return bool(alternate_supply_routes(view, current))


def _send_supply_notice(scheduler, notice: SupplyNotice) -> str:
    from ..scheduler.execution import execution_run
    from ..scheduler.monitor_attention import clock_text
    from .background_delivery import (
        attention_route,
        deliver_thread_attention,
        resolve_delivery_channels,
    )

    agent = scheduler.runtime.agent
    # 这是给 owner 的决定，不是任务结果。只交付到该线程，不带监控的订阅目标或接管绑定。
    members = notice.members if notice.chat and notice.members else ((notice.thread_id, notice.task_id),)
    for thread_id, task_id in members:
        route = attention_route(agent, {"thread_id": thread_id}, decision=True)
        if route and (not notice.chat or sha256(route[3].encode()).hexdigest() == notice.chat):
            thread, channel, target, _ = route
            notice = replace(notice, thread_id=thread_id, task_id=task_id)
            break
    else:
        raise SupplyNoticeUnroutable
    service = resolve_delivery_channels(agent, _configured_runtime_channels(scheduler.runtime))
    if service is None:
        # 纯本地 CLI 可以只有默认的 transcript 服务；外发不能拿默认测试回执冒充已送达。
        service = scheduler.runtime.channels
        if not channel_supports_transcript(service, channel):
            return ""
    if notice.recovered:
        label = notice.recovered_label
        text = f"{label}的模型服务已恢复。"
    else:
        run = execution_run(agent, notice)
        labels = []
        affected = 0
        for thread_id, task_id in members:
            # 仅在同一收件聊天里合并任务。成员改绑后不得把名字带到旧聊天。
            if notice.chat and _supply_chat(agent, thread_id) != notice.chat:
                continue
            affected += 1
            if len(labels) < 3:
                member = replace(notice, thread_id=thread_id, task_id=task_id)
                name = _supply_task_label(agent, member, execution_run(agent, member))
                if name and name not in labels:
                    labels.append(name)
        if not affected:
            return ""
        label = _supply_notice_label(labels, affected, notice.members_truncated)
        seconds = notice.retry_seconds
        interval = f"{seconds / 60:g} 分钟" if seconds % 60 == 0 else f"{seconds:g} 秒"
        problem = "模型服务一直没有响应" if notice.error_type == "timeout" else "一直连接不上模型服务"
        if notice.error_type == "quota":
            problem = "模型服务额度已用完"
        stop = "告诉我要停止哪一项" if affected > 1 or notice.members_truncated else "告诉我停止这项任务"
        text = (f"{label}从 {clock_text(notice.first_failure_at)} 起，{problem}。"
                f"我会在 {interval}后自动重试。想继续等就不用回复；也可以直接在这里{stop}。")
        if _has_other_supply_route(agent, notice.thread_id, run):
            text += "你也可以告诉我切换到另一条已配置的模型线路。"
    event = "recovered" if notice.recovered else "outage"
    key = f"provider-supply:{notice.outage_id}:{notice.chat}:{event}"
    context = DeliveryContext(channel=channel, target=target, thread_id=thread.thread_id, task_id=notice.task_id,
                              mode="proactive", idempotency_key=key)
    metadata = {"background_delivery_reason": f"provider_supply_{event}", "task_id": notice.task_id,
                LEARNING_SOURCE_KEY: background_projection()}
    status = commit_background_slice(
        partial(deliver_thread_attention, scheduler.store, service, thread, context, text, metadata),
        owner=thread.thread_id, watermark=key,
    )
    return label if status == "sent" else ""


# 三条后台消费车道(唤醒信号/观察批/到点 policy)。都过 consume_with_supply_guard:
# 供应断供时按会话退避而不是中断整个 tick,恢复后自动续跑。
def _is_scheduler_wake_signal(signal: WakeSignal) -> bool:
    return str(getattr(signal, "reason", "") or "").strip().lower() == "scheduled_job_due"


def _is_scheduler_attention_wake(signal: WakeSignal) -> bool:
    metadata = getattr(signal, 'metadata', None)
    return (_is_scheduler_wake_signal(signal) and isinstance(metadata, dict)
            and metadata.get(ATTENTION_DELIVERY_WAKE_FIELD) is True)


def _scheduled_wake_waits_for_user_turn(scheduler, signal, current):
    # 首次领取前还没有 TaskLink。只让将共用同一车道的工作让行，执行仍须经过两层持久领取。
    if getattr(signal, "reason", None) == USER_INPUT_YIELD_WAKE_REASON:
        return _yielded_wake_waits_for_user_turn(scheduler, signal, current)
    if (not _is_scheduler_wake_signal(signal) or _is_scheduler_attention_wake(signal)
            or cached_owner_delivery(signal) is not None):
        return False
    metadata = signal.metadata or {}
    if not signal.root_task_id or metadata.get("scheduler_run_id") != signal.root_task_id:
        return False
    repo = getattr(scheduler.scheduler_service, "repository", None)
    if repo is None:
        return False
    if not (user_input_turn_on_lane(scheduler.store, signal.thread_id, agent=scheduler.runtime.agent)
            or scheduler.store.claims.foreground_blocks_background(signal.thread_id, current=current)):
        return False
    from ..scheduler.policy import queue_expired
    from ..scheduler.service import reserved_for_wake

    run = repo.get_active_run(signal.root_task_id, include_clock=False)
    if not (run and (run["status"] == "queued" or reserved_for_wake(scheduler.scheduler_service, run))
            and run["job_id"] == metadata.get("scheduler_job_id")
            and run["thread_id"] == signal.thread_id and run["wake_signal_id"] == signal.wake_signal_id
            and not run.get("started_at") and not run.get("cancel_requested_at")
            and not queue_expired(run, current)
            and not _background_claim_scope_id(scheduler.store, signal.thread_id, signal.root_task_id, run)):
        return False
    return _due_waits_for_turn_boundary(scheduler, run, current)


def _yielded_wake_waits_for_user_turn(scheduler, signal, current):
    # 每个工具轮仍可主动让出。续跑唤醒号不同于首片，只能沿同一有效任务和 waiting 轮次继承原计划年龄。
    if not (user_input_turn_on_lane(scheduler.store, signal.thread_id, agent=scheduler.runtime.agent)
            or scheduler.store.claims.foreground_blocks_background(signal.thread_id, current=current)):
        return False
    from .technical_continuation import user_input_yield_wake_valid

    service = getattr(scheduler, "scheduler_service", None)
    repo = getattr(service, "repository", None)
    if repo is None or not user_input_yield_wake_valid(scheduler.store, signal):
        return True
    metadata = signal.metadata
    run = repo.get_active_run(signal.root_task_id, include_clock=False)
    if not (run and run.get("status") == "waiting" and run.get("started_at")
            and run.get("run_id") == signal.root_task_id and run.get("thread_id") == signal.thread_id
            and run.get("job_id") == metadata.get("scheduler_job_id") and metadata.get("yielded_wake_signal_id")
            and run.get("use_llm") is True and not run.get("cancel_requested_at")
            and not _background_claim_scope_id(scheduler.store, signal.thread_id, signal.root_task_id)):
        return True
    return _due_waits_for_turn_boundary(scheduler, run, current)


def _due_waits_for_turn_boundary(scheduler, run, current):
    if run.get("trigger") != "due":
        return True
    # 只扣除计划错峰；dispatch_after 还可能包含真实预留延迟，不能据此重新开始等候。
    from ..scheduler.schedule import monitor_pickup_at

    eligible = monitor_pickup_at(run, owner_id=scheduler.scheduler_service.repository.owner["id"],
                                 window_seconds=scheduler.scheduler_service.monitor_jitter_window_seconds)
    if current - eligible <= scheduler.scheduler_service.slow_transition_seconds():
        return True
    try:
        claim, error = scheduler.store.claims.load_report(run["thread_id"])
    except (KeyError, OSError):
        return True
    # 任何在跑（含已过期、已钉住）或无法确认的车道都不是回合边界。这里不修改或夺取租约。
    return error is not None or bool(claim and claim.get("status") not in ("finished", "failed", "cancelled"))


def _scheduled_wake_source(scheduler, signal):
    if _is_scheduler_wake_signal(signal):
        return getattr(scheduler, "scheduler_service", None), signal
    return None


def _wake_supply_ready(scheduler, signal, now):
    return cached_owner_delivery(signal) is not None or scheduler._supply_backoff.should_attempt(
        signal.thread_id, now, task_id=signal.root_task_id, notify=partial(_send_supply_notice, scheduler),
        scheduled_wake=_scheduled_wake_source(scheduler, signal),
    )


_WAIT_RESULTS = frozenset({"subagent_capability_denied", "subagent_capability_gap"})


# 函数用途: 在有限的普通等待信封前给同一会话的一项独立到期工作先选片；不在这里领取、跳过或确认任何工作。
def _prefer_independent_due(wakes, current):
    from ..scheduler.service import is_scheduler_run_wake
    from .technical_continuation import WAKE_REASON

    if len(wakes) < 2 or wakes[0].reason not in (*_WAIT_RESULTS, WAKE_REASON):
        return
    first = wakes[0]
    if not first.root_task_id or first.urgency != "normal" or cached_owner_delivery(first) is not None:
        return
    for index in range(1, min(len(wakes), PENDING_WAKE_CONSUME_LIMIT_COUNT)):
        item = wakes[index]
        if (item.thread_id != first.thread_id or item.urgency != "normal"
                or cached_owner_delivery(item) is not None):
            return
        if item.root_task_id == first.root_task_id and item.reason in (*_WAIT_RESULTS, WAKE_REASON):
            continue
        if is_scheduler_run_wake(item) and item.root_task_id != first.root_task_id:
            meta = item.metadata
            due = meta.get("scheduler_scheduled_for")
            if (meta.get("schema_version") == "scheduler_wake.v1" and meta.get("scheduler_trigger") == "due"
                    and type(due) in (int, float) and 0 < due <= current and not _is_scheduler_attention_wake(item)):
                wakes.insert(0, wakes.pop(index))
        return


# LLM: pending wake 的 runnable limit 必须在 recovery-block 过滤后计算，且被
# unknown 挡住的信号不可标 handled 或 attempted。
# 函数用途: 消费本轮可运行的 durable wake，并保留等待恢复的旧信号。
def _consume_pending_wake_signals(
    scheduler: BackgroundMainAgentScheduler,
    reports: list[BackgroundMainAgentReport],
    current: float,
    *,
    target_thread_id: str = "",
) -> set[str]:
    reported: set[str] = set()
    handled: set[str] = set()
    attempted: set[str] = set()
    wake_limit = PENDING_WAKE_CONSUME_LIMIT_COUNT
    # 只下推线程边界。保留完整同线程候选，恢复阻断不占消费窗口、合批不丢兄弟。
    wakes = scheduler.store.wakes
    wake_signals = wakes.pending(limit=0, thread_id=target_thread_id) if target_thread_id else wakes.pending(limit=0)
    _prefer_independent_due(wake_signals, current)
    from ..scheduler.service import due_claim_page

    def ready(item):
        return (not current_slice_stopping() and not current_slice_restart_parked()
                and (not target_thread_id or item.thread_id == target_thread_id)
                and not _is_scheduler_attention_wake(item) and cached_owner_delivery(item) is None
                and not _wake_waits_this_tick(scheduler, item, current)
                and scheduler._recovery_guard.block_for_task(item.root_task_id) is None
                and _wake_supply_ready(scheduler, item, current))

    with user_input_lane_view(), due_claim_page(
        scheduler.scheduler_service, wake_signals[:wake_limit], now=current, ready=ready,
    ):
        for signal in wake_signals:
            if current_slice_stopping() or current_slice_restart_parked():
                break
            if target_thread_id and signal.thread_id != target_thread_id:
                continue
            if wake_limit > 0 and len(attempted) >= wake_limit:
                break
            if _is_scheduler_attention_wake(signal):
                if not (_wake_waits_this_tick(scheduler, signal, current) or wake_attempt_deferred(scheduler, signal, current)):
                    attempted.add(signal.wake_signal_id)
                    with suspend_user_input_lane_view():
                        _consume_scheduler_attention_wake(scheduler, signal, current=current, handled=handled)
                continue
            if _skip_pending_wake_signal(
                scheduler,
                signal,
                current=current,
                reported=reported,
                handled=handled,
                attempted=attempted,
            ):
                continue
            with suspend_user_input_lane_view():
                _consume_wake_signal_batch(
                    scheduler, signal, wake_signals, reports, reported, handled, attempted, current,
                )
    return reported


def _consume_scheduler_attention_wake(scheduler, signal, *, current, handled):
    from ..common.cancellation import ToolCancelled
    from ..scheduler.monitor_attention import CANCEL_UNCONFIRMED_CODE
    from ..scheduler.repository import SchedulerHistoryIndexPending, SchedulerHistoryIndexUnreadable
    from .background_delivery import bound_delivery_channels, flush_attention

    wake_id = signal.wake_signal_id
    retry_at = current + poison_backoff_seconds(1)
    repo = getattr(scheduler.scheduler_service, 'repository', None)
    runtime = getattr(scheduler, 'runtime', None)
    agent = getattr(runtime, 'agent', None)
    try:
        if repo is not None:
            job_id = signal.metadata.get('scheduler_job_id')
            target_thread_id = signal.thread_id
            if job_id is None:
                # 升级前仍待消费的提醒按原轮次身份核对；新提醒由 job 的待发记录驱动。
                run = repo.effect_run(signal.root_task_id, require_readable=True)
                verified = (run is not None and run['thread_id'] == signal.thread_id
                            and run['status'] == 'unknown' and run.get('error_code') == CANCEL_UNCONFIRMED_CODE)
                job_id = run['job_id'] if verified else ''
                target_thread_id = ''
            elif job_id != signal.root_task_id:
                job_id = ''
            with bound_delivery_channels(agent, _configured_runtime_channels(runtime)):
                flushed = not job_id or flush_attention(agent, job_id, now=current, expected_thread_id=target_thread_id)
            if flushed:
                scheduler._mark_signal(signal, current, handled)
                scheduler._wake_retry_after.pop(wake_id, None)
                attempts = scheduler.store.wakes.attempts
                if attempts.has_ledger(wake_id):
                    attempts.discard(wake_id)
                return
    except (SchedulerHistoryIndexPending, SchedulerHistoryIndexUnreadable) as exc:
        # 只复核持久来源，不开启模型回合。终态结案统一由原尝试账记录一次。
        scheduler._wake_retry_after[wake_id] = retry_at
        with track_wake_attempt(scheduler, (signal,), current, log_failures=False) as attempt:
            attempt.note_error(exc, quota=False)
        return
    except ToolCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - 单条提醒的持久化异常不能阻断同线程其他工作。
        if wake_id not in scheduler._wake_retry_after:
            _HEARTBEAT_LOGGER.warning(
                'SCHEDULER_ATTENTION_WAKE_DEFERRED wake_id=%s error_type=%s reason_code=%s retry_at=%s '
                'effect_outcome=recheck_persisted_state next_action=retry_attention_wake',
                wake_id, type(exc).__name__, getattr(exc, 'error_code', '-') or '-', retry_at,
            )
    scheduler._wake_retry_after[wake_id] = retry_at


# LLM: 跳过只决定本 tick 不运行；除明确 stale/已投递分支外不得消费持久信号。
# 函数用途: 在模型调用前筛掉冷却、重复、恢复阻塞或已失效的 wake。
def _skip_pending_wake_signal(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    current: float,
    reported: set[str],
    handled: set[str],
    attempted: set[str],
) -> bool:
    if _is_legacy_audit_wake(signal):
        scheduler._mark_signal(signal, current, handled)
        attempted.add(signal.wake_signal_id)
        return True
    from .input_dependencies import task_has_waiting_input
    if signal.reason not in {'task_input_resolved', 'incoming_channel_message', 'session_message'} and task_has_waiting_input(scheduler.runtime.agent, signal.root_task_id):
        return True
    if current < scheduler._wake_retry_after.get(signal.wake_signal_id, 0.0):
        return True
    if signal.wake_signal_id in handled or signal.wake_signal_id in attempted:
        return True
    if _scheduled_wake_waits_for_user_turn(scheduler, signal, current):
        return True
    # 持久的毒丸退避（与进程内 _wake_retry_after 取较晚者）；顺带补记上次在途进程已死的尝试、到上限的结案。
    if wake_attempt_deferred(scheduler, signal, current):
        return True
    if (
        scheduler._recovery_guard.block_for_task(str(signal.root_task_id or "").strip())
        is not None
    ):
        return True
    from .process_events import process_completion_delivery_state

    if (
        not _wake_survives_inactive_root(signal)
        and _wake_signal_root_is_inactive(scheduler.store, signal, agent=scheduler.runtime.agent)
    ):
        completion = process_completion_delivery_state(scheduler.runtime.agent, signal)
        if not completion:
            # Ordinary late child lifecycle signals cannot revive an inactive root.
            if signal.reason == USER_INPUT_YIELD_WAKE_REASON:
                from .technical_continuation import clear_user_input_yield_parked

                # 停放的定时执行已不再 active（停止、结束、删除或暂停计划之后）：续跑不会再来，先撤下同任务的停放标记（S11）。
                clear_user_input_yield_parked(scheduler.store, signal.thread_id, str(signal.root_task_id or ""))
            # 定时运行已结束而链接仍 active（派生续接残留、强杀或恢复后的根）：顺带按运行终态 CAS 收掉这条链接。
            _close_ended_scheduled_wake_root(scheduler.store, signal, agent=scheduler.runtime.agent, now=current)
            scheduler._mark_signal(signal, current, handled)
            return True
        if completion != "ready":
            return True
    if signal.thread_id in reported and not _is_scheduler_wake_signal(signal):
        # One model turn already owns this thread for the current tick.
        return True
    if _successful_completion_waiting_for_batch(scheduler, signal, current):
        return True
    return False
# LLM: 批次执行先经过 scheduler 共享的供应冷却，再沿原耐久 wake 确认；runtime 已提交 canonical 回复，这里不能另存正文。
#   若主信号在 _run_wake_signal 内已作为失效/取消来源结案（report=None 且已不在 pending），释放尚未结案的同批兄弟信号，避免误做 30 秒失败退避。
#   最后一条wake确认后再核原身份责任；claim结束前或wake确认前的旧快照不能宣告退休已排空。
# 函数用途: 运行一批同源唤醒、登记调度结果并处理确认或退避，确认后收口原后台身份。
# LLM: 原claim/报告/确认语义保持；所有batch成员确认后才收口身份，不能把sibling未结案时的旧快照当最终结果。
# 函数用途: 消费同一责任批次并在最后一个唤醒结案后重新核对助手退休状态。
def _consume_wake_signal_batch(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    candidates: list[WakeSignal],
    reports: list[BackgroundMainAgentReport],
    reported: set[str],
    handled: set[str],
    attempted: set[str],
    current: float,
) -> None:
    wake_batch = ()

    def run():
        # 先准入再选同源兄弟。缺供应的消息不占额度、不开尝试账，也不反复扫描整批候选。
        nonlocal wake_batch
        wake_batch = isolate_wake_batch(scheduler, _select_wake_batch(scheduler, signal, candidates))
        stack.enter_context(track_wake_attempt(scheduler, wake_batch, current, turn_id=_wake_turn_id(signal)))
        attempted.update(member.wake_signal_id for member in wake_batch)
        return scheduler._run_wake_signal(_batched_wake_signal(wake_batch), now=current)

    from ..scheduler.service import close_owed

    # 跟踪范围仍覆盖领取、执行与执行后的确认，确保每个信封只结一次尝试。
    with background_slice_commit_scope(), ExitStack() as stack:
        report = consume_with_supply_guard(
            scheduler._supply_backoff, signal.thread_id, current, run,
            task_id=signal.root_task_id or str((signal.metadata or {}).get("session_task_id") or "").strip(),
            notify=partial(_send_supply_notice, scheduler),
            delivery_only=cached_owner_delivery(signal) is not None or close_owed(signal.root_task_id),
            scheduled_wake=_scheduled_wake_source(scheduler, signal),
        )
        if not wake_batch or report is None and current_slice_stopping():
            return
        if report is None:
            if scheduler.store.wakes.pending_one(signal.wake_signal_id) is None:
                handled.add(signal.wake_signal_id)
                for member in wake_batch[1:]:
                    if scheduler.store.wakes.pending_one(member.wake_signal_id) is None:
                        handled.add(member.wake_signal_id)
                    else:
                        attempted.discard(member.wake_signal_id)
                return
            _defer_failed_wake_batch(scheduler, wake_batch, signal, current)
            return
        # 正文由 runtime 统一提交；所有后台车道只把调度报告放进返回列表。
        reports.append(report)
        if _is_scheduler_wake_signal(signal):
            return
        reported.add(report.thread_id)
        scheduler._mark_sibling_signals(
            list(wake_batch),
            signal,
            current,
            handled,
            sampled_at=report.created_at,
        )
        if len(wake_batch) > 1:
            for member in wake_batch:
                if member.wake_signal_id not in handled:
                    scheduler._mark_signal(member, current, handled)


def _defer_failed_wake_batch(
    scheduler: BackgroundMainAgentScheduler,
    wake_batch: tuple[WakeSignal, ...],
    execution_signal: WakeSignal,
    current: float,
) -> None:
    if len(wake_batch) <= 1:
        return
    # One batch is one delivery attempt, so every member shares its retry edge.
    retry_at = max(
        current + 30.0,
        scheduler._wake_retry_after.get(execution_signal.wake_signal_id, 0.0),
    )
    for member in wake_batch:
        scheduler._wake_retry_after[member.wake_signal_id] = retry_at


# LLM: 冻结交付与原typed事件继续存活；定时wake交原服务准确结算run，不赋予终态任务重新工作资格。
# 函数用途: 保留未完成交付和定时收口，避免只消费wake而丢回复或留下反复举起唤醒的queued运行。
def _wake_survives_inactive_root(signal: WakeSignal) -> bool:
    return (
        _is_scheduler_wake_signal(signal)
        or cached_owner_delivery(signal) is not None
    )


def _select_wake_batch(
    scheduler: BackgroundMainAgentScheduler,
    primary: WakeSignal,
    signals: list[WakeSignal],
) -> tuple[WakeSignal, ...]:
    if _is_scheduler_wake_signal(primary):
        return (primary,)  # 每个定时运行的领取、步骤与供应判定只属于自己的信封。
    if _successful_completion_signal(primary):
        return _select_successful_completion_batch(scheduler, primary, signals)
    return _select_same_reason_wake_batch(scheduler, primary, signals)


# LLM: This selector takes one bounded mailbox slice of typed DONE events from one
# exact root. Deferred siblings remain durable and the conversation closeout gate
# keeps the root active until later slices consume them; never acknowledge a wake
# merely because the canonical child tree is terminal. Failures stay separate.
# 函数用途: 按条数和提示预算读取一批成功完成信封，剩余信封留待后续后台轮。
def _select_successful_completion_batch(
    scheduler: BackgroundMainAgentScheduler,
    primary: WakeSignal,
    signals: list[WakeSignal],
) -> tuple[WakeSignal, ...]:
    return _select_bounded_wake_batch(
        scheduler, primary, signals, _same_successful_completion_batch,
        token_budget=lambda context_tokens: max(1536, (context_tokens * 3) // 4),
    )


# LLM: 只读同任务的结构化事件类型；SessionTask必须共享非空准确任务号，空root不代表同一完成责任。
# 函数用途: 判断普通唤醒能否共同消费；不同任务或消息键分别准入，不吞未消费的兄弟来源。
def _same_reason_wake_batch(primary: WakeSignal, sibling: WakeSignal) -> bool:
    reason = str(primary.reason or "").strip().lower()
    # Goal 续跑每片按自身 wake 记账；已记账的前驱与接替它的后继可能同时待处理，不能并批代确认后继。
    if (
        not reason
        or reason in _WAIT_RESULTS  # 每个已决申请都要独立核对来源与收口，不能代确认另一个孩子。
        or reason in {"scheduled_job_due", "subagent_runner_finished", "thread_goal_continue"}
        or primary.wake_signal_id == sibling.wake_signal_id
        or primary.thread_id != sibling.thread_id
        or primary.root_task_id != sibling.root_task_id
        or reason != str(sibling.reason or "").strip().lower()
        or cached_owner_delivery(primary) is not None
        or cached_owner_delivery(sibling) is not None
    ):
        return False
    if reason == "session_task":
        primary_task_id = (primary.metadata or {}).get("session_task_id")
        sibling_task_id = (sibling.metadata or {}).get("session_task_id")
        if not isinstance(primary_task_id, str) or not primary_task_id.strip() or primary_task_id != sibling_task_id:
            return False
    if reason == "session_message":
        from .session_messaging import SESSION_MESSAGE_KEY_FIELD

        if (primary.metadata or {}).get(SESSION_MESSAGE_KEY_FIELD) != (sibling.metadata or {}).get(SESSION_MESSAGE_KEY_FIELD):
            return False
    return not _is_legacy_audit_wake(primary) and not _is_legacy_audit_wake(sibling)


# LLM: 合批只收排在 primary 之后、同任务同原因的唤醒，条数上限 BACKGROUND_PENDING_WAKE_PROMPT_LIMIT_COUNT（常量），
#   token 预算取 background_context_max_total_tokens 的一半；每条唤醒仍单独持久，只在这一轮提交后才确认。只读。
# 函数用途: 从待处理唤醒里选一批同原因的事件放进同一个后台模型回合，其余留在原队列。
def _select_same_reason_wake_batch(
    scheduler: BackgroundMainAgentScheduler,
    primary: WakeSignal,
    signals: list[WakeSignal],
) -> tuple[WakeSignal, ...]:
    """Project a bounded same-task event group into one model turn.

    Every member stays individually durable.  The active wake contains each
    exact envelope, and members are acknowledged only after that one turn is
    committed.  Unrelated same-thread events are never swept up implicitly.
    """

    return _select_bounded_wake_batch(
        scheduler, primary, signals, _same_reason_wake_batch,
        token_budget=lambda context_tokens: max(1024, context_tokens // 2),
    )


def _select_bounded_wake_batch(
    scheduler: BackgroundMainAgentScheduler,
    primary: WakeSignal,
    signals: list[WakeSignal],
    matches: Callable[[WakeSignal, WakeSignal], bool],
    *,
    token_budget: Callable[[int], int],
) -> tuple[WakeSignal, ...]:
    if cached_owner_delivery(primary) is not None:
        return (primary,)
    config = getattr(getattr(scheduler.runtime, "agent", None), "config", None)
    item_limit = BACKGROUND_PENDING_WAKE_PROMPT_LIMIT_COUNT
    context_tokens = _agent_config_int(config, "background_context_max_total_tokens") or 8000
    batch_token_budget = token_budget(context_tokens)
    from ..memory_archive.tokens import estimate_tokens

    selected: list[WakeSignal] = [primary]
    projected: list[dict[str, Any]] = [primary.to_dict()]
    primary_seen = False
    for candidate in signals:
        if len(selected) >= max(1, item_limit):
            break
        if candidate.wake_signal_id == primary.wake_signal_id:
            primary_seen = True
            continue
        if not primary_seen or not matches(primary, candidate):
            continue
        if cached_owner_delivery(candidate) is not None:
            continue
        candidate_payload = candidate.to_dict()
        next_projected = [*projected, candidate_payload]
        if estimate_tokens(next_projected) > batch_token_budget:
            break
        selected.append(candidate)
        projected = next_projected
    return tuple(selected)


def _batched_wake_signal(signals: tuple[WakeSignal, ...]) -> WakeSignal:
    return _batched_same_reason_wake_signal(signals)


def _batched_same_reason_wake_signal(signals: tuple[WakeSignal, ...]) -> WakeSignal:
    primary = signals[0]
    if len(signals) == 1:
        return primary
    evidence_refs = tuple(
        dict.fromkeys(ref for signal in signals for ref in signal.evidence_refs if ref)
    )
    metadata = dict(primary.metadata or {})
    metadata.update(
        {
            "event_count": len(signals),
            "batched_wake_signal_ids": [signal.wake_signal_id for signal in signals],
            "events": [signal.to_dict() for signal in signals],
        }
    )
    return WakeSignal(
        wake_signal_id=primary.wake_signal_id,
        thread_id=primary.thread_id,
        observation_id=primary.observation_id,
        urgency=primary.urgency,
        severity=primary.severity,
        reason=primary.reason,
        source_agent_id=primary.source_agent_id,
        parent_agent_id=primary.parent_agent_id,
        root_task_id=primary.root_task_id,
        summary=f"{len(signals)} structured events share this task and reason.",
        evidence_refs=evidence_refs,
        created_at=primary.created_at,
        handled_at=primary.handled_at,
        status=primary.status,
        dedupe_key=primary.dedupe_key,
        metadata=metadata,
    )


# LLM: 合批只读事件创建时间与配置，不能用同树活跃孩子阻挡已完成结果。
#   就绪扫描与消费必须共用本入口；确认仍由实际采样信封的耐久回执负责。
# 函数用途: 短暂合并连续完成通知，到期即可交父级，不等最慢的兄弟。
def _successful_completion_waiting_for_batch(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    current: float,
) -> bool:
    if not _successful_completion_signal(signal):
        return False
    delay = COMPLETION_COALESCE_WINDOW_SECONDS
    created_at = float(signal.created_at or 0.0)
    return delay > 0 and 0 < created_at <= current < created_at + delay


# 成功子代理信封按结构化状态合批，排除旧版审计来源。
# 函数用途: 判断一条 wake 是否是可与同树兄弟合并的普通成功完成事件。
def _successful_completion_signal(signal: WakeSignal) -> bool:
    if str(signal.reason or "").strip().lower() != "subagent_runner_finished":
        return False
    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    return (
        str(metadata.get("status") or "").strip().upper() == "DONE"
        and not _is_legacy_audit_wake(signal)
    )


# LLM: 这里只比较事件身份和终态类型；能否随本轮一起确认还必须由调用方检查采样时间边界。
# 函数用途: 判断两条完成通知是否属于同一会话、同一根任务的成功完成批次。
def _same_successful_completion_batch(primary: WakeSignal, sibling: WakeSignal) -> bool:
    """Match DONE notices from the same task tree without deciding freshness."""

    if primary.wake_signal_id == sibling.wake_signal_id:
        return False
    if primary.thread_id != sibling.thread_id or primary.root_task_id != sibling.root_task_id:
        return False
    if str(primary.reason or "").strip().lower() != "subagent_runner_finished":
        return False
    if str(sibling.reason or "").strip().lower() != "subagent_runner_finished":
        return False
    return _successful_completion_signal(primary) and _successful_completion_signal(sibling)


def _observation_batch_semantics(
    observations: list[ObservationEvent],
) -> tuple[str, dict[str, object] | None]:
    event_types = {str(item.event_type or "").strip() for item in observations}
    if len(event_types) != 1:
        return "observation_requires_main_agent", None
    reason = next(iter(event_types))
    if reason not in SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return "observation_requires_main_agent", None
    statuses = [
        str((item.metadata or {}).get("status") or "").strip().upper() for item in observations
    ]
    status = (
        "DONE"
        if statuses and all(item == "DONE" for item in statuses)
        else next(
            (item for item in statuses if item and item != "DONE"),
            "",
        )
    )
    return reason, {
        "kind": "observation_fallback",
        "reason": reason,
        "root_task_id": first_root_task_id(observations),
        "source_agent_ids": [item.source_agent_id for item in observations if item.source_agent_id],
        "observation_ids": [item.observation_id for item in observations],
        "metadata": {
            "status": status,
            "task_ids": [
                str((item.metadata or {}).get("task_id") or "")
                for item in observations
                if str((item.metadata or {}).get("task_id") or "")
            ],
        },
    }


# LLM: 优先按 task_id 单条读取任务关联判断根任务是否已非 active；不兼容直读的测试桩回退 list_report。
#   链接仍 active、同线程且给了 agent 时，再看 scheduler：定时身份（根号或派生号）的运行已确定结束也算非 active；
#   未定状态、缺仓库或查询失败保持原结果。
# 函数用途: 判断唤醒信号绑定的根任务是否已离开 active 状态。
def _wake_signal_root_is_inactive(store: object, signal: WakeSignal, *, agent: object | None = None) -> bool:
    root_task_id = str(getattr(signal, "root_task_id", "") or "").strip()
    if not root_task_id:
        return False
    tasks_store = getattr(store, "tasks", None)
    load_report = getattr(tasks_store, "load_report", None)
    if callable(load_report):
        try:
            link, error = load_report(root_task_id)
        except Exception:
            return False
        if error is not None or link is None:
            return False
        if str(getattr(link, "thread_id", "") or "") != str(signal.thread_id or ""):
            return False
        if str(getattr(link, "status", "") or "").strip().lower() != "active":
            return True
        return bool(_ended_scheduled_run_status(agent, signal))
    try:
        links, _load_errors = tasks_store.list_report(signal.thread_id)
    except Exception:
        return False
    return any(
        str(getattr(link, "task_id", "") or "") == root_task_id
        and str(getattr(link, "status", "") or "").strip().lower() != "active"
        for link in links
    )


# LLM: 只读 scheduler 准确运行，不写任何账；根号与同语法派生号还原到同一根，多层派生与非 srun_ 身份不查。运行线程须与 wake 一致；
#   只有 done/failed/cancelled/skipped 算已确定结束，unknown、queued/claimed/running/waiting、缺仓库或查询异常一律返回空串。
# 函数用途: 返回唤醒所属定时运行已确定的终态；不是定时身份或尚未确定结束时返回空串。
def _ended_scheduled_run_status(agent: object | None, signal: WakeSignal) -> str:
    effect_run = getattr(getattr(agent, "scheduler_repository", None), "effect_run", None)
    if not callable(effect_run):
        return ""
    from ..scheduler.effect_scope import _canonical_scheduled_root

    root = _canonical_scheduled_root(str(getattr(signal, "root_task_id", "") or "").strip())
    if not root.startswith("srun_") or "-" in root:
        return ""
    try:
        run = effect_run(root)
    except Exception:
        return ""
    if not isinstance(run, dict) or str(run.get("thread_id") or "") != str(signal.thread_id or ""):
        return ""
    status = str(run.get("status") or "")
    return status if status in {"done", "failed", "cancelled", "skipped"} else ""


# LLM: 只在"迟到唤醒直接消费"分支调用；链接仍 active、同线程且定时运行已确定结束时沿原 CAS（expected_status=active）
#   写入与运行一致的现有状态：done→completed、failed→failed、cancelled/skipped→cancelled。任何失败只记告警，不影响消费。
# 函数用途: 顺带结束已结束定时运行遗留的活动任务链接，之后的迟到唤醒直接按已结束根处理。
def _close_ended_scheduled_wake_root(store: object, signal: WakeSignal, *, agent: object | None, now: float) -> None:
    root_task_id = str(getattr(signal, "root_task_id", "") or "").strip()
    try:
        link, error = store.tasks.load_report(root_task_id)
        if (error is not None or link is None or link.thread_id != signal.thread_id
                or str(link.status or "").strip().lower() != "active"):
            return
        status = {"done": "completed", "failed": "failed", "cancelled": "cancelled",
                  "skipped": "cancelled"}.get(_ended_scheduled_run_status(agent, signal))
        if status:
            store.tasks.update_status({"task_id": root_task_id, "status": status,
                                       "expected_status": "active", "now": now})
    except Exception as exc:  # noqa: BLE001 - 残留链接收口失败不影响迟到唤醒的消费
        logging.getLogger(__name__).warning("ended scheduled wake root close failed: task_id=%s error=%s",
                                            root_task_id, type(exc).__name__)


# LLM: 路由在原执行前读取；report 非 None 才按原顺序确认观察，不把路由选择等同外发成功。
# 函数用途: 经同一会话 claim 运行观察批次并写处理记录，保持 observation 与 wake 各自的消费条件。
def _run_observation_batch(
    scheduler: BackgroundMainAgentScheduler,
    thread_id: str,
    observations: list[ObservationEvent],
    *,
    now: float,
) -> BackgroundMainAgentReport | None:
    route_channel, route_target = resolve_background_route(
        _background_route_dependencies(scheduler), thread_id,
    )
    _HEARTBEAT_LOGGER.info(
        "OBSERVATION_BATCH_RUN thread=%s obs=%d route_channel=%s route_target=%s",
        thread_id,
        len(observations),
        route_channel,
        route_target,
    )
    reason, wake_signal = _observation_batch_semantics(observations)
    # 混合事件仍按原通用原因执行；结案凭据只随本次领取，不注入模型或下次调度。
    dependencies = replace(
        _background_claim_dependencies(scheduler),
        retire_terminal_batch=partial(_retire_claimed_observations, scheduler, tuple(observations)),
    )
    report = background_claim.run_claimed(
        dependencies,
        {
            "thread_id": thread_id,
            "task_id": first_root_task_id(observations),
            "reason": reason,
            "route_channel": route_channel,
            "route_target": route_target,
            "now": now,
            "wake_signal": wake_signal,
        }
    )
    if report is not None:
        scheduler.store.observations.mark_handled(
            [item.observation_id for item in observations], now=now
        )
    return report


# 参数减量第 3 批 B 组（2026-09-27）：一次后台 tick 最多消费多少条需要主代理处理的观察，不再是配置项
# conversation_unhandled_observation_limit；0 表示不限。
CONVERSATION_UNHANDLED_OBSERVATION_LIMIT_COUNT = 20

# 参数减量杂项批（2026-09-28）：待处理唤醒记录的单轮消费上限与成功完成事件的合并窗口不再是配置项，
# 只在这里保留一处定义；消费上限 0 表示不限，合并窗口 0 表示不合并，语义与降级前一致。
PENDING_WAKE_CONSUME_LIMIT_COUNT = 100
# Gateway 调度车道一次最多背靠背推进的调度拍分片数；每片仍受 STORAGE_LANE_SLICE_MS 约束。
SCHEDULER_LANE_SLICE_COUNT = 8
# 成功完成事件的合并窗口 5 秒：窗口内同批事件合并为一次交付，减少唤醒抖动。
COMPLETION_COALESCE_WINDOW_SECONDS = 5


# LLM: 先按 task 隔离再计算限额（上限是代码常量 CONVERSATION_UNHANDLED_OBSERVATION_LIMIT_COUNT），unknown 来源保留；
#   原 supply guard 内调用观察编排，不提前查路由或重复确认来源。
# 函数用途: 消费没有可用 wake 的观察批次，经原会话 claim 运行并收集报告；正文仍由 canonical 消息流显示。
def _consume_observation_batches(
    scheduler: BackgroundMainAgentScheduler,
    reports: list[BackgroundMainAgentReport],
    reported: set[str],
    current: float,
    *,
    target_thread_id: str = "",
) -> None:
    observation_limit = CONVERSATION_UNHANDLED_OBSERVATION_LIMIT_COUNT
    observations_store = scheduler.store.observations
    pending_observations = (
        observations_store.unhandled_requiring_main(
            limit=0, thread_id=target_thread_id
        )
        if target_thread_id
        else observations_store.unhandled_requiring_main(limit=0)
    )
    active_observations = []
    retired_ids = []
    for observation in pending_observations:
        if _is_legacy_audit_event(observation.event_type, observation.metadata):
            if observation_limit <= 0 or len(retired_ids) < observation_limit:
                retired_ids.append(observation.observation_id)
        elif not _observation_waits_for_linked_wake(scheduler.store, observation):
            active_observations.append(observation)
    if retired_ids:
        observations_store.mark_handled(retired_ids, now=current)
    admitted = 0
    for (thread_id, task_id), thread_observations in observations_by_thread_and_task(
        active_observations
    ).items():
        if target_thread_id and thread_id != target_thread_id:
            continue
        if observation_limit > 0 and admitted >= observation_limit:
            break
        if thread_id in reported:
            continue
        if scheduler._recovery_guard.block_for_task(task_id) is not None:
            continue
        if not scheduler._supply_backoff.should_attempt(
            thread_id, current, task_id=task_id, notify=partial(_send_supply_notice, scheduler),
        ):
            continue
        selected = thread_observations
        if observation_limit > 0:
            selected = selected[: observation_limit - admitted]
        admitted += len(selected)
        try:
            report = consume_with_supply_guard(
                scheduler._supply_backoff,
                thread_id,
                current,
                partial(_run_observation_batch, scheduler, thread_id, selected, now=current),
                task_id=task_id, notify=partial(_send_supply_notice, scheduler),
            )
        except Exception as exc:
            if not _quarantine_poison_observations(scheduler, (thread_id, task_id), selected, exc, now=current):
                raise
            continue
        if report is not None:
            _observation_poison(scheduler).pop((thread_id, task_id), None)
            reports.append(report)
            reported.add(report.thread_id)


# LLM: 进程内按 (thread, task) 记观察批次毒丸状态；拿到报告或结案即清，未执行（None）不清不加；重启清零（最多再试同因上限次）。
# 函数用途: 取（必要时建立）调度器上的观察批次毒丸计数表。
def _observation_poison(scheduler: object) -> dict[tuple[str, str], WakePoisonState]:
    table = getattr(scheduler, "_observation_poison", None)
    if not isinstance(table, dict):
        table = {}
        scheduler._observation_poison = table
    return table


# LLM: 观察批次没有 wake 尝试账；复用 wake_poison 的判定/计数/阈值（同因 5 次、总 12 次），瞬时/环境/额度类不计数。
#   ModelProfileError 等持久引用错误沿共享判定计数；不能在观察车道另判为“等待模型配置”。
#   未到阈值返回 False，由调用方原样抛出（车道冷却节奏不变）；到阈值把本批 observation 标记已处理并留宿主提示，返回 True。
#   标记写入失败时保留计数并返回 False，下次再判；宿主提示失败只记日志。
# 函数用途: 让确定性失败的观察批次有界重试后结案，不再无限占用后台车道。
def _quarantine_poison_observations(
    scheduler: BackgroundMainAgentScheduler,
    key: tuple[str, str],
    observations: list[ObservationEvent],
    exc: Exception,
    *,
    now: float,
) -> bool:
    verdict = verdict_for_error(exc)
    if verdict.kind != WAKE_VERDICT_FAILURE:
        return False
    table = _observation_poison(scheduler)
    state = next_poison_state(table.get(key, WakePoisonState()), verdict, now=now)
    decision = quarantine_decision(state)
    if decision is None:
        table[key] = state
        return False
    ids = [item.observation_id for item in observations]
    try:
        scheduler.store.observations.mark_handled(ids, now=now)
    except Exception as mark_exc:  # noqa: BLE001 - 结案写不进去就保留计数，下次再判
        table[key] = state
        _HEARTBEAT_LOGGER.warning(
            "OBSERVATION_QUARANTINE_FAILED thread=%s task=%s error_type=%s",
            key[0], key[1], type(mark_exc).__name__,
        )
        return False
    table.pop(key, None)
    _HEARTBEAT_LOGGER.warning(
        "OBSERVATION_BATCH_QUARANTINED thread=%s task=%s obs=%d reason=%s same_cause=%d total=%d",
        key[0], key[1], len(ids), decision.reason_code, state.same_cause_count, state.total_count,
    )
    try:
        queue_host_notice(scheduler.store, key[0], host_notice(
            WAKE_POISON_NOTICE_SOURCE, decision.reason_code,
            f"后台观察（{len(ids)} 条）连续失败，已停止重试并结案。原因码：{decision.reason_code}。",
        ), replace_same_code=True)
    except Exception as notice_exc:  # noqa: BLE001 - 提示写不进去不影响已结案
        _HEARTBEAT_LOGGER.warning(
            "OBSERVATION_QUARANTINE_NOTICE_FAILED thread=%s error_type=%s",
            key[0], type(notice_exc).__name__,
        )
    return True


def _observation_waits_for_linked_wake(
    store: object,
    observation: ObservationEvent,
) -> bool:
    """Keep one event on its durable wake lane until delivery succeeds.

    An observation is the fallback only when its paired wake is absent. If a
    transient channel failure leaves the wake pending, running the observation
    batch in parallel creates a second model turn, duplicates the report and
    can mark the observation handled before durable delivery succeeds.
    """

    wake_signal_id = str(getattr(observation, "wake_signal_id", "") or "").strip()
    if not wake_signal_id:
        return False
    loader = getattr(getattr(store, 'wakes', None), 'pending_one', None)
    if not callable(loader):
        return True
    try:
        return loader(wake_signal_id) is not None
    except Exception:
        # A temporarily unreadable wake ledger is not permission to fork a
        # second delivery path. Leave the observation pending for a later tick.
        return True


# LLM: policy 的 unknown 权威阻塞只暂停调度，不退休、不顺延；显式恢复后
# 原排期自然重新获得准入；临时供应错误只更新 scheduler 的共享内存冷却。回复提交留在 runtime，不复制最终正文。
# 函数用途: 消费本轮到期且拥有执行权的进度策略，收集结果供上层观察。
def _consume_due_policies(
    scheduler: BackgroundMainAgentScheduler,
    reports: list[BackgroundMainAgentReport],
    reported: set[str],
    current: float,
    *,
    target_thread_id: str = "",
) -> None:
    progress = scheduler.store.progress
    if target_thread_id:
        policies, load_errors = progress.list_report(enabled_only=True, thread_id=target_thread_id, due_before=current)
    else:
        enabled, load_errors = progress.list_report(enabled_only=True)
        policies = [policy for policy in enabled if policy.next_due_at <= current]
    scheduler.last_progress_policy_load_errors = load_errors
    scheduler.last_progress_policy_suppressed = []
    agent = getattr(scheduler.runtime, "agent", None)
    runnable, suppressed = _runnable_due_policies(
        scheduler.store, policies, now=current, agent=agent
    )
    scheduler.last_progress_policy_suppressed = _snooze_suppressed_policies(
        scheduler.store, suppressed, now=current, agent=agent
    )
    for policy in runnable:
        if policy.thread_id in reported:
            continue
        recovery_block = scheduler._recovery_guard.block_for_task(policy.task_id)
        if recovery_block is not None:
            _record_recovery_blocked_policy(scheduler, policy, recovery_block)
            continue
        report = consume_with_supply_guard(
            scheduler._supply_backoff,
            policy.thread_id,
            current,
            partial(scheduler._run_due_policy, policy, now=current),
            task_id=policy.task_id, notify=partial(_send_supply_notice, scheduler),
        )
        if report:
            reports.append(report)


def _planner_dir_stat_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    import stat as _stat

    from ..user_space import kept_files
    from .store_io import kept_dir_read_active

    if kept_dir_read_active(path):
        tok = kept_files.change_token(path)
        if tok is None:
            return None
        val = int(tok) + 1
        return (0, 1, 0, val, val)
    info = step_looks.entry(path)
    if info is None:  # 规划目录尚未创建时以缺失戳记为空状态，目录出生后转为非空即重扫。
        return None
    if not _stat.S_ISDIR(info.st_mode):
        return (-1, -1, -1, -1, -1)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _planner_regular_stat_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    import stat as _stat

    info = step_looks.entry(path)
    if info is None:  # 常规文件尚未创建或已移走时返回空戳记，文件出现即触发重扫。
        return None
    if not _stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return (-1, -1, -1, -1, -1)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _planner_stamps_trustworthy(stamps: tuple[tuple[int, int, int, int, int] | None, ...]) -> bool:
    from ..common.cache_freshness import cache_entry_trustworthy

    ago = step_looks.looked_ago_ns()
    return all(
        entry is None or (entry[0] != -1 and cache_entry_trustworthy(entry[3] + ago))
        for entry in stamps
    )


def _wake_queue_dir_stamps(wakes: WakeStore) -> tuple[tuple[int, int, int, int, int] | None, tuple[int, int, int, int, int] | None]:
    root = wakes.storage.wake_queue_dir
    return _planner_dir_stat_stamp(root / "urgent"), _planner_dir_stat_stamp(root / "normal")


def _observations_dir_has_no_shards(obs_dir: Path) -> bool:
    import os as _os

    try:
        with _os.scandir(obs_dir) as entries:
            for entry in entries:
                if entry.name.endswith(".jsonl"):
                    return False
    except FileNotFoundError:  # absent: 观察目录尚未创建说明物理上无任何分片。
        return True
    return True


# 进程内按运行库路径记录 wake_queue 提交修订号的最大常驻条目数。
# measured: 12-23 单机常驻活跃用户按 5,000 户计，8,192 个路径槽位覆盖全部加载用户且内存不足 1 MB。
_RUNTIME_WAKE_DB_REVISIONS_MAX_ENTRIES = 8192
_RUNTIME_WAKE_DB_REVISIONS_LOCK = __import__("threading").Lock()
_RUNTIME_WAKE_DB_REVISIONS: dict[Path, int] = {}
_RUNTIME_WAKE_LISTENER_INSTALLED = False


def _on_runtime_wake_db_changed(path: object, revision: int) -> None:
    key = Path(path)
    with _RUNTIME_WAKE_DB_REVISIONS_LOCK:
        if key in _RUNTIME_WAKE_DB_REVISIONS:
            del _RUNTIME_WAKE_DB_REVISIONS[key]
        _RUNTIME_WAKE_DB_REVISIONS[key] = int(revision)
        while len(_RUNTIME_WAKE_DB_REVISIONS) > _RUNTIME_WAKE_DB_REVISIONS_MAX_ENTRIES:
            del _RUNTIME_WAKE_DB_REVISIONS[next(iter(_RUNTIME_WAKE_DB_REVISIONS))]


def _ensure_runtime_wake_listener() -> None:
    global _RUNTIME_WAKE_LISTENER_INSTALLED
    if _RUNTIME_WAKE_LISTENER_INSTALLED:
        return
    from ..runtime_db.input_lifecycle import add_wake_listener

    with _RUNTIME_WAKE_DB_REVISIONS_LOCK:
        if not _RUNTIME_WAKE_LISTENER_INSTALLED:
            add_wake_listener(_on_runtime_wake_db_changed)
            _RUNTIME_WAKE_LISTENER_INSTALLED = True


def _runtime_wake_db_revision(path: Path) -> int:
    _ensure_runtime_wake_listener()
    with _RUNTIME_WAKE_DB_REVISIONS_LOCK:
        return _RUNTIME_WAKE_DB_REVISIONS.get(path, 0)


def _forget_runtime_wake_db_revision(path: Path) -> None:
    with _RUNTIME_WAKE_DB_REVISIONS_LOCK:
        _RUNTIME_WAKE_DB_REVISIONS.pop(path, None)


@dataclass(frozen=True, slots=True)
class _OwnerRuntimeDbTickStamp:
    db_path: Path | None
    db_stamp: tuple[tuple[int, int, int, int, int] | None, ...] | None
    db_present_and_trustworthy: bool
    runtime_mem_rev: int
    wakes_in_db: bool
    obs_in_db: bool


def _owner_runtime_db_tick_stamp(store: object) -> _OwnerRuntimeDbTickStamp:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import FAMILIES
    from .observation_index import (
        is_conv_table_marked,
        observations_table_marker,
        resolve_conv_db_scope,
    )

    storage = getattr(store, "storage", None)  # absent: custom test doubles may omit storage attribute
    root = getattr(storage, "root", None)  # absent: custom storage doubles may omit root attribute
    if not isinstance(root, Path):
        return _OwnerRuntimeDbTickStamp(None, None, False, 0, False, False)
    resolved = resolve_conv_db_scope(root)
    if resolved is None:
        return _OwnerRuntimeDbTickStamp(None, None, False, 0, False, False)
    owner_root, conv_scope = resolved
    db_path = kept_files.db_path_for_root(owner_root, "user")
    db_stamp = _kept_db_family_stamp(db_path)
    present_and_trustworthy = (
        db_stamp is not None
        and any(entry is not None for entry in db_stamp)
        and _planner_stamps_trustworthy(db_stamp)
    )
    mem_rev = _runtime_wake_db_revision(db_path)
    if conv_scope == "conversations":
        wake_fams = (FAMILIES["user_wake_urgent"], FAMILIES["user_wake_normal"])
    else:
        wake_fams = (FAMILIES["user_ws_wake_urgent"], FAMILIES["user_ws_wake_normal"])
    wakes_in_db = db_stamp is not None and db_stamp[0] is not None and all(
        kept_files.is_family_marked(owner_root, fam) for fam in wake_fams
    )
    obs_in_db = (
        db_stamp is not None
        and db_stamp[0] is not None
        and is_conv_table_marked(owner_root, observations_table_marker(conv_scope))
    )
    return _OwnerRuntimeDbTickStamp(
        db_path=db_path,
        db_stamp=db_stamp,
        db_present_and_trustworthy=present_and_trustworthy,
        runtime_mem_rev=mem_rev,
        wakes_in_db=wakes_in_db,
        obs_in_db=obs_in_db,
    )


def _gateway_ready_wakes(
    scheduler,
    limit,
    deadline,
    ready,
    *,
    tick_db: _OwnerRuntimeDbTickStamp | None = None,
):
    """优先核对本拍确认的唤醒。提示占满工位时下拍先还目录一页，避免普通唤醒饥饿。"""
    from ..runtime_errors import DataCorruptionError
    from ..scheduler.service import is_scheduler_run_wake

    wakes = scheduler.store.wakes
    is_wake_store = isinstance(wakes, WakeStore)
    db_info = tick_db if tick_db is not None else (_owner_runtime_db_tick_stamp(scheduler.store) if is_wake_store else None)
    use_db_stamp = bool(is_wake_store and db_info is not None and db_info.wakes_in_db)
    hints = scheduler.__dict__.get("_gateway_scheduler_wake_ids", ())
    page_due = scheduler.__dict__.get("_gateway_ready_page_due", False)
    existing_cursor = scheduler.__dict__.get("_gateway_ready_wake_cursor")
    if (is_wake_store and not hints and not page_due
            and (existing_cursor is None or existing_cursor.done)):
        clean_state = scheduler.__dict__.get("_gateway_wakes_clean_state")
        if clean_state is not None:
            if use_db_stamp:
                from .store_wakes import _kept_stamp_data_same

                assert db_info is not None
                if (
                    len(clean_state) == 4
                    and clean_state[0] == "db"
                    and clean_state[2] == db_info.runtime_mem_rev
                    and _kept_stamp_data_same(clean_state[3], db_info.db_stamp)
                    and wakes.planning_revision(db_stamp=db_info.db_stamp) == clean_state[1]
                ):
                    return
            elif (
                len(clean_state) == 2
                and wakes.planning_revision() == clean_state[0]
                and _wake_queue_dir_stamps(wakes) == clean_state[1]
            ):
                return

    seen = set()

    def directory():
        if time.monotonic() >= deadline:
            return
        cursor = scheduler.__dict__.get("_gateway_ready_wake_cursor")
        if cursor is None or cursor.done:
            cursor = wakes.planning_pending_cursor()
            if is_wake_store:
                if use_db_stamp:
                    assert db_info is not None
                    cursor._started_planning_revision = wakes.planning_revision(db_stamp=db_info.db_stamp)
                    post_open_stamp = (
                        wakes._kept_planning_state[0]
                        if wakes._kept_planning_state is not None
                        else db_info.db_stamp
                    )
                    cursor._started_db_stamp = (db_info.runtime_mem_rev, post_open_stamp)
                    cursor._started_dir_stamps = None
                else:
                    cursor._started_planning_revision = wakes.planning_revision()
                    cursor._started_dir_stamps = _wake_queue_dir_stamps(wakes)
                    cursor._started_db_stamp = None
                cursor._yielded_any = False
            scheduler._gateway_ready_wake_cursor = cursor
        # 提示已占的工位不可再次传给游标，免得提前移走来不及检查的普通唤醒。
        remaining = max(1, min(limit - len(ready), 16))
        for signal in cursor.page(limit=remaining, deadline=deadline):
            cursor._yielded_any = True
            scheduler._gateway_wakes_clean_state = None
            if signal.wake_signal_id not in seen:
                seen.add(signal.wake_signal_id)
                yield signal
        if (is_wake_store and cursor.done
                and not cursor.__dict__.get("_yielded_any", True)
                and not cursor.__dict__.get("had_read_error", True)
                and not scheduler.__dict__.get("_gateway_scheduler_wake_ids")):
            started_rev = cursor.__dict__.get("_started_planning_revision")
            if use_db_stamp:
                from .store_wakes import _kept_stamp_data_same

                assert db_info is not None
                started_db = cursor.__dict__.get("_started_db_stamp")
                after_stamp = _kept_db_family_stamp(db_info.db_path) if db_info.db_path is not None else None
                after_mem_rev = _runtime_wake_db_revision(db_info.db_path) if db_info.db_path is not None else 0
                if (
                    started_rev is not None
                    and started_db is not None
                    and started_db[0] == after_mem_rev
                    and _kept_stamp_data_same(started_db[1], after_stamp)
                    and after_stamp is not None
                    and any(entry is not None for entry in after_stamp)
                    and _planner_stamps_trustworthy(after_stamp)
                    and wakes.planning_revision(db_stamp=after_stamp) == started_rev
                ):
                    scheduler._gateway_wakes_clean_state = ("db", started_rev, after_mem_rev, after_stamp)
            else:
                started_stamps = cursor.__dict__.get("_started_dir_stamps")
                end_stamps = _wake_queue_dir_stamps(wakes)
                if (started_rev is not None
                        and started_stamps is not None
                        and wakes.planning_revision() == started_rev
                        and end_stamps == started_stamps
                        and _planner_stamps_trustworthy(end_stamps)):
                    scheduler._gateway_wakes_clean_state = (started_rev, end_stamps)

    page_first = scheduler.__dict__.pop("_gateway_ready_page_due", False)
    if page_first:
        yield from directory()
    for index, wake_id in enumerate(hints):
        if time.monotonic() >= deadline:
            break
        scheduler._gateway_scheduler_wake_ids = hints[index + 1:]
        if wake_id in seen:
            continue
        try:
            signal = wakes.pending_one(wake_id, deadline=deadline)
        except (OSError, ValueError, DataCorruptionError):
            continue  # 失效提示不接管原队列或消费资格。
        if signal is not None and signal.wake_signal_id == wake_id and is_scheduler_run_wake(signal):
            seen.add(wake_id)
            scheduler._gateway_wakes_clean_state = None
            scheduler._gateway_ready_page_due = True
            yield signal
    if not page_first and time.monotonic() < deadline:
        scheduler.__dict__.pop("_gateway_ready_page_due", None)
        yield from directory()


@contextmanager
def planning_busy_threads(scheduler, active_threads):
    """网关这一批不再派给正在执行的会话。只在本次就绪读取省去它们的准入查询。"""
    key = (_ready_background_thread_ids, id(scheduler))
    step_looks.look_again(key, lambda: frozenset(active_threads))
    try:
        yield
    finally:
        step_looks.forget(key)


# LLM: Ready-thread discovery may inspect durable sources but must not claim, consume, or run them;
# the per-thread execution lane remains authoritative; an admitted-thread limit skips lower-priority scans.
# 函数用途: 按持久 wake、observation 和到期 policy 找出后台会话，满额后立即停止后续扫描。
def _ready_background_thread_ids(
    scheduler: BackgroundMainAgentScheduler,
    *,
    current: float,
    limit: int = 0,
    deadline: float | None = None,
) -> tuple[str, ...]:
    ready: list[str] = []
    seen = set(step_looks.once((_ready_background_thread_ids, id(scheduler)), frozenset))

    def append(thread_id: object, task_id: object = "", *, retirement=False, wake=None) -> None:
        normalized = str(thread_id or "").strip()
        if not normalized or normalized in seen:
            return
        if limit > 0 and len(ready) >= limit:
            return
        if not retirement:
            if scheduler._recovery_guard.block_for_task(str(task_id or "").strip()) is not None:
                return
            if wake is not None:
                if not _wake_supply_ready(scheduler, wake, current):
                    return
            elif not scheduler._supply_backoff.should_attempt(
                normalized, current, task_id=task_id, notify=partial(_send_supply_notice, scheduler),
            ):
                return
        seen.add(normalized)
        ready.append(normalized)

    tick_db: _OwnerRuntimeDbTickStamp | None = None
    if deadline is None:
        signals = scheduler.store.wakes.pending(limit=0)
    else:
        tick_db = _owner_runtime_db_tick_stamp(scheduler.store)
        # 准备阶段的单次 I/O 可能越过截止点。只给唤醒补一个有界读片，观察和策略仍用原截止点。
        wake_deadline = max(deadline, time.monotonic() + STORAGE_LANE_SLICE_MS / 1000)
        signals = _gateway_ready_wakes(scheduler, limit, wake_deadline, ready, tick_db=tick_db)
    with user_input_lane_view():
        for signal in signals:
            if limit > 0 and len(ready) >= limit:
                break
            normalized = str(signal.thread_id or "").strip()
            if not normalized or normalized in seen:
                continue
            retirement = _is_legacy_audit_wake(signal)
            if not retirement and _wake_waits_this_tick(scheduler, signal, current):
                continue
            append(normalized, signal.root_task_id, retirement=retirement or _is_scheduler_attention_wake(signal),
                   wake=signal)
            if limit > 0 and len(ready) >= limit:
                return tuple(ready)
    if limit > 0 and len(ready) >= limit:
        return tuple(ready)
    if deadline is None:
        observations = scheduler.store.observations.unhandled_requiring_main(limit=0)
    elif time.monotonic() < deadline:
        from .observation_index import ObservationIndexIncomplete
        from .store_wakes import _kept_stamp_data_same

        obs_store = scheduler.store.observations
        is_obs_store = isinstance(obs_store, ObservationStore)
        if is_obs_store:
            install_observation_planner_notifier(obs_store)
        obs_in_db = bool(is_obs_store and tick_db is not None and tick_db.obs_in_db)
        after = scheduler.__dict__.get("_gateway_ready_observation_cursor")
        clean_obs = scheduler.__dict__.get("_gateway_obs_clean_state")
        if obs_in_db:
            assert tick_db is not None
            rev_before = obs_store.planning_revision(db_stamp=tick_db.db_stamp)
        else:
            rev_before = planning_dir_revision(obs_store.storage.observations_dir) if is_obs_store else 0
            dir_before = _planner_dir_stat_stamp(obs_store.storage.observations_dir) if is_obs_store else None
            journal_before = _planner_regular_stat_stamp(obs_store._index.journal_path) if is_obs_store else None
        if (
            is_obs_store
            and after is None
            and not scheduler.__dict__.get("_gateway_ready_observations_incomplete")
            and clean_obs is not None
            and (
                (
                    obs_in_db
                    and tick_db is not None
                    and len(clean_obs) == 4
                    and clean_obs[0] == "db"
                    and clean_obs[2] == tick_db.runtime_mem_rev
                    and _kept_stamp_data_same(clean_obs[3], tick_db.db_stamp)
                    and rev_before == clean_obs[1]
                )
                or (
                    not obs_in_db
                    and len(clean_obs) == 5
                    and rev_before == clean_obs[0]
                    and dir_before == clean_obs[1]
                    and journal_before == clean_obs[2]
                    and _kept_db_family_stamp(obs_store._index.path) == clean_obs[3]
                    and (tick_db.db_stamp if tick_db is not None else None) == clean_obs[4]
                )
            )
        ):
            observations = ()
        else:
            try:
                observations, cursor = obs_store.planning_pending_page(
                    limit=max(1, min(limit, 16)), after=after, deadline=deadline,
                )
            except ObservationIndexIncomplete:
                scheduler._gateway_obs_clean_state = None
                scheduler._gateway_ready_observations_incomplete = True
                if time.monotonic() < deadline:
                    _submit_observation_planning_repair(scheduler, after)
                observations = ()
            else:
                scheduler._gateway_ready_observations_incomplete = cursor is not None
                scheduler._gateway_ready_observation_cursor = cursor
                if is_obs_store and after is None and cursor is None and not observations:
                    if obs_in_db or (tick_db is not None and obs_store._index.is_runtime_db_backed()):
                        db_path = tick_db.db_path if tick_db is not None else None
                        after_db_stamp = _kept_db_family_stamp(db_path) if db_path is not None else None
                        after_mem_rev = _runtime_wake_db_revision(db_path) if db_path is not None else 0
                        if (
                            after_db_stamp is not None
                            and any(entry is not None for entry in after_db_stamp)
                            and _planner_stamps_trustworthy(after_db_stamp)
                            and ((rev_now := obs_store.planning_revision(db_stamp=after_db_stamp)) == rev_before
                                 or not obs_in_db)
                        ):
                            scheduler._gateway_obs_clean_state = ("db", rev_now, after_mem_rev, after_db_stamp)
                            if tick_db is not None and after_db_stamp != tick_db.db_stamp:
                                tick_db = replace(
                                    tick_db,
                                    db_stamp=after_db_stamp,
                                    db_present_and_trustworthy=True,
                                    runtime_mem_rev=after_mem_rev,
                                )
                        else:
                            scheduler._gateway_obs_clean_state = None
                    elif (
                        planning_dir_revision(obs_store.storage.observations_dir) == rev_before
                        and _observations_dir_has_no_shards(obs_store.storage.observations_dir)
                    ):
                        dir_after = _planner_dir_stat_stamp(obs_store.storage.observations_dir)
                        journal_after = _planner_regular_stat_stamp(obs_store._index.journal_path)
                        db_stamp = _kept_db_family_stamp(obs_store._index.path)
                        owner_db_after = (
                            _kept_db_family_stamp(tick_db.db_path)
                            if tick_db is not None and tick_db.db_path is not None
                            else None
                        )
                        if (dir_after == dir_before
                                and journal_after == journal_before
                                and db_stamp is not None
                                and any(entry is not None for entry in db_stamp)
                                and _planner_stamps_trustworthy((dir_after, journal_after, *db_stamp))):
                            scheduler._gateway_obs_clean_state = (
                                rev_before, dir_after, journal_after, db_stamp, owner_db_after,
                            )
                        else:
                            scheduler._gateway_obs_clean_state = None
                    else:
                        scheduler._gateway_obs_clean_state = None
                else:
                    scheduler._gateway_obs_clean_state = None
    else:
        return tuple(ready)
    for observation in observations:
        if limit > 0 and len(ready) >= limit:
            break
        normalized = str(observation.thread_id or "").strip()
        if not normalized or normalized in seen:
            continue
        retirement = _is_legacy_audit_event(observation.event_type, observation.metadata)
        if not retirement and _observation_waits_for_linked_wake(scheduler.store, observation):
            continue
        append(normalized, observation.root_task_id, retirement=retirement)
    if limit > 0 and len(ready) >= limit:
        return tuple(ready)
    if deadline is not None and time.monotonic() >= deadline:
        return tuple(ready)
    if deadline is None:
        enabled, _load_errors = scheduler.store.progress.list_report(enabled_only=True)
        due = [policy for policy in enabled if policy.next_due_at <= current]
    else:
        due = _gateway_due_progress_page(scheduler, current=current, deadline=deadline, tick_db=tick_db)
    runtime_obj = scheduler.runtime
    runtime_agent = runtime_obj.__dict__.get("agent") if "__dict__" in dir(runtime_obj) else None
    runnable, suppressed = _runnable_due_policies(
        scheduler.store,
        due,
        now=current,
        agent=runtime_agent,
    )
    for policy, reason in suppressed:
        if reason in _LEGACY_AUDIT_POLICY_REASONS:
            append(policy.thread_id, retirement=True)
    for policy in runnable:
        append(policy.thread_id, policy.task_id)
    return tuple(ready)


def _gateway_due_progress_page(
    scheduler,
    *,
    current,
    deadline,
    tick_db: _OwnerRuntimeDbTickStamp | None = None,
):
    import math as _math

    from ..common.cache_freshness import cache_entry_trustworthy
    from ..user_space.directory_paging import directory_page

    progress = scheduler.store.progress
    is_progress_store = isinstance(progress, ProgressStore)
    if is_progress_store:
        install_progress_planner_notifier(progress)
    root = progress.storage.root
    policies_dir = progress.storage.policies_dir
    parts = policies_dir.relative_to(root).parts
    pending = scheduler.__dict__.get("_gateway_ready_progress_names")
    position = scheduler.__dict__.get("_gateway_ready_progress_position") or {}
    db_pair = (tick_db.runtime_mem_rev, tick_db.db_stamp) if tick_db is not None else None
    if not pending:
        if is_progress_store and not position:
            start_rev = planning_dir_revision(policies_dir)
            start_stamp = _planner_dir_stat_stamp(policies_dir)
            if scheduler.__dict__.get("_gateway_progress_empty_state", ()) == (start_rev, start_stamp):
                return []
            idle_state = scheduler.__dict__.get("_gateway_progress_idle_state")
            if idle_state is not None:
                if len(idle_state) == 4:
                    saved_rev, saved_stamp, next_due_at, saved_db_pair = idle_state
                else:
                    saved_rev, saved_stamp, next_due_at = idle_state
                    saved_db_pair = db_pair
                from .store_wakes import _kept_stamp_data_same

                db_pair_same = (
                    saved_db_pair == db_pair
                    or (
                        saved_db_pair is not None
                        and db_pair is not None
                        and saved_db_pair[0] == db_pair[0]
                        and _kept_stamp_data_same(saved_db_pair[1], db_pair[1])
                    )
                )
                if (current < next_due_at
                        and db_pair_same
                        and start_rev == saved_rev
                        and start_stamp == saved_stamp):
                    return []
                scheduler._gateway_progress_idle_state = None
            scheduler._gateway_progress_sweep_start = (
                start_rev,
                start_stamp,
                _math.inf,
                db_pair,
            )
        names, next_pos, complete = directory_page(
            root, parts, position, 16, require_dir_fd=False,
        )
        scheduler._gateway_ready_progress_position = {} if complete else next_pos
        pending = [name for name in reversed(names) if name.endswith(".json")]
        if is_progress_store and not position and complete and not pending:
            # 一次列完、一条策略都没有：目录戳不动就还是没有，跟运行库写了什么无关，不必每拍再打开它。
            end_stamp = _planner_dir_stat_stamp(policies_dir)
            if (planning_dir_revision(policies_dir), end_stamp) == (start_rev, start_stamp) and (
                    end_stamp is None or cache_entry_trustworthy(end_stamp[3])):
                scheduler._gateway_progress_empty_state = (start_rev, start_stamp)
        scheduler._gateway_ready_progress_names = pending
    due = []
    sweep = scheduler.__dict__.get("_gateway_progress_sweep_start")
    while pending and time.monotonic() < deadline:
        policy_id = pending.pop()[:-5]
        policy = progress.load(policy_id)
        if policy is not None and policy.policy_id == policy_id and policy.enabled:
            if sweep is not None and policy.next_due_at < sweep[2]:
                sweep = (sweep[0], sweep[1], float(policy.next_due_at), sweep[3] if len(sweep) == 4 else db_pair)
                scheduler._gateway_progress_sweep_start = sweep
            if policy.next_due_at <= current:
                due.append(policy)
    if not pending and not scheduler.__dict__.get("_gateway_ready_progress_position"):
        sweep = scheduler.__dict__.pop("_gateway_progress_sweep_start", None)
        if is_progress_store and sweep is not None and not due:
            start_rev, start_stamp, min_due = sweep[0], sweep[1], sweep[2]
            start_db_pair = sweep[3] if len(sweep) == 4 else None
            end_stamp = _planner_dir_stat_stamp(policies_dir)
            if (planning_dir_revision(policies_dir) == start_rev
                    and end_stamp == start_stamp
                    and (end_stamp is None or cache_entry_trustworthy(end_stamp[3]))
                    and (tick_db is None or tick_db.db_stamp is None or tick_db.db_present_and_trustworthy)):
                scheduler._gateway_progress_idle_state = (start_rev, end_stamp, min_due, start_db_pair)
    return due


# LLM: 规划线程用（只读）：进程内重试节流、持久毒丸退避（与跳过阶段 wake_attempt_deferred 同一个"下次最早可试时间"）、
#   成功完成通知等待合批，任一成立这一拍就不为它排车道；和工作线程的跳过判定保持一致，避免空转排车道。
# 函数用途: 判断一条待处理唤醒这一拍是否还不能排后台车道。
def _wake_waits_this_tick(scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, current: float) -> bool:
    if _is_scheduler_attention_wake(signal):
        return current < scheduler._wake_retry_after.get(signal.wake_signal_id, 0.0) or wake_attempt_waiting(scheduler, signal, current)
    from .input_dependencies import task_has_waiting_input
    return (
        (signal.reason not in {'task_input_resolved', 'incoming_channel_message', 'session_message'} and task_has_waiting_input(scheduler.runtime.agent, signal.root_task_id))
        or current < scheduler._wake_retry_after.get(signal.wake_signal_id, 0.0)
        or wake_attempt_waiting(scheduler, signal, current)
        or _scheduled_wake_waits_for_user_turn(scheduler, signal, current)
        or _successful_completion_waiting_for_batch(scheduler, signal, current)
    )

# LLM: This mixin owns the public synchronous tick and Gateway's per-thread
# execution projection; maintenance implementation remains in the tick mixin below.
def _configured_runtime_channels(runtime: object | None) -> object | None:
    if runtime is None:
        return None
    current = getattr(runtime, "channels", None)
    if current is None or current is getattr(runtime, "_default_channels", None):
        return None
    return current


# 类用途: 把 owner 级后台消费拆成可独立运行的会话车道。
class _BackgroundSchedulerThreadLaneMixin:
    # LLM: Direct/CLI ticks retain synchronous all-thread behavior; Gateway uses
    # prepare_tick + ready_thread_ids + tick_thread to isolate independent sessions.
    # 函数用途: 同步处理当前 owner 的全部就绪后台事件。
    def tick(self, *, now: float | None = None) -> list[BackgroundMainAgentReport]:
        current = now if now is not None else __import__("time").time()
        token = _EXPLICIT_BACKGROUND_CLOCK.set(now is not None)
        try:
            with self._scheduler_sqlite_lane():
                self.prepare_tick(now=current)
                return self._consume_ready_sources(now=current)
        finally:
            _EXPLICIT_BACKGROUND_CLOCK.reset(token)

    @contextmanager
    def _scheduler_sqlite_lane(self):
        from ..scheduler.repository import SchedulerRepository

        # absent: 未装定时服务的后台运行时（或无仓库的宿主）没有 owner 数据库车道。
        repo = getattr(getattr(self, "scheduler_service", None), "repository", None)
        # absent: 没有持久目录的仓库不拥有 SQLite，保持原短连接路径。
        with sqlite_owner_lane(getattr(repo, "root", None)), ExitStack() as scope:
            if isinstance(repo, SchedulerRepository):
                scope.enter_context(repo.store_consumer_scope())
            yield

    # LLM: Preparation is model-free and is called only by the supervisor thread.
    # Gateway must disable inline orphan supervision because its independent
    # reconciler owns that potentially slow scan; direct schedulers retain it as
    # a crash-recovery fallback. All other durable enqueue work remains unchanged.
    # 函数用途: 在分会话并发前完成低频维护和到期入队；按宿主形态选择是否同步扫描孤儿。
    def _resolve_cached_process_root(self, agent: object) -> Path | None:
        from .process_events import _agent_process_root

        home = agent.__dict__.get("home_paths") if isinstance(agent, object) and "__dict__" in dir(agent) else None
        owner_key = home.owner_home_dir if home is not None and "owner_home_dir" in dir(home) else None
        ws_key = agent.__dict__.get("workspace_root") if home is not None else None
        cached = self.__dict__.get("_cached_process_root")
        if cached is not None and cached[0] == owner_key and cached[1] == ws_key:
            return cached[2]
        resolved = _agent_process_root(agent)
        self._cached_process_root = (owner_key, ws_key, resolved)
        return resolved

    def _reconcile_process_completions_step(self, *, deadline: float | None = None) -> None:
        import os as _os

        from .process_events import reconcile_process_completions

        agent = self.runtime.agent
        agent_vars = agent.__dict__ if "__dict__" in dir(agent) else {}
        if (deadline is not None
                and self.__dict__.get("_process_completions_checked", False)
                and agent_vars.get("_process_completion_sweep") is None):
            idle_stamp = self.__dict__.get("_process_completions_idle_stamp")
            if idle_stamp is not None:
                process_root = self._resolve_cached_process_root(agent)
                if process_root is not None:
                    kind, saved_stamp = idle_stamp
                    cur_stamp = _planner_dir_stat_stamp(process_root)
                    if (kind == "absent" and cur_stamp is None) or (kind == "empty" and cur_stamp == saved_stamp):
                        return
                self._process_completions_idle_stamp = None
        resume_kwargs = {} if deadline is None else {"deadline": deadline}
        reconcile_process_completions(agent, **resume_kwargs)
        self._process_completions_checked = True
        if deadline is not None and agent_vars.get("_process_completion_sweep") is None:
            process_root = self._resolve_cached_process_root(agent)
            if process_root is None or agent_vars.get("_process_completion_rest") is not None:
                self._process_completions_idle_stamp = None
                return
            stamp = _planner_dir_stat_stamp(process_root)
            if stamp is None:
                self._process_completions_idle_stamp = ("absent", None)
                return
            has_json = False
            try:
                with _os.scandir(process_root) as entries:
                    for entry in entries:
                        if entry.name.endswith(".json") and not entry.name.startswith("."):
                            has_json = True
                            break
            except OSError:  # absent: 子进程会话目录并发移除或暂不可读时不建立空目录证明，下拍重新扫描。
                self._process_completions_idle_stamp = None
                return
            if not has_json and _planner_dir_stat_stamp(process_root) == stamp:
                self._process_completions_idle_stamp = ("empty", stamp)
            else:
                self._process_completions_idle_stamp = None

    def prepare_tick(
        self,
        *,
        now: float | None = None,
        include_orphan_supervision: bool = True,
        deadline: float | None = None,
    ) -> None:
        current = now if now is not None else __import__("time").time()
        # 带 deadline 的 Gateway 规划拍把同一预算交给唤醒对账，让它分片推进；无 deadline 的直接调度器保持原单次全量。
        resume_kwargs = {} if deadline is None else {"deadline": deadline}
        operations = [
            ("process_completions", lambda: self._reconcile_process_completions_step(**resume_kwargs)),
            ("collaboration_cases", lambda: self._process_collaboration_cases(now=current, **resume_kwargs)),
        ]
        if include_orphan_supervision:
            operations.extend((("ledger_gc", lambda: self._maybe_gc_ledger(now=current)),
                               ("orphan_supervision", lambda: _maybe_supervise_orphans(self, current))))
        operations.extend((
            ("scheduler_runs", lambda: self._advance_scheduler_runs_step(now=current, **resume_kwargs)),
            ("orphaned_attempts", lambda: self._reclaim_orphaned_attempts(now=current, **resume_kwargs)),
            ("task_resume_wakes", lambda: self._enqueue_unfinished_task_resume_wakes(now=current, **resume_kwargs)),
            ("learning_wakes", lambda: self._repair_completed_task_learning_wakes(**resume_kwargs)),
        ))
        # RF-W3：逐步骤记录本次调用实际执行的耗时（毫秒），Gateway 据此按名字打 GATEWAY_PREPARE_OPERATION_SLOW；只做观测。
        timings: list[tuple[str, float]] = []
        self._last_prepare_timings = ()

        def run(name: str, operation) -> None:
            started = time.monotonic()
            try:
                operation()
            finally:
                timings.append((name, round((time.monotonic() - started) * 1000.0, 3)))
                self._last_prepare_timings = tuple(timings)

        if deadline is None:
            for name, operation in operations:
                run(name, operation)
            return
        # 原准备步骤保持顺序。预算穿越发生在单个存储操作内部时，
        # 记住后继步骤，下一拍继续，避免慢步骤反复占用整个 owner 窗口。
        position = self.__dict__.get("_gateway_prepare_position", 0)
        if position == len(operations):
            self._gateway_prepare_position = 0
            return  # 至少留一拍给同 owner 的 ready 读取。
        while position < len(operations) and time.monotonic() < deadline:
            name, operation = operations[position]
            position += 1
            self._gateway_prepare_position = position
            run(name, operation)
        if position == len(operations) and time.monotonic() < deadline:
            self._gateway_prepare_position = 0

    # LLM: Gateway 规划拍把本 owner 的调度拍交给有界后台池里的调度车道（与学习修复同一注入方式），规划线程不再串行承担各 owner 的账本写；
    #   直接调度器和未注入的宿主仍在本拍内同步推进原分片。
    # 函数用途: 推进或提交本 owner 的调度拍分片。
    def _advance_scheduler_runs_step(self, *, now: float, deadline: float | None = None) -> None:
        if deadline is None:
            self._enqueue_scheduler_runs(now=now)
            return
        submit = self.__dict__.get("_gateway_submit_scheduler_lane")
        if submit is None or not submit(self, now):
            self._enqueue_scheduler_runs(now=now, deadline=deadline)

    def _learning_tasks_dir(self) -> Path | None:
        storage = self.store.__dict__.get("storage") if isinstance(self.store, object) and "__dict__" in dir(self.store) else None
        if isinstance(storage, ConversationStorage):
            return storage.session_tasks_dir
        return None

    def _repair_completed_task_learning_wakes(self, *, deadline: float | None = None):
        from .session_tasks import completed_learning_repair_due

        agent = self.runtime.agent
        agent_vars = agent.__dict__ if "__dict__" in dir(agent) else {}
        tasks_dir = self._learning_tasks_dir() if deadline is not None else None
        if (deadline is not None
                and tasks_dir is not None
                and self.__dict__.get("_learning_repair_checked", False)
                and not agent_vars.get("_completion_repair_pending")
                and agent_vars.get("_completion_bounded_repair_cursor") is None):
            current_stamp = _planner_dir_stat_stamp(tasks_dir)
            if current_stamp is None and self.__dict__.get("_learning_repair_idle_stamp") is None:
                return
            if current_stamp is not None and not completed_learning_repair_due(agent):
                return
            self._learning_repair_checked = False
            self._learning_repair_idle_stamp = None
        submit = self.__dict__.get("_gateway_submit_learning_repair")
        if deadline is not None and submit is not None:
            submit(self, deadline)
            return
        self._run_completed_task_learning_repair(deadline=deadline)

    def _run_completed_task_learning_repair(self, *, deadline: float | None):
        from .session_tasks import repair_pending_completed_task_learning_wakes

        tasks_dir = self._learning_tasks_dir() if deadline is not None else None
        stamp_before = _planner_dir_stat_stamp(tasks_dir) if tasks_dir is not None else None
        completed = False
        try:
            options = {} if deadline is None else {"deadline": deadline}
            repair_pending_completed_task_learning_wakes(self.runtime.agent, **options)
            completed = True
        except BlockingIOError as exc:  # keep: 这个人的库这一刻正有人在写，这一片让开，下一轮从原处接着补
            logging.getLogger(__name__).info("原完成任务的学习唤醒让给正在写库的人，下一轮再补：%s", exc.strerror)
        except Exception:
            logging.getLogger(__name__).exception("原完成任务的学习唤醒发布待重试")
        if completed and deadline is not None and tasks_dir is not None:
            agent = self.runtime.agent
            agent_vars = agent.__dict__ if "__dict__" in dir(agent) else {}
            if (not agent_vars.get("_completion_repair_pending")
                    and agent_vars.get("_completion_bounded_repair_cursor") is None):
                stamp_after = _planner_dir_stat_stamp(tasks_dir)
                if stamp_before is None and stamp_after is None:
                    self._learning_repair_idle_stamp = None
                    self._learning_repair_checked = True
                elif (stamp_after is not None
                      and stamp_after == stamp_before
                      and agent_vars.get("_completion_empty_page") is not None):
                    self._learning_repair_idle_stamp = stamp_after
                    self._learning_repair_checked = True

    def has_ready_wake(self, *, now: float) -> bool:
        """独立服务休眠期间只探测一页；完整消费仍由下一调度拍负责。"""
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0
        cursor = self.store.wakes.planning_pending_cursor()
        try:
            with user_input_lane_view():
                for signal in cursor.page(limit=16, deadline=deadline):
                    if time.monotonic() >= deadline:
                        break
                    if _is_legacy_audit_wake(signal):
                        return True
                    if _is_scheduler_attention_wake(signal):
                        if not _wake_waits_this_tick(self, signal, now):
                            return True
                        continue
                    if (not _wake_waits_this_tick(self, signal, now)
                            and self._recovery_guard.block_for_task(signal.root_task_id) is None
                            and _wake_supply_ready(self, signal, now)):
                        return True
            return False
        finally:
            cursor.close()

    # LLM: This read-only plan exposes conversation identities, never model content
    # or a second scheduling authority; durable claims still decide who executes.
    # 函数用途: 给单 Gateway 列出可独立提交的会话车道。
    def ready_thread_ids(
        self,
        *,
        now: float | None = None,
        limit: int = 0,
        deadline: float | None = None,
    ) -> tuple[str, ...]:
        current = now if now is not None else __import__("time").time()
        return _ready_background_thread_ids(self, current=current, limit=max(0, int(limit)), deadline=deadline)

    # 函数用途: 只有各步骤上次都已收尾且本次仍未到期，才允许网关略过整轮空规划。
    def gateway_step_idle(self, now: float) -> bool:
        from ..collaboration.coordinator import CollaborationCoordinatorPolicy
        from .session_tasks import completed_learning_repair_due

        state = self.__dict__
        if (self.gateway_ready_planning_incomplete()
                or state.get("_orphan_reclaim_future") is not None or state.get("_orphan_reclaim_sweep") is not None
                or state.get("_wake_reconcile_job") is not None
                or "_orphan_reclaim_last_at" not in state or "_wake_reconcile_last_at" not in state
                or now - self._orphan_reclaim_last_at >= _ORPHAN_RECLAIM_INTERVAL_SECONDS
                or now - self._wake_reconcile_last_at >= _WAKE_RECONCILE_INTERVAL_SECONDS):
            return False
        queue = self._runtime_wake_idle_state
        if (queue is None or now >= queue[2] or not self._process_completions_checked
                or self._process_completions_idle_stamp is None or not self._learning_repair_checked
                or state.get("_gateway_ready_observation_cursor") is not None
                or "_gateway_progress_empty_state" not in state):
            return False
        agent = self.runtime.agent
        if (vars(agent).get("_process_completion_sweep") is not None or vars(agent).get("_completion_repair_pending")
                or vars(agent).get("_completion_bounded_repair_cursor") is not None):
            return False
        tick = _owner_runtime_db_tick_stamp(self.store)
        if (not tick.db_present_and_trustworthy or not tick.wakes_in_db or not tick.obs_in_db
                or queue != (tick.db_path, tick.runtime_mem_rev, queue[2], tick.db_stamp)
                or agent.subagents.runtime_db.db_path != tick.db_path):
            return False
        for source, clean in ((self.store.wakes, state.get("_gateway_wakes_clean_state")),
                              (self.store.observations, self._gateway_obs_clean_state)):
            if clean != ("db", source.planning_revision(db_stamp=tick.db_stamp), tick.runtime_mem_rev, tick.db_stamp):
                return False
        policies = self.store.progress.storage.policies_dir
        progress = (planning_dir_revision(policies), _planner_dir_stat_stamp(policies))
        if progress != self._gateway_progress_empty_state:
            return False
        process = self._resolve_cached_process_root(agent)
        tasks = self._learning_tasks_dir()
        if process is None or tasks is None:
            return False
        process_stamp = _planner_dir_stat_stamp(process)
        if (process_stamp != self._process_completions_idle_stamp[1]
                or not _planner_stamps_trustworthy((process_stamp, progress[1]))):
            return False
        if _planner_dir_stat_stamp(tasks) is None:
            if self._learning_repair_idle_stamp is not None:
                return False
        elif completed_learning_repair_due(agent):
            return False
        if self.collaboration_store is not None and self.collaboration_store.has_collaborated():
            policy = CollaborationCoordinatorPolicy()
            limits = policy.urgent_min_evidence_packets, policy.normal_min_evidence_packets
            if not self.collaboration_store.history_index.coordinator_can_skip_tick(now=now, limits=limits):
                return False
        return self.scheduler_service is None or self.scheduler_service.tick_slice_idle(now=now)

    def gateway_ready_planning_incomplete(self) -> bool:
        cursor = self.__dict__.get("_gateway_ready_wake_cursor")
        reconcile = self.__dict__.get("_wake_reconcile_job")
        service = self.__dict__.get("scheduler_service")
        scheduler_pending = service.tick_slice_pending if service is not None and "tick_slice_pending" in dir(service) else None
        return (bool(self.__dict__.get("_gateway_prepare_position", 0))
                or (callable(scheduler_pending) and scheduler_pending())
                or (reconcile is not None and reconcile.future.done())
                or self.__dict__.get("_wake_reconcile_retry", False)
                or bool(self.__dict__.get("_gateway_scheduler_wake_ids", ()))
                or bool(self.__dict__.get("_gateway_ready_page_due", False))
                or (cursor is not None and not cursor.done)
                or self.__dict__.get("_gateway_ready_observations_incomplete", False)
                or bool(self.__dict__.get("_gateway_ready_progress_names", ()))
                or bool(self.__dict__.get("_gateway_ready_progress_position", None)))

    def close_gateway_ready_planning(self) -> None:
        from ..runtime_db.repository import RuntimeRepository

        job = self.__dict__.pop("_wake_reconcile_job", None)
        if job is not None:
            job.future.cancel()
        self.__dict__.pop("_wake_reconcile_retry", None)
        cursor = self.__dict__.get("_gateway_ready_wake_cursor")
        if cursor is not None:
            cursor.close()
            self._gateway_ready_wake_cursor = None
        self.__dict__.pop("_gateway_scheduler_wake_ids", None)
        self.__dict__.pop("_gateway_ready_page_due", None)
        self._gateway_wakes_clean_state = None
        self._gateway_obs_clean_state = None
        self._gateway_progress_idle_state = None
        self.__dict__.pop("_gateway_progress_empty_state", None)
        self._runtime_wake_idle_state = None
        self._learning_repair_checked = False
        self._learning_repair_idle_stamp = None
        self._process_completions_checked = False
        self._process_completions_idle_stamp = None
        self.__dict__.pop("_gateway_progress_sweep_start", None)
        self._gateway_ready_observation_cursor = None
        self._gateway_ready_observations_incomplete = False
        self._gateway_ready_progress_names = []
        self._gateway_ready_progress_position = {}
        storage = self.store.__dict__.get("storage") if isinstance(self.store, object) and "__dict__" in dir(self.store) else None
        if isinstance(storage, ConversationStorage):
            forget_planning_dir_revision(storage.wake_queue_dir)
            forget_planning_dir_revision(storage.observations_dir)
            forget_planning_dir_revision(storage.policies_dir)
        runtime_obj = self.__dict__.get("runtime")
        agent = runtime_obj.__dict__.get("agent") if runtime_obj is not None and "__dict__" in dir(runtime_obj) else None
        subagents = agent.__dict__.get("subagents") if agent is not None and "__dict__" in dir(agent) else None
        repo = subagents.__dict__.get("runtime_db") if subagents is not None and "__dict__" in dir(subagents) else None
        if isinstance(repo, RuntimeRepository):
            _forget_runtime_wake_db_revision(repo.db_path)

    # LLM: One worker may consume only one durable thread; its existing run claim
    # serializes foreground, wake, policy, and scheduled continuations for that thread.
    # 函数用途: 处理一个会话的后台事件，不阻塞同 owner 的其它会话。
    def tick_thread(
        self,
        thread_id: str,
        *,
        now: float | None = None,
    ) -> list[BackgroundMainAgentReport]:
        normalized = str(thread_id or "").strip()
        if not normalized:
            return []
        from ..runtime_db.schema import parked_runtime_connection_reuse

        current = now if now is not None else __import__("time").time()
        token = _EXPLICIT_BACKGROUND_CLOCK.set(now is not None)
        try:
            # 仅复用短借用；领取事务仍独立，模型/工具长等待沿用既有闲置连接释放点。
            with parked_runtime_connection_reuse(), self._scheduler_sqlite_lane():
                return self._consume_ready_sources(now=current, target_thread_id=normalized)
        finally:
            _EXPLICIT_BACKGROUND_CLOCK.reset(token)

    # LLM: Consumption order stays wake -> observation -> policy, while an optional
    # thread filter turns the former owner-wide loop into a 会话运行时 session lane.
    # 函数用途: 按既有优先级消费全部来源，或只消费指定会话。
    def _consume_ready_sources(
        self,
        *,
        now: float,
        target_thread_id: str = "",
    ) -> list[BackgroundMainAgentReport]:
        reports: list[BackgroundMainAgentReport] = []
        reported = _consume_pending_wake_signals(
            self,
            reports,
            now,
            target_thread_id=target_thread_id,
        )
        if current_slice_stopping() or current_slice_restart_parked():
            return reports
        _consume_observation_batches(
            self,
            reports,
            reported,
            now,
            target_thread_id=target_thread_id,
        )
        _consume_due_policies(
            self,
            reports,
            reported,
            now,
            target_thread_id=target_thread_id,
        )
        return reports


# LLM: 维护与恢复不运行模型；便宜检查只复用内容或只读探针，实际唤醒仍调用原消费/回收/调度事务。
# 类用途: 管理后台调度的维护、恢复和持久入队。
class _BackgroundSchedulerTickMixin:
    """Tick maintenance and durable scheduling helpers."""

    def _maybe_gc_ledger(self, *, now: float) -> None:
        """独立调度沿原owner维护入口续作；Gateway由其独立维护lane推进。"""
        from ..user_space.owner_maintenance import maybe_run_cli_owner_maintenance

        try:
            maybe_run_cli_owner_maintenance(self.runtime.agent, now=now)
        except Exception:  # noqa: BLE001 - 增强维护失败不阻断正常调度
            return

    def _process_collaboration_cases(self, *, now: float, deadline: float | None = None) -> None:
        if self.collaboration_store is None:
            return
        from ..collaboration import CollaborationCoordinator

        CollaborationCoordinator(
            store=self.collaboration_store, conversation_store=self.store
        ).tick(now=now, deadline=deadline)

    def _reclaim_orphaned_attempts(self, *, now: float, deadline: float | None = None) -> None:
        """R1-03 孤儿 attempt 兜底：锁过期超宽限且 run 非终态 → 按矩阵收口。

        低频（tick ~2min 一次，这里每 5 分钟一趟）——正常 worker 每工具轮
        续租，孤儿 = 崩溃/kill 遗留（kill-9 后旧锁残留，锁过期+持主判死
        才可接管）。reclaim 内部有副作用门（有外部副作用且无 effect_key →
        停手交人工，fail-closed），普通 wake tick 绝不构成绕过。
        """
        home = getattr(getattr(self, "runtime", None), "agent", None)
        owner_home = getattr(getattr(home, "home_paths", None), "owner_home_dir", None)
        if not owner_home:
            return
        if deadline is not None:
            self._advance_orphan_reclaim(Path(owner_home), now=now, deadline=deadline)
            return
        if now - getattr(self, "_orphan_reclaim_last_at", 0.0) < _ORPHAN_RECLAIM_INTERVAL_SECONDS:
            return
        self._orphan_reclaim_last_at = now
        try:
            from ..owner_wake_discovery import _runtime_repo_for_owner

            repo = _runtime_repo_for_owner(Path(owner_home))
            if repo is not None:
                for attempt in repo.find_orphaned_attempts(now=now):
                    _settle_orphan_attempt(repo, str(attempt["attempt_id"]))
        except Exception:
            _HEARTBEAT_LOGGER.warning("orphan reclaim scan failed", exc_info=True)

    def _advance_orphan_reclaim(self, owner_home: Path, *, now: float, deadline: float) -> None:
        future = getattr(self, "_orphan_reclaim_future", None)
        if future is not None:
            if not future.done():
                return
            self._orphan_reclaim_future = None
            try:
                self._orphan_reclaim_sweep = job_result(future)
            except Exception:
                self._orphan_reclaim_sweep = None
                _HEARTBEAT_LOGGER.warning("orphan reclaim scan failed", exc_info=True)
            # 只接收结果；新分片在下拍与其他 owner 一起竞争工位。
            return
        sweep = getattr(self, "_orphan_reclaim_sweep", None)
        if sweep is None and now - getattr(self, "_orphan_reclaim_last_at", 0.0) < _ORPHAN_RECLAIM_INTERVAL_SECONDS:
            return
        budget = deadline - time.monotonic()
        if budget <= 0 or not _ORPHAN_RECLAIM_SLOT.acquire(blocking=False):
            return
        agent = getattr(getattr(self, "runtime", None), "agent", None)
        subagents = getattr(agent, "subagents", None)
        # 没有子代理工作区时保持原三参调用，只回收孤儿 attempt。
        extra = () if subagents is None else (
            subagents, getattr(getattr(agent, "config", None), "lease_stale_without_heartbeat_seconds", None))
        try:
            future = submit_maintenance_slice(
                _run_orphan_reclaim_slice, (owner_home, sweep or _OrphanReclaimSweep(now), budget, *extra),
            )
        except Exception:
            _ORPHAN_RECLAIM_SLOT.release()
            _HEARTBEAT_LOGGER.warning("orphan reclaim submit failed", exc_info=True)
            return
        self._orphan_reclaim_future = future
        if sweep is None:
            self._orphan_reclaim_last_at = now
        future.add_done_callback(lambda _: _ORPHAN_RECLAIM_SLOT.release())

    # LLM: 合并探针为假才跳过本拍回收与消费，缺失/错误走原步骤；低频三源对账不受开关影响。
    #   RF-W3：带 deadline（Gateway 规划拍）时低频对账改走两段式作业 _advance_wake_reconcile，发现段不在本线程跑；
    #   不带 deadline 的直接调度器逐拍在调用线程续扫。
    # 函数用途: 消费实时到期唤醒并定期补齐未完成任务的闹钟，不延迟原提交或取消。
    def _enqueue_unfinished_task_resume_wakes(self, *, now: float, deadline: float | None = None) -> None:
        """扫描治理(2026-08-17 owner 拍板): 热层消费到期字条 + 低频三源对账。

        热层(每 tick): pop wake_queue 到期行(索引查询, 不翻任务目录)——每行
        先核线程档案(thread_for_task), 档案在 → raise_wake_signal 唤醒; 不在
        → 任务已终结, 清字条不唤醒。唤醒即清行(一次性闹钟; 执行链本身有
        claim/lease/orphan 兜底)。

        低频兜底(每 _WAKE_RECONCILE_INTERVAL_SECONDS): unfinished_task_ids
        三源全量对账一次——未完成任务没字条 → upsert(冷却后到期); 字条在但
        任务已终结 → 清字条(僵尸不累积)。

        WK-INT: 每 tick 先回收 lease 过期的 claimed 字条(崩溃/卡死恢复)。
        """
        agent = getattr(getattr(self, "runtime", None), "agent", None)
        if self._wake_queue_might_have_work(agent, now=now):
            self._reclaim_expired_wake_leases(now=now)
            self._consume_due_wake_queue(now=now)
        if deadline is not None:
            self._advance_wake_reconcile(now=now, deadline=deadline)
            return
        last = getattr(self, "_wake_reconcile_last_at", 0.0)
        if (self.__dict__.get("_wake_reconcile_scan") is not None
                or self.__dict__.get("_wake_reconcile_retry", False)
                or now - last >= _WAKE_RECONCILE_INTERVAL_SECONDS):
            self._reconcile_wake_queue(now=now)


    # LLM: E10 一期候选①: 一条只读合并探针判断 wake_queue 有没有 reclaim/pop 该处理的行;
    #   为假才允许跳过两个写事务(判据与写操作条件逐字相同, 下一拍再看, 不漏)。
    #   repo 缺失/不支持/报错一律返回 True(回退原两步), 宁多查不漏查。
    # 函数用途: 判断本拍是否需要执行 wake 回收与消费两步。
    def _wake_queue_might_have_work(self, agent: object, *, now: float) -> bool:
        import sqlite3

        from ..runtime_db.repository import RuntimeRepository

        repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)  # absent: 无子代理运行时或运行库的轻量宿主沿原全检查分支处理。
        if isinstance(repo, RuntimeRepository):
            state = self.__dict__.get("_runtime_wake_idle_state")
            rev_before = _runtime_wake_db_revision(repo.db_path)
            try:
                stamp_before = _kept_db_family_stamp(repo.db_path)
                if state is not None:
                    saved_path, saved_rev, next_due_at, saved_stamp = state
                    if (saved_path == repo.db_path and rev_before == saved_rev
                            and now < next_due_at and stamp_before == saved_stamp):
                        return False
                    self._runtime_wake_idle_state = None
                ready_at = repo.runtime_wake_deadline_for_discovery(now=now, deadline=None)
            except (sqlite3.Error, OSError):  # keep: WAKE_QUEUE_DEADLINE_PROBE_FALLBACK；运行库只读探针报错时退回原回收消费两步不丢字条。
                _HEARTBEAT_LOGGER.warning(
                    "wake queue deadline probe failed; falling back to full checks", exc_info=True
                )
                return True
            if ready_at is not None and ready_at <= now:
                return True
            next_due = __import__("math").inf if ready_at is None else float(ready_at)
            stamp = _kept_db_family_stamp(repo.db_path)
            if (stamp is not None and stamp == stamp_before
                    and _planner_stamps_trustworthy(stamp)
                    and _runtime_wake_db_revision(repo.db_path) == rev_before):
                self._runtime_wake_idle_state = (repo.db_path, rev_before, next_due, stamp)
            return False
        if repo is None or not callable(getattr(repo, "wakes_need_attention", None)):  # absent: 替身仓库未实现合并探针时退回原两步回收与消费。
            return True
        try:
            return bool(repo.wakes_need_attention(now=now))
        except Exception:
            _HEARTBEAT_LOGGER.warning(
                "wake queue attention probe failed; falling back to full checks", exc_info=True
            )
            return True


    def _reclaim_expired_wake_leases(self, *, now: float) -> None:
        """WK-INT: 回收 lease 过期的 claimed 字条(崩溃/卡死恢复, 回 pending 重试)。"""
        try:
            agent = getattr(getattr(self, "runtime", None), "agent", None)
            repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
            if repo is None or not callable(getattr(repo, "reclaim_expired_wakes", None)):
                return
            reclaimed = repo.reclaim_expired_wakes(now=now)
            if reclaimed:
                _HEARTBEAT_LOGGER.info("wake lease reclaim: %s", reclaimed)
        except Exception:
            _HEARTBEAT_LOGGER.warning("wake lease reclaim scan failed", exc_info=True)

    # LLM: 沿索引认领单行，在同一 claim CAS 内核对租约；旧消费者不能删除或延迟新排入的字条。
    # 函数用途: 消费当前owner到期字条，发布原会话Wake或结算准确输入期限。
    def _consume_due_wake_queue(self, *, now: float) -> None:
        """热层: 到期字条 → 核档案 → 唤醒/结算。

        WK-INT(2026-08-20): 状态机化——claim(带 lease) → 执行 → 成功
        complete / 失败 release(带退避重试)。wake 不再"pop 即没"：
        - 转换失败 → 退回 pending，持久损坏按有上限的退避重试
        - 进程崩溃 → lease 过期由 _reclaim_expired_wake_leases 回收重试
        - 429 由调用方以更长 retry_after release(冻结不丢)
        """
        try:
            agent = getattr(getattr(self, "runtime", None), "agent", None)
            repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
            if repo is None or not callable(getattr(repo, "pop_due_wakes", None)):
                return
            from .input_dependencies import input_dependency_access
            from .runtime_wake import consume_runtime_wake

            for wake in repo.pop_due_wakes(now=now, limit=64):
                task_id = str(wake.get("root_task_id") or "").strip()
                wake_id = str(wake.get("wake_id") or "").strip()
                if not task_id or not wake_id:
                    continue
                try:
                    consume_runtime_wake(input_dependency_access(agent),wake,now=now,
                        complete=lambda:repo.settle_runtime_wake(wake),task_link_status=self._task_link_status)
                except Exception as exc:
                    _defer_runtime_wake_failure(repo, wake, exc, now=now)
        except Exception:
            _HEARTBEAT_LOGGER.warning("wake queue consume scan failed", exc_info=True)

    def _reconcile_wake_queue(self, *, now: float) -> None:
        """直接调度器同步推进一片发现，扫描不完整时保留已有字条。"""
        scan = self.__dict__.pop("_wake_reconcile_scan", None)
        self.__dict__.pop("_wake_reconcile_retry", None)
        try:
            context = self._wake_reconcile_context()
            if context is None:
                return
            agent, repo, _owner_home, _tasks_dir = context
            if scan is not None and scan[0].context == context:
                work, cursor = scan
            else:
                work, cursor = self._wake_reconcile_start(context, now), None
            receipt = _scan_wake_reconcile(work, cursor)
            if not receipt.complete and receipt.cursor is not None:
                self._wake_reconcile_scan = (work, receipt.cursor)
                return
            snapshot = self._wake_reconcile_result(work, receipt, now)
            if snapshot is None:
                return
        except Exception:
            _HEARTBEAT_LOGGER.warning("wake queue reconcile failed", exc_info=True)
            return
        for task_id in snapshot.candidates:
            self._reconcile_wake_candidate_safely(agent, repo, task_id, snapshot, now=now)

    # 函数用途: 取低频对账需要的 agent、wake 字条仓库、owner 目录与会话关联目录；缺任一必要件返回 None（本轮不对账）。
    def _wake_reconcile_context(self):
        agent = getattr(getattr(self, "runtime", None), "agent", None)
        owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
        repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
        if not owner_home or repo is None or not callable(getattr(repo, "upsert_wake", None)):
            return None
        tasks_dir = getattr(getattr(getattr(agent, "conversation_store", None), "storage", None), "tasks_dir", None)
        return agent, repo, owner_home, tasks_dir

    # 函数用途: 冻结本轮时刻，所有续片共用同一份待核字条。
    def _wake_reconcile_start(self, context, now):
        from ..owner_wake_discovery import WakeReconcileQueue

        self._wake_reconcile_last_at = now
        return _WakeReconcileWork(context, WakeReconcileQueue(Path(context[2]).absolute(), now))

    # 函数用途: 两个调度入口共用完成条件，记录仍需按名复核的未结任务。
    def _wake_reconcile_result(self, work, receipt, now):
        # absent: 完整回执可以不带提前停止原因，此时不用安排下一拍重试。
        reason = getattr(receipt, "stop_reason", None)
        swept = work.queue.finish()
        self._wake_reconcile_retry = reason in _WAKE_RECONCILE_RETRY_REASONS and not (swept and reason == "source_changed")
        if not receipt.complete:
            self._wake_reconcile_last_at = now
            if reason not in _WAKE_RECONCILE_PARTIAL_REASONS or not receipt.task_ids:
                return None
        return _wake_reconcile_snapshot(work, receipt)

    def _advance_wake_reconcile(self, *, now: float, deadline: float) -> None:
        context = self._wake_reconcile_context()
        job = self.__dict__.get("_wake_reconcile_job")
        if job is not None and job.work.context != context:
            job.future.cancel()
            self._wake_reconcile_job = None
            job = None
        if context is None:
            self.__dict__.pop("_wake_reconcile_retry", None)
            return
        if job is None:
            retry = self.__dict__.pop("_wake_reconcile_retry", False)
            if not retry and now - getattr(self, "_wake_reconcile_last_at", 0.0) < _WAKE_RECONCILE_INTERVAL_SECONDS:
                return
            work = self._wake_reconcile_start(context, now)
            try:
                future = self._submit_wake_reconcile_discovery(work, None)
            except Exception:
                _HEARTBEAT_LOGGER.warning("wake queue reconcile discovery submit failed", exc_info=True)
                return
            self._wake_reconcile_job = _WakeReconcileJob(work, future)
            return
        agent, repo, _owner_home, _tasks_dir = context
        if job.snapshot is None:
            if not job.future.done():
                return
            try:
                receipt = job_result(job.future)
                job.snapshot = self._wake_reconcile_result(job.work, receipt, now)
                if job.snapshot is None:
                    self._wake_reconcile_job = None
                    return
            except Exception:
                self._wake_reconcile_last_at = now
                self._wake_reconcile_job = None
                _HEARTBEAT_LOGGER.warning("wake queue reconcile discovery failed", exc_info=True)
                return
        self._apply_wake_reconcile_slice(agent, repo, job, now=now, deadline=deadline)
        if job.cursor >= len(job.snapshot.candidates):
            self._wake_reconcile_job = None

    def _submit_wake_reconcile_discovery(self, context, cursor):
        from concurrent.futures import Future

        result = Future()
        _wake_reconcile_queue_slice(context, cursor, result)
        return result

    # 函数用途: 沿作业游标对账一片候选；条数与墙钟双上限先到先停，但至少处理一个候选。
    def _apply_wake_reconcile_slice(self, agent, repo, job: _WakeReconcileJob, *, now: float, deadline: float) -> None:
        config = getattr(agent, "config", None)
        limit = _wake_reconcile_slice_setting(config, "retention_scan_slice_entries")
        budget = _wake_reconcile_slice_setting(config, "retention_scan_slice_ms") / 1000.0
        stop_at = min(deadline, time.monotonic() + budget)
        candidates = job.snapshot.candidates
        processed = 0
        while job.cursor < len(candidates) and processed < limit:
            if processed and time.monotonic() >= stop_at:
                break
            task_id = candidates[job.cursor]
            if not self._reconcile_wake_candidate_safely(agent, repo, task_id, job.snapshot, now=now):
                break
            job.cursor += 1
            processed += 1

    # SQLite 写锁竞争保留当前游标，下一拍重试。其它单任务错误留到下轮。
    def _reconcile_wake_candidate_safely(self, agent, repo, task_id: str, snapshot: _WakeReconcileSnapshot, *,
                                         now: float) -> bool:
        from ..runtime_db.recovery_guard import classify_sqlite_operational_error

        try:
            self._reconcile_wake_candidate(agent, repo, task_id, snapshot, now=now)
        except Exception as exc:
            if classify_sqlite_operational_error(exc) == "bounded_backoff":
                return False
            _HEARTBEAT_LOGGER.warning("wake queue reconcile failed task=%s", task_id, exc_info=True)
        return True

    def _reconcile_wake_candidate(self, agent, repo, task_id: str, snapshot: _WakeReconcileSnapshot, *,
                                  now: float) -> None:
        from .input_dependencies import (
            _schedule_input_deadline,
            reconcile_input_dependencies,
            task_has_waiting_input,
        )

        tasks_store = getattr(getattr(agent, "conversation_store", None), "tasks", None)
        link = None
        if tasks_store is not None and callable(getattr(tasks_store, "load_report", None)):
            link, error = tasks_store.load_report(task_id)
            if error:
                self._record_task_probe_report("wake_reconcile", task_id, error)
                return
        if link is not None and link.status in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES:
            wakes = snapshot.pending_wakes.get(task_id)
            if not wakes:
                return
            # 终态探针与精确字条 CAS 之间沿用停止、完成、显式恢复共用的任务锁。
            with tasks_store.transition_guard(task_id, blocking=False):
                link, error = tasks_store.load_report(task_id)
                if (error or link is None
                        or link.status not in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES):
                    return
                removed = _retire_reconciled_wakes(repo, wakes, link.thread_id)
            if removed:
                repo._wake_changed()
            return

        active_link = link is not None and link.status == THREAD_TASK_LINK_ACTIVE_STATUS
        if active_link and snapshot.complete and getattr(link, "input_dependency_refs", ()) and (
            task_id in snapshot.unfinished or task_id in snapshot.deadline_tasks
        ):
            reconcile_input_dependencies(agent, task_id=task_id, now=now, schedule=True)
        if task_id not in snapshot.unfinished:
            return
        if active_link and task_has_waiting_input(agent, task_id):
            if snapshot.complete:
                _schedule_input_deadline(agent, task_id)
        elif (
            (active_link or (snapshot.complete and link is None))
            and task_id not in snapshot.pending_wakes
            and self._task_has_active_goal(task_id)
            and self._task_work_kind(task_id) != "audit"
        ):
            # 保留原目标授权；只补缺失闹钟，避免定期对账顺延原到期时间。
            with tasks_store.transition_guard(task_id, blocking=False):
                current, error = tasks_store.load_report(task_id)
                if error or (
                    current is not None and current.status != THREAD_TASK_LINK_ACTIVE_STATUS
                ) or (current is None and not (snapshot.complete and link is None)):
                    return
                _insert_missing_goal_wake(repo, task_id, now + _TASK_RESUME_COOLDOWN_SECONDS)

    _TASK_PROBE_WARN_LIMIT = 256

    # LLM: 只缓存诊断指纹，不缓存任务资格；并发探针共用短锁，异常正文先沿统一日志规则脱敏。
    # 函数用途: 同一探针、任务及异常类型只警告一次，并有界保留最近诊断。
    def _record_task_probe_failure(self, probe: str, task_id: str, exc: BaseException) -> None:
        self._record_task_probe_diagnostic(probe, task_id, type(exc).__name__, str(exc))

    # LLM: load_report/list_report已经捕获异常；只消费其结构化类型和消息，不重造异常或解析自然语言。
    # 函数用途: 让真实存储读口返回的错误与直接抛出的异常共用脱敏、去重诊断。
    def _record_task_probe_report(self, probe: str, task_id: str, report: dict) -> None:
        error_type = str(report.get("error_type") or "UnknownError")
        if error_type != "FileNotFoundError":
            self._record_task_probe_diagnostic(probe, task_id, error_type, str(report.get("message") or ""))

    # LLM: 锁只保护有界指纹；日志不包含report里的path或正文，消息沿统一规则脱敏。
    # 函数用途: 同一任务探针的同类型失败只记录一次。
    def _record_task_probe_diagnostic(self, probe: str, task_id: str, error_type: str, message: str) -> None:
        from ..common.log_redaction import redact_sensitive_text

        key = (probe, task_id, error_type)
        lock = self.__dict__.setdefault("_task_probe_warning_lock", threading.Lock())
        with lock:
            seen = self.__dict__.setdefault("_task_probe_warnings", {})
            if key in seen:
                return
            if len(seen) >= self._TASK_PROBE_WARN_LIMIT:
                seen.pop(next(iter(seen)))
            seen[key] = True
        error = redact_sensitive_text(message)
        logging.getLogger("agent.conversation.runtime").warning(
            "TASK_PROBE_FAILED probe=%s task_id=%s error_type=%s error=%s",
            probe, task_id, error_type, error,
            extra={"probe": probe, "task_id": task_id, "error_type": error_type, "error": error},
        )

    # LLM: 读不到仍拒绝自动补醒，但保留有界诊断，不把未知冒充没有Goal。
    # 函数用途: 查询指定任务是否具有自动续跑授权。
    def _task_has_active_goal(self, task_id: str) -> bool:
        """EXEC-39 同源: 任务是否持有 active goal(自动续跑授权)。"""
        try:
            thread = self.store.tasks.thread_for(task_id)
            if thread is None:
                return False
            goal = self.store.goals.load(thread.thread_id, task_id=task_id)
            return (
                goal is not None
                and str(getattr(goal, "status", "") or "").strip().lower() == "active"
            )
        except Exception as exc:  # noqa: BLE001 读不到=fail-closed 不自动补字条
            self._record_task_probe_failure("task_has_active_goal", task_id, exc)
            return False

    # LLM: 任务的 work_kind(link 权威)；优先按 task_id 单条读取，读不到返回空串(fail-open 补字条)。
    # 函数用途: 查询会话任务的工作类型，供定时调度判断是否属于命名工作。
    def _task_work_kind(self, task_id: str) -> str:
        """任务的 work_kind(link 权威); 读不到返回空串(fail-open 补字条)。"""
        try:
            tasks_store = getattr(self.store, "tasks", None)
            load_report = getattr(tasks_store, "load_report", None)
            if callable(load_report):
                link, error = load_report(task_id)
                if error is None and link is not None:
                    return str(getattr(link, "work_kind", "") or "").strip().lower()
                if error is not None:
                    self._record_task_probe_report("task_work_kind", task_id, error)
                return ""
            thread = tasks_store.thread_for(task_id)
            if thread is None:
                return ""
            links, _errors = tasks_store.list_report(thread.thread_id)
            for error in _errors:
                if not error.get("task_id") or error.get("task_id") == task_id:
                    self._record_task_probe_report("task_work_kind", task_id, error)
            for link in links:
                if str(getattr(link, "task_id", "") or "") == task_id:
                    return str(getattr(link, "work_kind", "") or "").strip().lower()
        except Exception as exc:  # noqa: BLE001
            self._record_task_probe_failure("task_work_kind", task_id, exc)
        return ""

    # LLM: 热层唤醒前核 link 状态；优先按 task_id 单条读取，文件缺失判 missing，损坏或异常判 unknown。
    # 函数用途: 区分任务关联处于活跃、终态、缺失或读取未知，阻止终态任务被定时闹钟复活。
    def _task_link_status(self, thread_id: str, task_id: str) -> str:
        """热层唤醒前核 link 状态: active/terminal/missing/unknown。

        terminal(completed/cancelled/interrupted/abandoned/superseded)与
        missing(link 不存在)都作废闹钟——DESIGN_LEDGER 铁律: 排队的定时或
        生命周期 wake 在任务终态后直接作废, 不能复活任务。unknown(账本读
        失败)不在这里作废, 唤醒信号照发, 由消费链 _wake_signal_root_is_
        inactive 再核(fail-open, 读失败不丢闹钟)。"""
        tasks_store = getattr(self.store, "tasks", None)
        load_report = getattr(tasks_store, "load_report", None)
        if callable(load_report):
            try:
                link, error = load_report(task_id)
            except Exception as exc:  # noqa: BLE001
                self._record_task_probe_failure("task_link_status", task_id, exc)
                return "unknown"
            if error is not None:
                if str(error.get("error_type") or "") == "FileNotFoundError":
                    return "missing"
                self._record_task_probe_report("task_link_status", task_id, error)
                return "unknown"
            if link is None or str(getattr(link, "thread_id", "") or "") != str(thread_id or ""):
                return "missing"
            status = str(getattr(link, "status", "") or "").strip().lower()
            return "active" if status == "active" else "terminal"
        try:
            links, _errors = tasks_store.list_report(thread_id)
        except Exception as exc:  # noqa: BLE001
            self._record_task_probe_failure("task_link_status", task_id, exc)
            return "unknown"
        has_error = False
        for error in _errors:
            if not error.get("task_id") or error.get("task_id") == task_id:
                self._record_task_probe_report("task_link_status", task_id, error)
                has_error = has_error or error.get("error_type") != "FileNotFoundError"
        status = None
        for link in links:
            if str(getattr(link, "task_id", "") or "") == task_id:
                status = str(getattr(link, "status", "") or "").strip().lower()
                break
        if status is None:
            return "unknown" if has_error else "missing"
        if status == "active":
            return "active"
        return "terminal"

    # LLM: 每拍调用原service的统一读取路径；事件预留、取消恢复和通知继续由主线dispatch逐拍执行。
    # 函数用途: 对账等待运行并预留当前到期计划；内容缓存不决定是否已经到期。
    def _enqueue_scheduler_runs(self, *, now: float, deadline: float | None = None) -> None:
        self._note_gateway_scheduler_wake_ids(self._scheduler_tick_slice(now=now, deadline=deadline))

    # 函数用途: 推进一片调度拍并返回新发唤醒编号；提示由调用线程合并（Gateway 调度车道交回规划线程合并）。
    def _scheduler_tick_slice(self, *, now: float, deadline: float | None = None, direct_history=False) -> list[str]:
        if self.scheduler_service is None:
            return []
        from ..assets import AssetLockBusy
        from ..scheduler.repository import SchedulerStoreBusyError
        from ..user_space.owner_quota import OwnerQuotaUnavailable
        from .background_recovery import StorageWaitBackoff

        agent = getattr(getattr(self, "runtime", None), "agent", None)
        owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
        wait = StorageWaitBackoff.shared(str(owner_home)) if owner_home else getattr(self, "_scheduler_storage_wait", None)
        if wait is None:
            wait = StorageWaitBackoff()
        self._scheduler_storage_wait = wait
        if not wait.ready(now):
            return []

        from .background_delivery import bound_delivery_channels

        wake_ids: list[str] = []
        try:
            with bound_delivery_channels(agent, _configured_runtime_channels(getattr(self, "runtime", None))):
                if deadline is None:
                    if supervision := getattr(self.scheduler_service, 'round_supervision', None):
                        from ..scheduler.dispatch import SchedulerTickPage
                        from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS
                        supervision.tick(now, SchedulerTickPage(time.monotonic() + STORAGE_LANE_SLICE_MS / 1000, 16))
                        self.scheduler_service.reconcile_waiting_runs(now=now, periodic=True)
                    else:
                        self.scheduler_service.reconcile_waiting_runs(now=now)
                    self.scheduler_service.enqueue_ready_runs(now=now, limit=PENDING_WAKE_CONSUME_LIMIT_COUNT)
                else:
                    wake_ids = self.scheduler_service.prepare_tick_slice(
                        now=now, deadline=deadline, limit=PENDING_WAKE_CONSUME_LIMIT_COUNT,
                        **({"direct_history": True} if direct_history else {}),
                    )
        except (OwnerQuotaUnavailable, SchedulerStoreBusyError, AssetLockBusy) as exc:
            if isinstance(exc, OwnerQuotaUnavailable):
                reason = exc.reason_code or "owner_quota_unavailable"
            else:
                reason = getattr(exc, "error_code", "SCHEDULER_STORE_BUSY")
            if wait.failed(now, exc, reason_code=reason):
                _HEARTBEAT_LOGGER.warning(
                    "SCHEDULER_ENQUEUE_BACKOFF error_type=%s reason_code=%s",
                    type(exc).__name__, reason,
                    extra={"storage_wait": wait.snapshot()},
                )
        except Exception:
            _HEARTBEAT_LOGGER.warning("owner scheduler enqueue failed", exc_info=True)
        else:
            if wait.succeeded():
                _HEARTBEAT_LOGGER.info("owner scheduler storage_resumed", extra={"storage_wait": wait.snapshot()})
        return wake_ids

    # 函数用途: 合并调度拍新发的唤醒提示；未核验提示排在新提示之前，最多保留一页，溢出仍由持久目录补读。
    def _note_gateway_scheduler_wake_ids(self, wake_ids) -> None:
        if wake_ids:
            previous = getattr(self, "_gateway_scheduler_wake_ids", ())
            self._gateway_scheduler_wake_ids = tuple(dict.fromkeys((*previous, *wake_ids)))[:PENDING_WAKE_CONSUME_LIMIT_COUNT]

    # LLM: Gateway 调度车道在有界后台池里调用；同一 owner 同时至多一条（规划线程按在途车道键去重）。
    #   每片仍守原 STORAGE_LANE_SLICE_MS 预算与阶段退避，只是本轮未完的阶段直接续下一片，不再等下一次规划访问；
    #   历史索引分片在本车道直接推进（Gateway 单工历史修复的状态只归规划线程，车道不碰）。
    # 函数用途: 背靠背推进本 owner 的调度拍分片，直到本轮无可续分片、停机或车道期限；返回新发唤醒编号由规划线程合并。
    def advance_scheduler_runs(self, *, deadline: float, stopping=lambda: False) -> list[str]:
        service = self.scheduler_service
        wake_ids: list[str] = []
        repo = getattr(service, "repository", None)
        with sqlite_owner_lane(getattr(repo, "root", None)):
            for _ in range(SCHEDULER_LANE_SLICE_COUNT if service is not None else 0):
                if stopping():
                    break
                wake_ids.extend(self._scheduler_tick_slice(now=time.time(), deadline=deadline, direct_history=True))
                wait = getattr(self, "_scheduler_storage_wait", None)
                # 存储等待退避中或本轮已无可续分片时交回规划线程，不空转到期限。
                if (time.monotonic() >= deadline or not service.tick_slice_continuable()
                        or (wait is not None and not wait.ready(time.time()))):
                    break
        return wake_ids


@dataclass(frozen=True)
class _WakeClaimState:
    claim: object | None = None
    heartbeat: object | None = None
    stop: bool = False
    # 本轮已按执行结果收口、只剩冻结外发待重投：不领取、不执行，只走重投。
    delivery_only: bool = False


@dataclass(frozen=True)
class _WakeExecution:
    report: BackgroundMainAgentReport | None = None
    terminal: bool = False
    # 这次执行走的路径（claim / 只重投 / 额度通知），唤醒毒丸记账据此判定；只重投和额度通知不经会话 claim。
    path: str = WAKE_ATTEMPT_PATH_CLAIMED


# LLM: 唤醒执行保留原跳过、能力预扫、定时租约和来源确认顺序，Goal 与地址裁决交给窄能力模块。
# 类用途: 运行并收口一条唤醒；不拥有 tick 编排，修改时联测定时恢复、冻结重投和 Goal 续跑。
class _BackgroundSchedulerWakeMixin:
    # LLM: 正常返回先在 finally 停外层心跳，再结束定时 claim 与来源；异常分支仍先按 typed 分类处理 claim。
    #   额度分路只读会话层的唯一判定 is_provider_quota_failure（直接的额度错误或压缩包装的额度错误），与车道、策略失败账、
    #   毒丸同口径；其它异常照旧走 _handle_nonquota_wake_error。
    # LLM: actual未结不能交普通失败/额度分路结claim或毒丸；原heartbeat仍停止，来源由原恢复控制。
    # 函数用途: 消费已选唤醒；四类未结原对象上抛，取消/额度/普通错误保原结算。
    @background_slice_commit_scope()
    def _run_wake_signal(
        self, signal: WakeSignal, *, now: float
    ) -> BackgroundMainAgentReport | None:
        from .background_delivery import bound_delivery_channels

        runtime = getattr(self, "runtime", None)
        try:
            with bound_delivery_channels(getattr(runtime, "agent", None), _configured_runtime_channels(runtime)):
                return self._run_wake_signal_under_gate(signal, now=now)
        except BackgroundCommitRefused:
            return None

    def _run_wake_signal_under_gate(
        self, signal: WakeSignal, *, now: float
    ) -> BackgroundMainAgentReport | None:
        if not isinstance(getattr(self, "_quota_fallback_wakes", None), set):
            self._quota_fallback_wakes = set()
        lifecycle_reason = str(getattr(signal, "reason", "") or "").strip()
        reason = lifecycle_reason or (
            "urgent_wake_signal" if signal.urgency == "urgent" else "wake_signal"
        )
        claim_state = commit_background_slice(
            partial(_claim_scheduler_wake, self, signal, now=now),
            owner=signal.thread_id, watermark=signal.wake_signal_id, settle=False,
        )
        if claim_state.stop:
            return None
        checking_park = claim_state.claim is not None
        try:
            from .technical_continuation import USER_INPUT_YIELD_REASON, recover_user_input_yield

            recovered_park = checking_park and recover_user_input_yield(self.store, signal)
            checking_park = False
            if recovered_park:
                execution = _WakeExecution(report=BackgroundMainAgentReport(
                    signal.thread_id, signal.root_task_id, reason, "", "", "", now,
                    delivery_status="suppressed", task_status="active",
                    runtime_status="unfinished", runtime_reason=USER_INPUT_YIELD_REASON,
                ))
            elif claim_state.delivery_only:
                execution = _delivery_only_execution(self, signal, now=now)
            else:
                execution = _execute_wake_signal(
                    self,
                    signal,
                    lifecycle_reason=lifecycle_reason,
                    reason=reason,
                    claim=claim_state.claim,
                    now=now,
                )
            _note_wake_execution(self, signal, execution)
            if execution.terminal:
                return None
            report = execution.report
        except BackgroundAdmissionClosed:
            # 调度器可能已领取，原会话执行权尚未开始。交回这一代领取，保留同一 wake。
            if claim_state.claim is not None:
                self.scheduler_service.release(claim_state.claim, now=now)
            return None
        except BackgroundCommitRefused:
            if claim_state.claim is not None and not current_slice_restart_parked():
                self.scheduler_service.release(claim_state.claim, now=now)
            raise
        except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
            raise
        except Exception as exc:
            report = commit_background_slice(
                partial(self._settle_wake_error, signal, exc, claim_state.claim,
                        checking_park=checking_park,
                        lifecycle_reason=lifecycle_reason, now=now),
                owner=signal.thread_id, watermark=signal.wake_signal_id,
            )
            if report is None:
                # 定时配置错误已在原领取下结案，不再释放，也不让整条会话车道等待切模。
                return None
        finally:
            if claim_state.heartbeat is not None:
                claim_state.heartbeat.stop()
        if current_slice_restart_parked():
            return None
        if report is None and current_slice_stopping():
            if claim_state.claim is not None:
                self.scheduler_service.release(claim_state.claim, now=now)
            return None
        return commit_background_slice(
            partial(self._settle_wake_report, signal, report, claim_state.claim,
                    lifecycle_reason=lifecycle_reason, now=now),
            owner=signal.thread_id, watermark=signal.wake_signal_id,
        )

    def _settle_wake_error(self, signal, error, claim, *, checking_park, lifecycle_reason, now):
        # 存储不可写不是这条唤醒反复执行出错；复用现有的阻塞退避，不消耗毒丸次数。
        if claim is not None and is_disk_full(error):
            waiting = BlockingIOError(errno.ENOSPC, "磁盘空间不足，等候原领取收尾")
            from ..scheduler.monitor_attention import DISK_FULL_CODE

            waiting.error_code = DISK_FULL_CODE
            waiting.__cause__ = error
            _note_wake_error(self, signal, waiting)
        else:
            _note_wake_error(self, signal, error)
        if checking_park:
            # 读取或发表停放续跑失败，交回原领取，保留前驱供下次重放。
            self.scheduler_service.release(claim, now=now)
            raise error
        if getattr(error, "supply_provider_key", ""):
            # No target was produced. Preserve the wake and Goal; return even a scheduled claim.
            if claim is not None:
                self.scheduler_service.release(claim, now=now)
            raise error
        if is_provider_quota_failure(error):
            return _quota_wake_report_after_error(
                self, signal, lifecycle_reason=lifecycle_reason, scheduled=claim is not None)
        if _handle_nonquota_wake_error(self, signal, lifecycle_reason=lifecycle_reason, claim=claim, error=error):
            return None
        raise error

    def _settle_wake_report(self, signal, report, claim, *, lifecycle_reason, now):
        yielded = False
        if report is not None:
            from .technical_continuation import publish_user_input_yield

            # 让出片的续跑唤醒须先于定时收口的后续工作判定发表，执行才停在 waiting（S11）。
            try:
                yielded = publish_user_input_yield(self.store, signal, report)
            except Exception:
                if claim is not None:
                    self.scheduler_service.release(claim, now=now)
                raise
            if yielded:
                _HEARTBEAT_LOGGER.info("USER_INPUT_YIELD thread=%s task=%s yielded_wake=%s",
                                       signal.thread_id, signal.root_task_id, signal.wake_signal_id)
        if lifecycle_reason == USER_INPUT_YIELD_WAKE_REASON and not yielded:
            from .technical_continuation import clear_user_input_yield_parked

            # 续跑片没再让出：任务已不再停放，撤下标记。车道已释放，其间进来的用户回合只会看到标记、不接管，方向保守。
            clear_user_input_yield_parked(self.store, signal.thread_id, str(signal.root_task_id or ""))
        report = _finish_scheduler_wake_claim(
            self,
            signal,
            report,
            claim=claim,
            now=now,
        )
        if claim is not None:
            from .background_delivery import flush_attention

            # 本轮若产生了需处理事项（失败/未确认/恢复），在事务外发出合并后的提醒；失败只留在 /status。
            flush_attention(self.runtime.agent, str((getattr(claim, 'run', None) or {}).get('job_id') or ''))
        return _complete_wake_report(
            self,
            signal,
            report,
            lifecycle_reason=lifecycle_reason,
            now=now,
        )
    # LLM: 子代理生命周期唤醒执行前仍经原确定性能力预扫；失败只记警告，不吞掉后续唤醒轮。
    # 函数用途: 在原执行位置处理能力申请与恢复候选，可能更新子代理状态；联测自动授权和内部唤醒。
    def _pre_wake_capability_sweep(self, lifecycle_reason: str, signal: WakeSignal) -> None:
        from ..agent_core.orchestration.dispatch.capability_auto_sweep import (
            auto_capability_sweep,
            sweep_applies_to_reason,
        )

        # 已拒绝和能力缺口只走父轮后的精确收口；不把旧裁决当成新申请，也不预先重派其来源。
        if lifecycle_reason in _WAIT_RESULTS or not sweep_applies_to_reason(lifecycle_reason):
            return
        try:
            report = auto_capability_sweep(self.runtime.agent, signal, tolerate_pending=True)
            if deferred := report.get("pending_deferred"):
                _HEARTBEAT_LOGGER.info("pre-wake capability sweep deferred runs: %s", deferred)
        except Exception:
            _HEARTBEAT_LOGGER.warning("pre-wake capability sweep failed", exc_info=True)



# LLM: 只把执行返回的报告与路径交给本会话正在进行的唤醒尝试（不在唤醒车道里执行时什么都不做）；终止分支的报告为 None。
# 函数用途: 告诉唤醒毒丸记账这次执行拿到了什么结果。
def _note_wake_execution(scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, execution: _WakeExecution) -> None:
    tracker = current_wake_attempt(scheduler, signal.thread_id)
    if tracker is not None:
        tracker.note_execution(execution.report, execution.path)


# LLM: 额度耗尽（含压缩调用撞额度）走额度分路，另标路径，判为不计数；其余异常原样交给记账，由 verdict_for_error 分类。
# 函数用途: 告诉唤醒毒丸记账这次执行抛了什么异常。
def _note_wake_error(scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, error: BaseException) -> None:
    tracker = current_wake_attempt(scheduler, signal.thread_id)
    if tracker is not None:
        quota = is_provider_quota_failure(error)
        tracker.note_error(error, quota=quota)


def _claim_scheduler_wake(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    now: float,
) -> _WakeClaimState:
    if not _is_scheduler_wake_signal(signal):
        return _WakeClaimState()
    if scheduler.scheduler_service is None:
        return _WakeClaimState(stop=True)
    claim_time = now if _EXPLICIT_BACKGROUND_CLOCK.get() else time.time()
    result = scheduler.scheduler_service.claim_wake(
        signal,
        lease_seconds=scheduler.claim_ttl_seconds,
        now=claim_time,
    )
    if result.status == "stale":
        if _scheduled_delivery_pending(scheduler, signal):
            return _WakeClaimState(delivery_only=True)
        scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
        return _WakeClaimState(stop=True)
    if result.status != "claimed" or result.claim is None:
        from ..scheduler.monitor_attention import DISK_FULL_CODE
        from ..scheduler.service import CLOSE_STILL_OWED_CODE

        if result.reason_code in (CLOSE_STILL_OWED_CODE, DISK_FULL_CODE):
            scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
        return _WakeClaimState(stop=True)
    try:
        heartbeat = scheduler.scheduler_service.heartbeat(
            result.claim,
            lease_seconds=scheduler.claim_ttl_seconds,
        )
        heartbeat.start()
    except Exception:
        from .task_resources import heartbeat_start_failed

        heartbeat_start_failed(scheduler.scheduler_service, result.claim, now=claim_time)
        raise
    return _WakeClaimState(claim=result.claim, heartbeat=heartbeat)


# 只有"本轮已终态、同一 wake 仍冻结着待外发结果或欠着的转告、监控未删除"才走单独重投；其余 stale 照旧结案。
# 账本被占用、一时读不出时把错误交给上层，原 wake 留到下次再试，不当成"没有要送的"。
# 函数用途: 判断定时唤醒是否只剩冻结外发待重投。
def _scheduled_delivery_pending(scheduler, signal) -> bool:
    from ..scheduler import watchdog

    pending = scheduler.store.wakes.pending_one(signal.wake_signal_id)
    cached = cached_owner_delivery(pending) if pending is not None else None
    if not cached or pending.root_task_id != signal.root_task_id:
        return False
    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    job_id = str(metadata.get('scheduler_job_id') or '')
    repository = scheduler.scheduler_service.repository
    try:
        job = repository.get_job(job_id, include_deleted=True) if job_id else None
    except (ValueError, KeyError, LookupError):  # keep: the monitor is gone or its record cannot be parsed; this wake is closed as stale, as before
        return False
    if not isinstance(job, dict) or job.get('status') == 'deleted' or signal.root_task_id in (job.get('delivery_final') or {}):
        return False
    # 只读本轮准确终态。历史索引暂不可读时让原 wake 重试，不把缺证当作成功或丢弃义务。
    run = repository.effect_run(signal.root_task_id, require_readable=True)
    if (not run or run.get('job_id') != job_id or run.get('wake_signal_id') != signal.wake_signal_id
            or run.get('thread_id') != signal.thread_id):
        return False
    # 还欠着的转告是已经答应的账，不受本轮时限约束；迟到的正文仍由提交处按时限抑制。
    # 已发回执只允许补 canonical，不允许再向渠道发送。
    if cached.get('monitor_owed') or not watchdog.budget_blocks_effect(run, time.time(), kind='delivery'):
        return True
    from ..scheduler.alert_delivery import budget_delivery_sent

    return budget_delivery_sent(repository, run, cached)


def _settle_lost_result(scheduler, signal):
    from ..scheduler.alert_delivery import frozen_delivery_loss
    from ..scheduler.notice_reach import pay_frozen_debt
    from .background_delivery import flush_attention
    from .required_user_action import required_notice

    cached = cached_owner_delivery(signal)
    if not cached or signal.root_task_id != signal.metadata.get('scheduler_run_id'):
        return False
    request = BackgroundRunRequest(thread_id=signal.thread_id, task_id=signal.root_task_id, reason=signal.reason,
                                   wake_signal=signal.to_dict())
    agent = scheduler.runtime.agent
    if required_notice(agent, request) is not None:
        return False
    frozen = frozen_owner_delivery(cached)
    lost = frozen_delivery_loss(agent, request, frozen)
    if lost is None:
        return False
    # 原会话没了只影响创建人这一份；答应转告的人先入账，写不进去就留着唤醒。
    if not pay_frozen_debt(agent, frozen, scheduler.runtime.channels):
        raise BlockingIOError('监控账暂时写不进去，保留原唤醒重新核对')
    reason = '原通知会话的绑定已更换或解除，本轮结果未能送到那里。'
    if not scheduler.scheduler_service.repository.record_terminal_delivery(
            request.task_id, delivery_status='failed', delivery_reason=reason, lost=lost):
        raise BlockingIOError('投递记录已变化，保留原唤醒重新核对')
    flush_attention(agent, signal.metadata['scheduler_job_id'], channels=scheduler.runtime.channels)
    return True


# 硬门：没有冻结载荷就结案，绝不落到模型或业务工具执行路径。
# 函数用途: 只重投已冻结的本轮结果，不领取调度、不执行任何业务。
def _delivery_only_execution(scheduler, signal, *, now: float) -> _WakeExecution:
    refreshed = _refresh_pending_wake_signal(scheduler.store.wakes.pending_one, signal)
    if refreshed is not None and _settle_lost_result(scheduler, refreshed):
        scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
        return _WakeExecution(terminal=True)
    execution = _redeliver_frozen_wake(scheduler, refreshed, now=now) if refreshed is not None else None
    if execution is None:
        scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
        return _WakeExecution(terminal=True)
    report = execution.report
    run_id = str(refreshed.metadata.get('scheduler_run_id') or '')
    if report is not None and report.wake_handled and run_id and run_id == refreshed.root_task_id:
        # 本轮历史曾记为"待重投"；重投结束后补记最终投递状态（尽力而为，失败只记日志，不影响唤醒收口）。
        try:
            scheduler.scheduler_service.repository.record_terminal_delivery(
                run_id, delivery_status=report.delivery_status, delivery_reason=report.delivery_reason)
        except Exception as exc:  # noqa: BLE001
            _HEARTBEAT_LOGGER.warning('SCHEDULED_DELIVERY_HISTORY_DEFERRED run=%s error_type=%s', run_id, type(exc).__name__)
    return execution


def _refresh_wake_before_execution(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    claim: object | None,
    now: float,
) -> tuple[WakeSignal, _WakeExecution | None]:
    refreshed = _refresh_pending_wake_signal(scheduler.store.wakes.pending_one, signal)
    if refreshed is None:
        if claim is not None:
            from .task_resources import retire_dispatch

            return signal, _WakeExecution(terminal=retire_dispatch(scheduler.scheduler_service, claim, now=now))
        return signal, _WakeExecution(terminal=True)
    if _is_legacy_audit_wake(refreshed):
        scheduler.store.wakes.mark_handled(refreshed.wake_signal_id, now=now)
        return refreshed, _WakeExecution(terminal=True)
    return refreshed, _redeliver_frozen_wake(scheduler, refreshed, now=now)


# LLM: 优先恢复冻结交付；预检与模型共用后台领取及中断范围，预扫前后回读和领取后复核仍保持。
# 函数用途: 为原 pending 信封重投或执行工作片；预检结束也沿原来源收口，重投不调用工具或模型。
def _execute_wake_signal(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    lifecycle_reason: str,
    reason: str,
    claim: object | None,
    now: float,
) -> _WakeExecution:
    signal, settled = _refresh_wake_before_execution(scheduler, signal, claim, now)
    if settled is not None:
        return settled
    try:
        recovered = _accounted_goal_wake_report(scheduler, signal, lifecycle_reason, reason, now)
    except (OSError, DataCorruptionError) as exc:
        _HEARTBEAT_LOGGER.warning(
            "GOAL_DISPOSITION_READ_DEFERRED wake=%s effect=model_not_started next=retry_settlement error_type=%s",
            signal.wake_signal_id, type(exc).__name__,
        )
        scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
        return _WakeExecution(path=WAKE_ATTEMPT_PATH_REDELIVERY)
    if recovered is not None:
        return _WakeExecution(recovered, path=WAKE_ATTEMPT_PATH_REDELIVERY)
    saved_target = _saved_scheduler_target(scheduler, signal) if claim is not None else None
    if saved_target is None and _wake_signal_should_skip(
        scheduler.runtime.agent,
        scheduler.store,
        signal,
        lifecycle_reason,
    ):
        if claim is not None:
            scheduler.scheduler_service.release(claim, now=now)
        if lifecycle_reason == USER_INPUT_YIELD_WAKE_REASON:
            from .technical_continuation import clear_user_input_yield_parked

            # 续跑唤醒作废（停止、结束、删除或暂停计划、重启核对、隔离之后）：停放的定时执行不会再续跑，先撤下同任务的停放标记。
            clear_user_input_yield_parked(scheduler.store, signal.thread_id, str(signal.root_task_id or ""))
        scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
        return _WakeExecution(terminal=True)
    if signal.wake_signal_id in scheduler._quota_fallback_wakes:
        report = commit_background_slice(
            partial(_provider_quota_fallback_report, scheduler, signal, now=now),
            owner=signal.thread_id, watermark=signal.wake_signal_id,
        )
        return _WakeExecution(report, path=WAKE_ATTEMPT_PATH_QUOTA_FALLBACK)
    scheduler._pre_wake_capability_sweep(lifecycle_reason, signal)
    signal, settled = _refresh_wake_before_execution(scheduler, signal, claim, now)
    if settled is not None:
        return settled
    if _retire_cancelled_task_wake(scheduler, signal, claim, now):
        return _WakeExecution(terminal=True)
    channel, target = resolve_background_route(
        _background_route_dependencies(scheduler), signal.thread_id,
    )
    _HEARTBEAT_LOGGER.info(
        "WAKE_SIGNAL_RUN thread=%s reason=%s route_channel=%s route_target=%s",
        signal.thread_id,
        reason,
        channel,
        target,
    )
    dependencies = _background_claim_dependencies(scheduler, attempt=current_wake_attempt(scheduler, signal.thread_id))
    if claim is not None:
        from ..scheduler.execution import ScheduledModelDeferred, with_scheduled_work

        run_model = dependencies.run_once

        def guarded_model_step(kwargs):
            # 脚本输出、修复建议和必要说明直到真正转入模型轮才需要供应。这里不继承脚本资格。
            current = now if _EXPLICIT_BACKGROUND_CLOCK.get() else time.time()
            if not scheduler._supply_backoff.should_attempt(
                signal.thread_id, current, task_id=claim.run_id, notify=partial(_send_supply_notice, scheduler),
            ):
                raise ScheduledModelDeferred("模型暂不可用，保留本轮原唤醒与已记录的脚本结果，恢复后继续。")
            return run_model(kwargs)

        quiet_close = []
        dependencies = with_scheduled_work(replace(dependencies, run_once=guarded_model_step),
            scheduler.runtime.agent, scheduler.scheduler_service, claim, signal, now=now,
            on_quiet_close=quiet_close.append)
        repository = getattr(scheduler.scheduler_service, "repository", None)
        restart_run_reader = getattr(repository, "restart_handoff_run", None)
        if callable(restart_run_reader):
            dependencies = replace(dependencies, restart_scheduler_claim=(claim, restart_run_reader))
    report = background_claim.run_claimed(
        dependencies,
        {
            "thread_id": signal.thread_id,
            "task_id": signal.root_task_id,
            "reason": reason,
            "route_channel": channel,
            "route_target": target,
            "now": now,
            "wake_signal": signal,
        },
    )
    if current_slice_restart_parked():
        return _WakeExecution()
    if claim is not None and report is None and scheduler.store.wakes.pending_one(signal.wake_signal_id) is None:
        # 本次领取已写唯一终态、确认该 wake 并投递提醒，不再重读已移除的 run、退还其领取或重发提醒。
        if quiet_close == [claim.run_id]:
            return _WakeExecution(terminal=True)
        from .task_resources import retire_dispatch

        # 已退役的来源不能重新排队；只有写入历史才报告终态，否则由原 waiting 路径继续核实。
        return _WakeExecution(terminal=retire_dispatch(scheduler.scheduler_service, claim, now=now))
    # LLM: 这一片被取消（用户停止打断了派活回合）时，它**不会**产生正常交付，但这条唤醒必须结案：
    #   否则信封一直留在 pending，调度器每轮重新认领、反复重跑这条已经取消的工作
    #   （dev 明确要求"跳过/取消时唤醒必须被结算，不能留 pending 被反复认领"）。
    #   判定只用结构化事实：会话任务已 cancelled（与交付前的取消判据同源）。
    #   其余情况（正常完成/其它 reason）逐字保持原返回，行为不变。
    if report is None and _session_task_turn_was_cancelled(
        scheduler.runtime.agent,
        _background_run_request_for_wake(scheduler, signal, reason, now),
    ):
        scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
        return _WakeExecution(terminal=True)
    return _WakeExecution(report)


# LLM: 已取消的派活任务，它的唤醒不能再开跑：重试等待中被取消的，真实模型下工具调用会做完（有副作用），答复才在交付前被丢掉
#   （ae 复审 388194636 的 M2）；排队中就被取消的（正文已撤回、从未绑定回合），开跑只会得到一个没有正文的空派活回合，答复还会
#   交付到目标会话（ae 复审 M2 的 R-a）。在解析交付路线、领取后台租约之前，用派活回合唯一的取消判据
#   _session_task_turn_was_cancelled（按唤醒信封自带的 session_task_id 读任务状态）查一次，cancelled 就释放定时租约、把唤醒标记
#   已处理。只对派活唤醒查：这里先按 reason 过滤，范围在调用处写明，不依赖判据内部对其它唤醒返回 False。前提（3a 认可）：定时 run
#   和会话消息唤醒跑的是自己的回合，即使这一片曾经认领过某条派活正文（R-b 之后这些回合认领不到派活正文，只剩之前已绑定的旧数据），
#   也不能因为那条任务被取消就不开跑。任务不存在或记录读不出时照常执行，由交付前判定兜底。副作用：释放定时租约、写唤醒 handled 回执。
# 函数用途: 派活任务已取消时，在开跑之前把它的唤醒结案。
def _retire_cancelled_task_wake(
    scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, claim: object | None, now: float,
) -> bool:
    reason = str(signal.reason or "").strip()
    if reason.lower() != SESSION_TASK_WAKE_REASON:
        return False
    request = _background_run_request_for_wake(scheduler, signal, reason, now)
    if not _session_task_turn_was_cancelled(scheduler.runtime.agent, request):
        return False
    if claim is not None:
        scheduler.scheduler_service.release(claim, now=now)
    scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
    return True


def _accounted_goal_wake_report(
    scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, lifecycle_reason: str, reason: str, now: float,
) -> BackgroundMainAgentReport | None:
    """Recover a completed slice from the wake or its existing Goal accounting record."""
    if lifecycle_reason != "thread_goal_continue":
        return None
    from .goal_progress_fuse import frozen_goal_disposition

    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    delivery = metadata.get("owner_delivery")
    facts = delivery.get(_GOAL_WAKE_SETTLEMENT) if isinstance(delivery, dict) else None
    if facts is None:
        goal = scheduler.store.goals.load(signal.thread_id, goal_id=str(metadata.get("goal_id") or "").strip())
        if goal is None or frozen_goal_disposition(goal, signal.wake_signal_id) is None:
            return None
        fields = {}
    else:
        if (not isinstance(facts, dict) or delivery.get("schema_version") != "wake-owner-delivery.v2"
                or delivery.get("reason") != signal.reason or delivery.get("task_id") != signal.root_task_id):
            raise DataCorruptionError("goal wake settlement facts are invalid")
        fields = _frozen_goal_slice_report_fields(facts)
        fields["goal_continuation_allowed"] = facts.get("goal_continuation_allowed") is True
        fields["goal_slice_facts_known"] = (
            facts.get("goal_slice_facts_known") is True and fields.get("goal_slice_facts_known", True)
        )
    return BackgroundMainAgentReport(
        signal.thread_id, signal.root_task_id, reason, "", "", "", now,
        delivery_status="suppressed", delivery_reason=_GOAL_DISPOSITION_RECOVERY_REASON,
        **fields,
    )


def _freeze_goal_wake_settlement(wakes, signal: WakeSignal, report: BackgroundMainAgentReport) -> None:
    """Persist bounded settlement input on the original pending wake before accounting."""
    from .goal_progress_fuse import goal_report_reason_fields

    facts = {
        **goal_report_reason_fields(report),
        "goal_continuation_allowed": report.goal_continuation_allowed,
        "goal_slice_facts_known": report.goal_slice_facts_known,
        "tool_call_count": report.tool_call_count,
        "tool_success_count": report.tool_success_count,
        "material_progress_count": report.material_progress_count,
    }

    # The wake already has one host-owned delivery slot. An empty payload carries settlement
    # facts without creating a reply or changing the published wake's identity.
    if wakes.cache_delivery(signal.wake_signal_id, {
        "schema_version": "wake-owner-delivery.v2",
        "reason": signal.reason,
        "task_id": signal.root_task_id,
        "content": "",
        _GOAL_WAKE_SETTLEMENT: facts,
    }) is None:
        raise FileNotFoundError("completed Goal wake is unavailable for settlement")


# LLM: 调用方先准确回读pending；未发送认证通知须由原claim内重投，已sent只补canonical，其它原冻结回复保持原路径。
# 函数用途: 对有效冻结回复执行外发或补落账，无有效缓存则返回None，取消抑制与去重由原交付层裁决。
def _redeliver_frozen_wake(
    scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, *, now: float,
) -> _WakeExecution | None:
    cached = cached_owner_delivery(signal)
    if cached is None:
        return None
    from .required_user_action import required_notice
    request = BackgroundRunRequest(thread_id=signal.thread_id, task_id=signal.root_task_id, reason=signal.reason, wake_signal=signal.to_dict())
    if required_notice(scheduler.runtime.agent, request) is not None and not frozen_owner_delivery(cached).external_sent:
        return None  # 未发送的认证通知必须在下方原BackgroundClaim内重投，不能在领取前借缓存恢复权限。
    channel, target = resolve_background_route(
        _background_route_dependencies(scheduler), signal.thread_id,
    )
    return _WakeExecution(
        scheduler.runtime.redeliver_cached_wake(signal, channel=channel, target=target, now=now),
        path=WAKE_ATTEMPT_PATH_REDELIVERY,
    )


# LLM: 额度分路沿原 Goal 状态转换和既有通知，不进入供应瞬态重试；消费标记依实际投递回执。
#   定时监控的一轮（scheduled）不发通用额度通知：监控不会因此暂停、下一轮照常到期，每轮一条就是刷屏，
#   通知里「已暂停、要显式恢复」对监控也不成立。这一轮记 failed（PROVIDER_QUOTA_EXHAUSTED），
#   由监控提醒按原因只告诉本人一次、恢复正常时再说一次，并遵守「失败了不用通知我」。
# 函数用途: 在唤醒异常位置结算额度受限目标并生成原通知，维护精确 wake 的待重投集合。
def _quota_wake_report_after_error(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    lifecycle_reason: str,
    scheduled: bool = False,
) -> BackgroundMainAgentReport:
    if lifecycle_reason == "thread_goal_continue":
        stop_goal_after_error(
            _background_goal_dependencies(scheduler), signal, status="usage_limited",
        )
    if scheduled:
        return BackgroundMainAgentReport(
            signal.thread_id, signal.root_task_id, _QUOTA_NOTICE_REPORT_REASON, "", "", "", time.time(),
            delivery_status="suppressed", delivery_reason="provider_quota_exhausted",
        )
    report = _provider_quota_fallback_report(scheduler, signal, now=time.time())
    if report.wake_handled:
        scheduler._quota_fallback_wakes.discard(signal.wake_signal_id)
    else:
        scheduler._quota_fallback_wakes.add(signal.wake_signal_id)
    return report


def _saved_scheduler_target(scheduler: BackgroundMainAgentScheduler, signal: WakeSignal):
    """只有绑定原定时执行的唤醒才读取其目标账，冻结通知可直接按原件重投。"""
    from ..scheduler.execution import scheduled_target_outcome

    if (
        signal.reason != "scheduled_job_due"
        or not signal.root_task_id
        or signal.metadata.get("scheduler_run_id") != signal.root_task_id
    ):
        return None
    return scheduled_target_outcome(
        scheduler.runtime.agent,
        BackgroundRunRequest(
            thread_id=signal.thread_id,
            reason=signal.reason,
            task_id=signal.root_task_id,
            wake_signal=signal.to_dict(),
        ),
    )


# 仅已结案的定时配置错误在本层消费。其余异常继续由外层车道按原策略处理。
def _handle_nonquota_wake_error(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    lifecycle_reason: str,
    claim: object | None,
    error: BaseException,
) -> bool:
    observed_at = time.time()
    missing_model = is_model_configuration_unavailable(error)
    if (isinstance(error, BackgroundCompactPreflightDeferred)
            or missing_model and (claim is None or not _is_scheduler_wake_signal(signal))):
        if claim is not None:
            scheduler.scheduler_service.release(claim, now=observed_at)
        return False
    pending = scheduler.store.wakes.pending_one(signal.wake_signal_id)
    cached = cached_owner_delivery(pending) if pending is not None else None
    if cached is not None or (claim is not None and _saved_scheduler_target(scheduler, signal) is not None):
        # 已保存目标结果或冻结通知只释放原 claim；异常仍由原 attempt 记录并退避，禁止重执行。
        if claim is not None:
            scheduler.scheduler_service.release(claim, now=observed_at)
        return False
    if claim is not None:
        if is_provider_transient_error(error):
            scheduler.scheduler_service.release(claim, now=observed_at)
        else:
            disk_full = is_disk_full(error)
            if disk_full:
                terminal = scheduler.scheduler_service.settle_disk_full(claim, now=observed_at)
                if terminal is None:
                    scheduler._wake_retry_after[signal.wake_signal_id] = observed_at + poison_backoff_seconds(1)
                    return True
            else:
                terminal = scheduler.scheduler_service.finish(
                    claim,
                    status="failed",
                    error_code="MODEL_NOT_CONFIGURED" if missing_model else fallback_error_code(error),
                    error_message="本轮没有可用的模型配置，未能完成。" if missing_model else compact_error_message(error),
                    now=observed_at,
                )
            if terminal is not None:
                scheduler.store.wakes.mark_handled(
                    signal.wake_signal_id,
                    now=observed_at,
                )
                # 这次 run 已记 failed：它专属的 TaskLink 若无后续工作就结束，执行总账随代理树收口，不留 created。
                from ..scheduler.active_run_closeout import close_failed_run_task

                run = getattr(claim, "run", None)
                if isinstance(run, dict):
                    from .background_delivery import flush_attention

                    if terminal["status"] == "failed":
                        close_failed_run_task(
                            scheduler.scheduler_service, run, runtime_db=scheduler.runtime.agent.subagents.runtime_db,
                            ignore_wake_ids=(signal.wake_signal_id,), now=observed_at,
                        )
                    flush_attention(scheduler.runtime.agent, str(run.get("job_id") or ""))
                if missing_model or disk_full:
                    return True
    if lifecycle_reason != "thread_goal_continue":
        return False
    if is_provider_transient_error(error) and not is_provider_usage_limit_error(error):
        return False
    status = "usage_limited" if is_provider_usage_limit_error(error) else "blocked"
    stop_goal_after_error(
        _background_goal_dependencies(scheduler), signal, status=status,
    )
    scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=observed_at)
    return False


def _report_transcript_delivered(report: BackgroundMainAgentReport) -> bool:
    return (
        report.delivery_status == "not_applicable"
        and report.commit_kind == "canonical_record"
        and bool(str(report.message_id or "").strip())
        and report.route_ownership == "local"
    )


# LLM: 原交付事实先决定是否释放；已交付仍按当前任务状态复用服务映射，未知不得猜done或确认wake。
#   额度通知报告（reason=_QUOTA_NOTICE_REPORT_REASON）已送达时交给 _finish_quota_scheduler_run 记 failed，不走按任务状态的分支。
#   任务仍 active 时交给 scheduler.active_run_closeout.close_active_run：有结构化后续工作才 waiting，否则结算成受阻、
#   run 记 failed，job 下一周期照常派发（2026-09-29 修复定时任务永久停在 waiting 的死锁）。
# 函数用途: 结算本次原定时claim并保留真实投递结果，有后续工作的活动任务进waiting，取消和失败保留各自终态。
def _finish_scheduler_wake_claim(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    report: BackgroundMainAgentReport | None,
    *,
    claim: object | None,
    now: float,
) -> BackgroundMainAgentReport | None:
    if claim is None:
        return report
    if report is None:
        scheduler.scheduler_service.release(claim, now=time.time())
        return None
    if not report.wake_handled:
        scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
        pending = scheduler.store.wakes.pending_one(signal.wake_signal_id)
        from ..scheduler.service import scheduler_terminal_status_for_task
        terminal = scheduler_terminal_status_for_task(str(report.task_status or '').strip().lower())
        if terminal is not None and pending is not None and cached_owner_delivery(pending) is not None:
            # P1-1：执行已结束、只是外发未成功：本轮按执行结果收口（结果待投递），由同一 wake 单独重投；
            #   报告原样交回，按冻结重投计次，不记成"执行了却没报告"。
            scheduler.scheduler_service.finish(
                claim, status=terminal, response=report.response, delivery_status='pending',
                delivery_reason=f'result_pending_delivery:{report.delivery_status or "unknown"}', now=time.time())
            return report
        scheduler.scheduler_service.release(claim, now=time.time())
        return None
    if report.reason == _QUOTA_NOTICE_REPORT_REASON:
        return _finish_quota_scheduler_run(scheduler, report, claim)
    task_status = str(report.task_status or "").strip().lower()
    if task_status == "active":
        if _close_active_scheduler_run(scheduler, signal, report, claim) is not None:
            return report
        # 收口没成（任务状态 CAS 失败只释放了租约）：和其它释放分支一样退避 30 秒，不能下一拍立刻再跑一整片模型。
        scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
        return None
    from ..scheduler.service import scheduler_terminal_status_for_task

    terminal_status = scheduler_terminal_status_for_task(task_status)
    if terminal_status is None:
        scheduler.scheduler_service.release(claim, now=time.time())
        scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
        return None
    from ..scheduler.execution import scheduled_target_failure
    failure = scheduled_target_failure(scheduler.runtime.agent, BackgroundRunRequest(
        thread_id=signal.thread_id, task_id=signal.root_task_id, reason=signal.reason, wake_signal=signal.to_dict()))
    error_code = error_message = ''
    if terminal_status != 'done':
        error_code = failure['error_code'] if failure else f'SCHEDULED_TASK_{task_status.upper()}'
        error_message = failure.get('error_message', '') if failure else f'scheduled task ended as {task_status}'
    terminal = scheduler.scheduler_service.finish(
        claim,
        status=terminal_status,
        response=report.response,
        delivery_status=report.delivery_status,
        delivery_reason=report.delivery_reason,
        error_code=error_code,
        error_message=error_message,
        now=time.time(),
        **({"transcript_delivered": True} if _report_transcript_delivered(report) else {}),
    )
    return report if terminal is not None else None


# LLM: 定时 run 撞额度用完时的唯一结算（这一轮不发通用额度通知，见 _quota_wake_report_after_error）：run 记 failed，失败码 PROVIDER_QUOTA_EXHAUSTED，
#   返回报告交给 _complete_wake_report 确认唤醒。job 周期不动、不自动暂停（节奏交给供应侧的车道暂停），下一个到期照常派发。
#   这份报告没有 task_status，不能落到按任务状态的「释放 + 30 秒重试」：那会每 30 秒重跑一次模型、再追加一条通知（2026-09-29 复审探针）。
#   非定时唤醒的通用额度通知没送达时，调用方先释放，30 秒后只经 _quota_fallback_wakes 重投通知、不调用模型。
#   结算冲突返回 None：唤醒不确认，下次领取按原 stale/busy 规则收口。改动时联测 test_scheduler_quota_settle.py。
# 函数用途: 把因模型额度用完而停下的这一轮定时执行记成失败并带额度码，让唤醒被确认、不再 30 秒重跑；会写调度账本。
def _finish_quota_scheduler_run(
    scheduler: BackgroundMainAgentScheduler, report: BackgroundMainAgentReport, claim: object,
) -> BackgroundMainAgentReport | None:
    terminal = scheduler.scheduler_service.finish(
        claim,
        status="failed",
        response=report.response,
        delivery_status=report.delivery_status,
        delivery_reason=report.delivery_reason,
        error_code="PROVIDER_QUOTA_EXHAUSTED",
        error_message="模型额度暂时用完，这一轮没有执行；额度恢复后下一轮照常执行",
        now=time.time(),
    )
    return report if terminal is not None else None


# LLM: 只把报告里的结构化字段（投递事实、runtime_status/runtime_reason）和正在处理的唤醒 id 交给
#   scheduler.active_run_closeout.close_active_run；返回 None 表示租约已释放、这次没有结算。副作用：写调度账本、任务状态、宿主提示。
# 函数用途: 一轮定时执行结束后任务仍是 active 时，按有无后续工作决定进 waiting 还是结算成受阻。
def _close_active_scheduler_run(
    scheduler: BackgroundMainAgentScheduler, signal: WakeSignal, report: BackgroundMainAgentReport, claim: object,
) -> dict[str, object] | None:
    from ..scheduler.active_run_closeout import SchedulerRunOutcome, close_active_run

    outcome = SchedulerRunOutcome(
        response=report.response, delivery_status=report.delivery_status, delivery_reason=report.delivery_reason,
        runtime_status=report.runtime_status, runtime_reason=report.runtime_reason,
        ignore_wake_ids=(signal.wake_signal_id,),
        transcript_delivered=_report_transcript_delivered(report),
    )
    return close_active_run(scheduler.scheduler_service, claim, outcome, now=time.time())


# LLM: 定时 waiting 的已提交交付回执先写原 run，再确认原 wake；按精确 Goal 或孩子事实安排续跑后才对账。
#   pending wake 与 live claim 阻止提前完成；定时 ended_at 取实际收口时刻，不沿用工作片开始的 now。
# 函数用途: 收口已提交的唤醒报告并连接后续工作，未完成交付保留来源和原重试时间。
def _complete_wake_report(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    report: BackgroundMainAgentReport | None,
    *,
    lifecycle_reason: str,
    now: float,
) -> BackgroundMainAgentReport | None:
    if report is None:
        return None
    if not report.wake_handled:
        scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
        return None
    from .technical_continuation import WAKE_REASON, publish_pending, receipt_for
    cutoff = None
    if (getattr(getattr(scheduler.runtime.agent, "config", None), "technical_cutoff_continuation_enabled", False)
            and signal.root_task_id):
        # 在确认当前 wake 前解析 cutoff 回执，遇到单次任务读取失败时有界重试一次；两轮仍不可读则保留原 wake 并上抛。
        for attempt in range(2):
            try:
                cutoff = receipt_for(scheduler.store.tasks.load(str(signal.root_task_id)))
                break
            except (OSError, DataCorruptionError):
                if attempt == 1:
                    raise
    scheduler._quota_fallback_wakes.discard(signal.wake_signal_id)
    scheduler._wake_retry_after.pop(signal.wake_signal_id, None)
    # Goal 裁决恢复报告没有正文；原片报告已在首次完成时记入等待中的定时执行，不能被空报告覆盖。
    if scheduler.scheduler_service is not None and report.delivery_reason != _GOAL_DISPOSITION_RECOVERY_REASON:
        scheduler.scheduler_service.repository.record_waiting_delivery(report, now=time.time())
    cutoff_owns_next = cutoff is not None and cutoff.status in {"pending", "claimed"}
    if lifecycle_reason == "thread_goal_continue" and not cutoff_owns_next:
        if report.delivery_reason != _GOAL_DISPOSITION_RECOVERY_REASON:
            _freeze_goal_wake_settlement(scheduler.store.wakes, signal, report)
        if continue_goal_after_report(
            _background_goal_dependencies(scheduler), signal, report=report, now=now,
        ) != "settled":
            scheduler._wake_retry_after[signal.wake_signal_id] = now + 30.0
            return None
    if (lifecycle_reason in _WAIT_RESULTS and not cutoff_owns_next and cached_owner_delivery(signal) is None
            and not current_slice_stopping() and not current_slice_restart_parked()):
        from ..agent_core.orchestration.dispatch.capability_auto_sweep import settle_finished_wait

        scope = _background_claim_scope_id(scheduler.store, signal.thread_id, signal.root_task_id)
        settle_finished_wait(scheduler, signal, report, scope=scope, now=now)
    scheduler.store.wakes.mark_handled(signal.wake_signal_id, now=now)
    if cutoff_owns_next:
        publish_pending(scheduler.runtime.agent, scheduler.store, str(signal.root_task_id or ""))
    elif lifecycle_reason == WAKE_REASON and report.goal_continuation_allowed:
        _ensure_goal_progress_wake_chain(scheduler, signal, now=now)
    if lifecycle_reason == "subagent_runner_finished" and report.goal_continuation_allowed and not cutoff_owns_next:
        _ensure_goal_progress_wake_chain(scheduler, signal, now=now)
    if scheduler.scheduler_service is not None:
        scheduler.scheduler_service.reconcile_waiting_run(
            str(signal.root_task_id or ""),
            now=time.time(),
        )
    return report


# Goal 裁决恢复报告的 delivery_reason。_complete_wake_report 按它识别「本片已记账、未运行模型」，不覆盖原片交付记录。
_GOAL_DISPOSITION_RECOVERY_REASON = "goal_disposition_recovery"
_GOAL_WAKE_SETTLEMENT = "goal_slice_settlement"


# LLM: 只沿原额度耗尽分路使用固定通知；地址选择不等于送达，写入和 wake_handled 仍取真实回执。
#   reason 固定为 _QUOTA_NOTICE_REPORT_REASON，定时 run 据此结算成 failed（_finish_quota_scheduler_run）。
# 函数用途: 经原通道投递额度通知，完成后写入原会话；不调用模型或新增发送路径。
def _provider_quota_fallback_report(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    now: float,
) -> BackgroundMainAgentReport:
    """Deliver one model-independent quota notice through the normal channel."""
    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    content = (
        "当前后台任务因模型供应商额度耗尽已经暂停。已接收的数据、游标、已完成结果和待处理队列都已保留，"
        "系统不会继续使用同一额度配置反复重试。请由管理员恢复额度或切换到可用模型后，再显式恢复运行。"
    )
    channel, target = resolve_background_route(
        _background_route_dependencies(scheduler), signal.thread_id,
    )
    supports_proactive = _channel_supports_proactive(scheduler, channel, target)
    delivery_status, wake_handled = _deliver_quota_fallback(
        scheduler,
        signal,
        metadata,
        content=content,
        channel=channel,
        target=target,
        supports_proactive=supports_proactive,
    )
    if wake_handled:
        _record_quota_fallback_message(scheduler, signal, content, channel)
    return BackgroundMainAgentReport(
        thread_id=signal.thread_id,
        task_id=signal.root_task_id,
        reason=_QUOTA_NOTICE_REPORT_REASON,
        response=content,
        route_channel=channel,
        route_target=target,
        created_at=now,
        delivery_status=delivery_status,
        delivery_reason="provider_quota_system_fallback",
        wake_handled=wake_handled,
    )


def _channel_supports_proactive(
    scheduler: BackgroundMainAgentScheduler,
    channel: str,
    target: str,
) -> bool:
    try:
        return bool(target and scheduler.runtime.channels.supports_proactive(channel))
    except Exception:
        return False


# LLM: 真委派的额度阻塞仍留原wake，不准后台代主sender说话；原scheduler/其它通知保既有投递及真实回执。
# 函数用途: 按原额度路线通知普通任务，委派等待明确恢复，不伪造模型回复或已交付。
def _deliver_quota_fallback(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    metadata: dict[str, Any],
    *,
    content: str,
    channel: str,
    target: str,
    supports_proactive: bool,
) -> tuple[str, bool]:
    from .im_delegation_delivery import delegated_delivery_task

    if delegated_delivery_task(scheduler.runtime.agent, signal.thread_id, task_id=signal.root_task_id) is not None:
        return "suppressed", False  # 原额度恢复门保留同wake；不代替主sender发固定后台通知。
    if not supports_proactive:
        return "recorded", True
    receipt = scheduler.runtime.channels.deliver(
        DeliveryContext(
            channel=channel,
            target=target,
            mode="proactive",
            thread_id=signal.thread_id,
            task_id=signal.root_task_id,
            idempotency_key=f"provider-quota:{signal.wake_signal_id}",
        ),
        ReplyEnvelope(
            content=content,
            evidence_refs=tuple(
                item
                for item in (
                    str(metadata.get("task_id") or "").strip(),
                    str(metadata.get("watch_id") or "").strip(),
                )
                if item
            ),
        ),
    )
    status = str(getattr(receipt, "delivery_status", "") or "failed")
    return status, status == "sent"


# LLM: 此处只记录原后台配额失败通知并附后台不可学来源，不创建真人输入或修改投递/配额语义。
# 函数用途: 将后台配额降级通知写入会话记录，保留真实触发来源。
def _record_quota_fallback_message(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    content: str,
    channel: str,
) -> None:
    scheduler.store.messages.append(
        {
            "thread_id": signal.thread_id,
            "role": "assistant",
            "content": content,
            "channel": channel,
            "metadata": {
                "reason": "provider_quota_exhausted_fallback",
                "system_fallback": True,
                "failure_type": "provider_quota_exhausted",
                "wake_signal_id": signal.wake_signal_id,
                "task_id": signal.root_task_id,
                # 系统回退消息属于后台片：显式来源投影 fail-closed（不可学）。
                LEARNING_SOURCE_KEY: background_projection(),
            },
        }
    )


# LLM: 领域对象沿原 scheduler 读取；状态、子树、注册表及 wake 发布仍在组件需要它们时调用。
#   user_turn_gate 用同一 store 的车道闸与登记（C5/O4 用户消息先处理），与网关前台车道登记用同一个键。
# 函数用途: 为后台目标处理绑定精确能力，不查询账本、不复制 Agent/Store，也不建立新状态。
def _background_goal_dependencies(
    scheduler: BackgroundMainAgentScheduler,
) -> GoalContinuationDependencies:
    from .goal_progress_fuse import push_goal_no_progress_notice, push_goal_withheld_notice
    from .goal_runtime import raise_goal_continuation_wake
    from .run_claim import user_input_turn_gate

    config = getattr(scheduler.runtime.agent, "config", None)

    return GoalContinuationDependencies(
        goals=scheduler.store.goals,
        tasks=scheduler.store.tasks,
        goal_clock=scheduler.store.goal_clock,
        task_status=lambda thread_id, task_id: _background_task_link_status(
            scheduler.runtime.agent,
            BackgroundRunRequest(
                thread_id=thread_id, task_id=task_id, reason="thread_goal_continue",
            ),
            store=scheduler.store,
        ),
        subagent_phase=lambda task_id: _goal_subagent_phase(scheduler.runtime.agent, task_id),
        raise_wake=partial(raise_goal_continuation_wake, scheduler.store),
        goal_continuation_idle_limit=max(
            0, int(getattr(config, "goal_continuation_idle_limit", 3) or 0)
        ),
        queue_no_progress_notice=partial(
            push_goal_no_progress_notice,
            scheduler.store,
            channels=scheduler.runtime.channels,
            route_deps=_background_route_dependencies(scheduler),
        ),
        task_registry=lambda: getattr(
            getattr(getattr(scheduler.runtime, "agent", None), "local_store", None),
            "task_registry",
            None,
        ),
        user_turn_gate=partial(user_input_turn_gate, scheduler.store),
        queue_withheld_notice=partial(
            push_goal_withheld_notice,
            scheduler.store,
            channels=scheduler.runtime.channels,
            route_deps=_background_route_dependencies(scheduler),
        ),
    )


# LLM: 三个回调保持调用时读取；路由优先命中线程 binding 时不提前查询 owner，禁止增加路由缓存。
# 函数用途: 把调度器的当前线程与 owner 来源绑定成窄只读能力，供各后台来源共用。
def _background_route_dependencies(
    scheduler: BackgroundMainAgentScheduler,
) -> BackgroundRouteDependencies:
    return BackgroundRouteDependencies(
        load_thread=lambda thread_id: scheduler.store.threads.load(thread_id),
        owner_paths=partial(_background_owner_paths, scheduler),
        owner_identity=partial(_background_owner_identity, scheduler),
    )


# LLM: 保留 home_paths 先于 store、owner_home 先于 owner_home_dir/root 的查询顺序；只按需读取属性。
# 函数用途: 为路由器逐项提供原 owner 路径，不读取文件系统或推断新身份。
def _background_owner_paths(scheduler: BackgroundMainAgentScheduler) -> Iterable[str]:
    sources = [
        getattr(getattr(getattr(scheduler, "runtime", None), "agent", None), "home_paths", None),
        getattr(scheduler, "store", None),
    ]
    for source in sources:
        for attribute in ("owner_home", "owner_home_dir", "root"):
            yield str(getattr(source, attribute, "") or "")


# LLM: 仅在线程绑定和路径均未提供可外发身份后读取原 owner 属性，不把 local 当成外发通道。
# 函数用途: 提供当前 owner 的显式通道与编号；是否可外发由路由模块的既有声明决定。
def _background_owner_identity(scheduler: BackgroundMainAgentScheduler) -> tuple[str, str]:
    home = getattr(getattr(getattr(scheduler, "runtime", None), "agent", None), "home_paths", None)
    return (
        str(getattr(home, "owner_provider", "") or "").strip(),
        str(getattr(home, "owner_id", "") or "").strip(),
    )


def _background_claim_scope_id(
    store: object,
    thread_id: str,
    task_id: str,
    pending_run: dict | None = None,
) -> str:
    """仅排队预判可用待绑定的运行；真正领取和恢复只读精确 TaskLink。"""
    selected_thread = str(thread_id or "").strip()
    selected_task = str(task_id or "").strip()
    if not selected_thread or not selected_task:
        return ""
    try:
        link, error = store.tasks.link_report(selected_thread, selected_task)
        if error is not None:
            return ""
    except Exception:
        return ""
    if link is None and pending_run is not None:
        from ..scheduler.service import initial_task_scope

        if initial_task_scope(pending_run) != "detached":
            return ""
    elif (
        link is None
        or str(getattr(link, "cancellation_scope", "") or "").strip().lower() != "detached"
    ):
        return ""
    from .run_claim import detached_task_claim_scope_id

    return detached_task_claim_scope_id(selected_thread, selected_task)


# LLM: BackgroundMainAgentRuntime is the root conversation executor. Exact ids
# that resolve in the canonical SubAgentManager belong to their child thread
# and runner, even when a stale policy/wake incorrectly points at the root
# conversation. Do not infer this boundary from id prefixes or prose.
# 函数用途: 判断某个任务是否由子代理 runner 独占续跑，防止主代理权限串进 child 工作区。
def _subagent_runner_owns_task(agent: object | None, task_id: object) -> bool:
    selected = str(task_id or "").strip()
    manager = getattr(agent, "subagents", None)
    if not selected or manager is None or not callable(getattr(manager, "load", None)):
        return False
    try:
        task = manager.load(selected)
    except (FileNotFoundError, OSError, TypeError, ValueError):
        return False
    return str(getattr(task, "id", "") or "").strip() == selected


# LLM: 这里只解析当前权威查询入口，不调用、不捕获读取异常；具体阻断查询及日志归恢复组件。
# 函数用途: 将当前运行器的恢复库接到窄能力接口，运行器更新后仍读取当前对象。
def _background_recovery_checker(runtime: object):
    agent = getattr(runtime, "agent", None)
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    return getattr(repo, "main_agent_recovery_block_for_task", None)


# LLM: 只绑定本次所需窄查询；原来源在 claim 后重读，不缓存准入结论，来源退休和失败写账仍归 runtime。
# 函数用途: 为一片后台执行列明依赖，沿原模型入口与 claim 账本运行，避免领取间隙已消费的快照再次执行。
def _background_claim_dependencies(
    scheduler: BackgroundMainAgentScheduler,
    *,
    attempt: background_claim.BackgroundClaimAttempt | None = None,
) -> background_claim.BackgroundClaimDependencies:
    from .execution_threads import delegated_turn_id

    repository = getattr(getattr(scheduler.runtime.agent, "subagents", None), "runtime_db", None)
    return background_claim.BackgroundClaimDependencies(
        attempt=attempt,
        claims=scheduler.store.claims,
        claim_scope_id=partial(_background_claim_scope_id, scheduler.store),
        child_owns_task=lambda task_id: _subagent_runner_owns_task(
            getattr(scheduler.runtime, "agent", None), task_id,
        ),
        terminal_task=lambda kwargs: _claimed_background_task_is_terminal(
            scheduler.runtime.agent, scheduler.store, kwargs,
        ),
        recovery_block=scheduler._recovery_guard.block_for_task,
        recovery_claim_scope=getattr(repository, "recovery_claim_scope", None),
        claim_lane=scheduler.store.claims.holding,
        register_lost_attempt=repository and partial(
            repository.register_lost_attempt, owner_id=scheduler.runtime.agent.home_paths.owner_id),
        restart_pending_wake=scheduler.store.wakes.pending_one,
        source_admission=partial(
            _background_wake_source_admission,
            scheduler.store.wakes.pending_one,
            guidance_store=scheduler.store.guidance,
            session_tasks=scheduler.store.session_tasks,
        ),
        retire_source=partial(_retire_terminal_background_source, scheduler.store),
        close_out_source=partial(close_out_abandoned_source, scheduler.runtime.agent),
        run_once=scheduler.runtime.run_once,
        runtime_facts=scheduler._runtime_facts,
        record_policy_failure=scheduler._record_policy_failure,
        lease_seconds=scheduler.claim_ttl_seconds,
        heartbeat_interval_seconds=scheduler.claim_heartbeat_interval_seconds,
        bound_delivery_turn=partial(delegated_turn_id, scheduler.store),
        claim_clock=None if _EXPLICIT_BACKGROUND_CLOCK.get() else time.time,
        pending_delivery=lambda kwargs: _has_pending_canonical_delivery(scheduler.store, kwargs),
        failed_root_admission=partial(_failed_background_root_admission, scheduler.runtime.agent),
    )


def _failed_background_root_admission(agent, kwargs, eligibility):
    from .background_recovery import failed_root_can_resume
    from .process_events import process_completion_delivery_state
    from .session_task_report import delegated_result_report_pending

    store = agent.conversation_store
    thread_id, task_id = kwargs["thread_id"], kwargs["task_id"]
    signal = kwargs.get("wake_signal")
    if (_has_pending_canonical_delivery(store, kwargs)
            or delegated_result_report_pending(agent, thread_id, task_id=task_id)
            or (isinstance(signal, WakeSignal) and signal.thread_id == thread_id and signal.root_task_id == task_id
                and process_completion_delivery_state(agent, signal) == "ready")):
        return True  # 冻结结果补报不重开模型轮；实际领取执行代次还要核验授权。
    if kwargs.get("reason") in {SESSION_TASK_WAKE_REASON, "scheduled_job_due"}:
        return True  # 委派/定时由各自宿主核实派活或领取身份，模型挂载时仍有事务检查。
    row = agent.subagents.runtime_db.get_agent_run(eligibility["agent_run_id"])
    if row is None or row["status"] != "failed" or row["current_attempt_id"] != eligibility["attempt_id"]:
        return None
    if agent.subagents.runtime_db.failed_attempt_background_resumable(eligibility["attempt_id"]):
        return True
    return failed_root_can_resume(agent, thread_id=thread_id, task_id=task_id,
                                  run_id=row["run_id"], attempt_id=eligibility["attempt_id"],
                                  agent_run_id=eligibility["agent_run_id"])


def _has_pending_canonical_delivery(store, kwargs: dict) -> bool:
    wake = kwargs.get("wake_signal")
    wake_id = wake.get("wake_signal_id") if isinstance(wake, dict) else getattr(wake, "wake_signal_id", "")
    if not wake_id:
        return False
    pending = store.wakes.pending_one(wake_id)
    return pending is not None and cached_owner_delivery(pending) is not None


# LLM: 只按原信封 ID 读 pending 队列并核对 thread/task/reason；任一成员已消费则保留其余成员等待重新选批。
# 函数用途: 从原权威队列刷新已选批次，保留冻结交付和最新元数据，不创建状态副本或消费回执。
def _refresh_pending_wake_signal(pending_one, signal: WakeSignal) -> WakeSignal | None:
    signals = []
    for wake_id in _background_wake_signal_ids(signal.to_dict()):
        current = pending_one(wake_id)
        if (
            current is None
            or current.wake_signal_id != wake_id
            or current.thread_id != signal.thread_id
            or current.root_task_id != signal.root_task_id
            or current.reason != signal.reason
        ):
            return None
        signals.append(current)
    return _batched_wake_signal(tuple(signals)) if signals else None


# LLM: claim 模块只持有本只读来源查询；已处理、变化与损坏不得开模型轮，原 policy/observation 后备语义不变。
# 函数用途: 在取得精确执行租约后最后核对信封，已消费或冻结内容变化时释放本片，留给原队列重新选择。
def _background_wake_source_admission(
    pending_one, signal: object, *, guidance_store: object = None, session_tasks: object = None,
) -> str:
    if not isinstance(signal, WakeSignal):
        return ""
    try:
        current = _refresh_pending_wake_signal(pending_one, signal)
    except Exception:
        return "wake_source_unreadable"
    if current is None:
        return "wake_source_not_pending"
    if current != signal:
        return "wake_source_changed"
    return _session_message_consumed_admission(current, guidance_store=guidance_store) or _session_task_body_admission(
        current, guidance_store=guidance_store, session_tasks=session_tasks,
    )


# 消息回执里"内容确实已被消费掉"的状态集合：只有 consumed（模型已对带着这条消息的调用作出返回）。
_SESSION_MESSAGE_CONSUMED_STATUSES = frozenset({"consumed"})


# LLM: 会话消息唤醒的内容可能**已经被目标自己的前台回合消费掉了**（目标当时正忙，消息在安全点注入并确认）。
#   这时再为这条唤醒开一轮，只会跑出一次没有新输入的空回合（观察项②）。
#   判据只用**真实存在的结构化事实**：唤醒 metadata 里那条消息的键（SESSION_MESSAGE_KEY_FIELD）对应的回执是否为 consumed
#   （模型已对带着它的调用作出返回）；没有这个键就无法确认，照常开回合。
#   回执状态全集见 store_guidance_records.py：pending / reserved / submitted / consumed / rejected，其余都不算已消费：
#   - reserved、submitted 可逆：调用失败会退回 reserved，release_reserved 会把提交前死掉的预留写回 pending；
#   - rejected 不等于送达：B 忙时消息已注入、在途调用未返回就被 /stop，终结时 reject_reserved 把它改成 rejected，
#     这条消息仍要靠唤醒回合交给 B（ae 在真实链路里复现）；rejected 怎样重新投递随去重改造一起定。
#   读不到回执或读取抛异常一律照常开回合（fail open，宁可多跑一轮也不误吞真实工作）。
#   会话消息达到释放上限、回执 rejected 且 migration.rejection_code 为 SESSION_MESSAGE_RELEASE_LIMIT_REACHED 时，
#   不会再有回合认领它，返回 SESSION_MESSAGE_ABANDONED_ADMISSION；普通 rejected（没有这个码）照常开回合。
#   返回这两个"来源已处理完"的准入码时，run_claimed 除结 claim 外还经 retire_source 把唤醒结案
#   （来源已处理完），不留在 pending 每拍被重新认领。
# 函数用途: 会话消息唤醒的投递若已被消费，就判定本片无需执行。
def _session_message_consumed_admission(signal: WakeSignal, *, guidance_store: object = None) -> str:
    if str(signal.reason or "").strip().lower() != SESSION_MESSAGE_WAKE_REASON:
        return ""
    from .session_messaging import SESSION_MESSAGE_KEY_FIELD

    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    # 这次唤醒投递的是哪条消息，由发送方写进唤醒 metadata；没有这个键就无法确认，照常开回合，不按会话对拼旧键。
    dedupe_key = str(metadata.get(SESSION_MESSAGE_KEY_FIELD) or "").strip()
    guidance = guidance_store
    if not dedupe_key or guidance is None:
        return ""
    try:
        receipt = guidance.receipt(dedupe_key)
    except Exception:  # noqa: BLE001 - 读不到回执不当作"已消费"
        return ""
    if receipt is None:
        return ""
    status = str(getattr(receipt, "status", "") or "").strip().lower()
    if status in _SESSION_MESSAGE_CONSUMED_STATUSES:
        return background_claim.SESSION_MESSAGE_CONSUMED_ADMISSION
    return background_claim.SESSION_MESSAGE_ABANDONED_ADMISSION if _receipt_abandoned(receipt) else ""


# LLM: 派活唤醒的正文已被放弃（后台片反复没消费就结束，回执 rejected 且带 SESSION_MESSAGE_RELEASE_LIMIT_REACHED）时，重跑只会是
#   没有任务内容的空回合：判为来源已放弃（SESSION_TASK_BODY_ABANDONED_ADMISSION），run_claimed 先经 close_out_source 把任务收成
#   failed 并回报派活方，再结案唤醒（3a 裁定；与会话消息的 session_message_abandoned 同一判据 _receipt_abandoned）。
#   正文已消费不算来源处理完：派活回合会跨好几片（例如等子代理完成），后续片照常执行。正文键只从任务记录的 body_dedupe_key 取；
#   读不到任务或回执、读取抛异常都照常开回合（fail open）。只读。
# 函数用途: 派活唤醒的正文若已被放弃，就判定这条来源不必再执行。
def _session_task_body_admission(
    signal: WakeSignal, *, guidance_store: object = None, session_tasks: object = None,
) -> str:
    metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
    task_id = str(metadata.get("session_task_id") or "").strip()
    if str(signal.reason or "").strip().lower() != SESSION_TASK_WAKE_REASON or not task_id:
        return ""
    if guidance_store is None or session_tasks is None:
        return ""
    try:
        task = session_tasks.load(task_id)
        body_key = str(getattr(task, "body_dedupe_key", "") or "").strip()
        receipt = guidance_store.receipt(body_key) if body_key else None
    except Exception:  # noqa: BLE001 - 读不到任务或回执不当作"已放弃"
        return ""
    return background_claim.SESSION_TASK_BODY_ABANDONED_ADMISSION if _receipt_abandoned(receipt) else ""


# LLM: 会话消息与派活正文共用的"已放弃"判据：回执 rejected 且 migration.rejection_code 为 SESSION_MESSAGE_RELEASE_LIMIT_REACHED
#   （释放满上限）。普通 rejected（被取消、插话被拒等，没有这个码）不算。只读回执对象。
# 函数用途: 判断一条宿主投递回执是否已因释放满上限被放弃。
def _receipt_abandoned(receipt: object) -> bool:
    from .session_messaging import SESSION_MESSAGE_RELEASE_LIMIT_REACHED

    status = str(getattr(receipt, "status", "") or "").strip().lower()
    migration = getattr(receipt, "migration", None)
    rejection_code = str(migration.get("rejection_code") or "") if isinstance(migration, dict) else ""
    return status == "rejected" and rejection_code == SESSION_MESSAGE_RELEASE_LIMIT_REACHED


# LLM: 策略执行经独立 claim 组件领取和结算；执行后才重读进度账，来源确认及写账顺序保持。
# 类用途: 编排到期策略和来源确认，租约交给窄依赖组件；联测后台调度、恢复及供应退避。
class _BackgroundSchedulerExecutionMixin:

    # LLM: 旧目标周期策略一次迁移为 canonical Goal wake；普通策略保留原准入和落账顺序。
    # 成功回合后读取当时的计数交给纯策略计算，不复用运行前 metadata 快照；同步后台策略回归。
    # 函数用途: 运行到期策略并更新持久进度；旧 Goal 轮询只迁移事件，不直接再调用模型。
    def _run_due_policy(
        self, policy: ProgressPolicy, *, now: float
    ) -> BackgroundMainAgentReport | None:
        metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
        if metadata.get("tool") == "goal_progress_continuation" and metadata.get("kind") == "subagent_progress_watch":
            ensure_goal_progress_continuation(
                self.runtime.agent, task_id=policy.task_id, thread_id=policy.thread_id, store=self.store, now=now,
            )
            self.store.progress.disable(policy.policy_id)
            return None
        if str(metadata.get("kind") or "") == "subagent_progress_watch":
            watched = str(metadata.get("watch_run_id") or "").strip()
            if watched:
                # 陈旧 wait policy 退休:watch 目标已终态(subagent BLOCKED/完成等)
                # 的 policy 不再调度——它只证明「盯过」,不证明任何 run 在执行,
                # 留着只会每 interval 空转一次唤醒(真机 2026-08-09:已 BLOCKED 的
                # fixer 仍有 enabled watch policy,300s 一轮空转;且这类 policy 的
                # task_id 直接就是被 watch 的子代理 ID,watch 目标≠「调度归属
                # 之外的对象」——判定只看 watch 目标终态,不看它是否等于 task_id)。
                # self-watch(watch_run_id 空)是 interval 唤醒自己,不在此列。
                # 终态判定复用后台准入的同一把尺,不引自然语言。
                status = _background_task_link_status(
                    self.runtime.agent,
                    BackgroundRunRequest(
                        thread_id=policy.thread_id,
                        task_id=watched,
                        reason="progress_policy_watch_retire",
                    ),
                    store=self.store,
                )
                if status.upper() in _POLICY_RETIRE_TERMINAL_STATUSES:
                    try:
                        self.store.progress.disable(policy.policy_id)
                    except Exception:  # best-effort: 已知终态策略的禁用失败不阻断终态过滤，后续维护可重试。
                        pass
                    return None
        report = background_claim.run_claimed(
            _background_claim_dependencies(self),
            {
                "thread_id": policy.thread_id,
                "task_id": policy.task_id,
                "reason": _progress_policy_run_reason(policy),
                "route_channel": policy.route_channel,
                "route_target": policy.route_target,
                "now": now,
                "wake_signal": _progress_policy_wake_payload(policy),
            }
        )
        if report is not None:
            metadata_updates = {}
            # 问题6:成功 run 清零失败账(failure_count=0),退避/退休账目复原——
            # 一旦恢复,policy 回正常 interval,绝不带着旧失败历史继续减速。
            metadata_updates["failure_count"] = 0
            reported_metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
            self.store.progress.mark_reported(
                policy.policy_id,
                now=now,
                no_progress_streak=next_no_progress_streak(
                    reported_metadata.get("no_progress_streak"), report.material_progress_count,
                ),
                metadata_updates=metadata_updates,
            )
        return report

    # LLM: 只按 wake 的 policy_id 更新原 Store；供应瞬时、配置暂缺、环境级故障与额度用完由调用方排除
    #   （background_claim._counts_as_policy_failure），不改变退避和退休记账顺序。
    # 函数用途: 失败回合后保存次数和下次到期时间，连续三次停用策略；记账异常只记录警告。
    def _record_policy_failure(self, kwargs: dict) -> None:
        """失败续跑记账:policy 退避 + 连续失败退休。

        只认结构化信号:kwargs 的 wake_signal 里 policy_id(policy 触发 run 时由
        _progress_policy_wake_payload 注入)。无 policy_id/policy 已不存在 → 跳过。
        退休(连续 3 次失败)后 policy 离开 due 扫描,任务保持失败态等用户,绝不
        无限重试;账目保留在 metadata,成功路径 mark_progress_reported 清零复原。
        """
        try:
            wake = kwargs.get("wake_signal")
            policy_id = ""
            if isinstance(wake, dict):
                policy_id = str(wake.get("policy_id") or "")
            elif wake is not None:
                policy_id = str(getattr(wake, "policy_id", "") or "")
            if not policy_id:
                return
            policy = self.store.progress.load(policy_id)
            if policy is None:
                return
            metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
            failures = max(0, int(metadata.get("failure_count") or 0)) + 1
            backoff = policy_failure_backoff(failures, policy_id)
            # 策略失败优先沿 run 的调度时刻 kwargs["now"]，claim 最终结算仍用实时钟；
            # 缺失时回落真实时钟。测试用注入时钟可精确断言,生产行为不变。
            try:
                recorded_at = float(kwargs.get("now") or 0.0) or now()
            except (TypeError, ValueError):
                recorded_at = now()
            self.store.progress.mark_failed(
                policy_id,
                now=recorded_at,
                backoff_seconds=backoff,
                failure_count=failures,
                retire_after=_POLICY_FAILURE_RETIRE_AFTER_COUNT,
            )
            if failures >= _POLICY_FAILURE_RETIRE_AFTER_COUNT:
                _HEARTBEAT_LOGGER.warning(
                    "progress policy retired after %s failures: policy_id=%s backoff=%s",
                    failures,
                    policy_id,
                    backoff,
                )
        except Exception:
            # 记账失败绝不能让主流程连带崩:失败本身已由 claims.finish 记录,
            # 这里只是补 policy 退避账,最坏情况退回旧行为(下次仍 due)。
            _HEARTBEAT_LOGGER.warning("record policy failure failed", exc_info=True)

    def _mark_signal(self, signal: WakeSignal, current: float, handled: set[str]) -> None:
        self.store.wakes.mark_handled(signal.wake_signal_id, now=current)
        handled.add(signal.wake_signal_id)

    # LLM: sampled_at 是本次模型轮开始的结构化时刻；晚于它创建的 sibling 是新事实，
    #   必须留在 pending 队列触发下一轮，不能被当前回复顺带确认。
    # 函数用途: 同批确认采样前已经存在的成功通知，并保留采样期间新到的完成通知。
    def _mark_sibling_signals(
        self,
        signals: list[WakeSignal],
        primary: WakeSignal,
        current: float,
        handled: set[str],
        *,
        sampled_at: float,
    ) -> None:
        for signal in signals:
            created_at = float(getattr(signal, "created_at", 0.0) or 0.0)
            if (
                signal.wake_signal_id not in handled
                and not _is_scheduler_wake_signal(signal)
                and _same_successful_completion_batch(primary, signal)
                and 0 < created_at <= sampled_at
            ):
                self._mark_signal(signal, current, handled)

    def _config_limit(self, key: str) -> int:
        return _agent_config_int(getattr(getattr(self.runtime, "agent", None), "config", None), key)

    def _runtime_facts(self) -> dict[str, object]:
        agent = getattr(self.runtime, "agent", None)
        return {
            "current_tool": str(getattr(agent, "_current_tool", "") or ""),
            "last_progress_at": float(getattr(agent, "_last_progress_at", 0.0) or 0.0),
            "last_progress_summary": str(getattr(agent, "_last_progress_summary", "") or ""),
            # 旧 claim 保留字典字段；{} 表示未采样。恢复上下文与 /status 另按可见范围取树。
            "tree_status_buckets": {},
            "progress_policy_load_errors": list(self.last_progress_policy_load_errors),
            "progress_policy_suppressed": list(self.last_progress_policy_suppressed),
        }


# LLM: 只组装既有消费、维护、唤醒和执行车道；Goal/路由组件不接管租约或新增可变状态。
# 类用途: 连接单 Gateway 的后台调度能力，构造寿命、配置和进程内状态保持原边界。
class BackgroundMainAgentScheduler(
    _BackgroundSchedulerThreadLaneMixin,
    _BackgroundSchedulerTickMixin,
    _BackgroundSchedulerWakeMixin,
    _BackgroundSchedulerExecutionMixin,
):
    # LLM: Diagnostic rows belong to the current background worker thread so
    # concurrent conversation lanes cannot leak policy facts into one another.
    # 函数用途: 读取当前会话车道这一轮的 policy 加载错误。
    @property
    def last_progress_policy_load_errors(self) -> list[dict[str, object]]:
        return list(getattr(self._diagnostics, "policy_load_errors", []))

    # LLM: Assignment replaces only this worker's bounded diagnostic snapshot.
    # 函数用途: 为当前后台车道保存 policy 加载错误。
    @last_progress_policy_load_errors.setter
    def last_progress_policy_load_errors(self, value: list[dict[str, object]]) -> None:
        self._diagnostics.policy_load_errors = list(value or [])

    # LLM: Suppression diagnostics are thread-local for the same reason as load errors.
    # 函数用途: 读取当前会话车道本轮被暂停的 policy 事实。
    @property
    def last_progress_policy_suppressed(self) -> list[dict[str, object]]:
        rows = getattr(self._diagnostics, "policy_suppressed", None)
        if not isinstance(rows, list):
            rows = []
            self._diagnostics.policy_suppressed = rows
        return rows

    # LLM: Keep a mutable per-thread list because existing policy gates append rows in place.
    # 函数用途: 替换当前后台车道的 policy 暂停诊断快照。
    @last_progress_policy_suppressed.setter
    def last_progress_policy_suppressed(self, value: list[dict[str, object]]) -> None:
        self._diagnostics.policy_suppressed = list(value or [])

    # LLM: 恢复守卫与本实例同寿命，仅去重日志；真实状态按调用时从 RuntimeRepository 重读。
    # 租约配置仍在这里归一化，领取、续租和结算由同一 claim 域执行，联测后台及前台共享车道。
    # 函数用途: 组装单 Gateway 的后台消费者、恢复守卫及进程内退避/观测状态。
    def __init__(self, config: dict):
        from ..user_space import kept_files

        kept_files.declare_writable_process()
        self.runtime = config["runtime"]
        self.store = config["store"]
        self._diagnostics = threading.local()
        self.collaboration_store = config.get("collaboration_store") or getattr(
            self.runtime.agent,
            "collaboration_store",
            None,
        )
        self.scheduler_service = config.get("scheduler_service") or getattr(
            self.runtime.agent,
            "scheduler_service",
            None,
        )
        agent_config = getattr(getattr(self.runtime, "agent", None), "config", None)
        claim_ttl = config.get(
            "claim_ttl_seconds",
            _agent_config_int(agent_config, "background_claim_ttl_seconds"),
        )
        # 心跳间隔只按 TTL 推导；构造参数里的 claim_heartbeat_interval_seconds 仅供测试显式加速。
        heartbeat_interval = config.get("claim_heartbeat_interval_seconds")
        self.claim_ttl_seconds = max(1, int(claim_ttl or 1))
        self.claim_heartbeat_interval_seconds = claim_heartbeat_interval_seconds(
            ttl_seconds=self.claim_ttl_seconds,
            configured_interval_seconds=heartbeat_interval,
        )
        self.last_progress_policy_load_errors: list[dict[str, object]] = []
        self.last_progress_policy_suppressed: list[dict[str, object]] = []
        self._last_supervision_at = 0.0
        self._supply_backoff = _supply_backoff_from_agent(self.runtime.agent)
        if hasattr(self.runtime.agent, "__dict__"):
            self.runtime.agent._background_supply_backoff = self._supply_backoff
        if supervision := getattr(self.scheduler_service, 'round_supervision', None):
            supervision.provider_ready_at = self._supply_backoff.next_attempt_at
        self._wake_retry_after: dict[str, float] = {}
        self._quota_fallback_wakes: set[str] = set()
        self._gateway_wakes_clean_revision: int | None = None
        self._gateway_obs_clean_state: tuple[int, tuple[int, int] | None] | None = None
        self._gateway_progress_idle_state: tuple[int, tuple[int, int, int, int, int] | None, float] | None = None
        self._process_completions_checked = False
        self._cached_process_root: tuple[object, object, Path | None] | None = None
        self._process_completions_idle_stamp: tuple[str, tuple[int, int, int, int, int] | None] | None = None
        self._learning_repair_checked = False
        self._learning_repair_idle_stamp: tuple[int, int, int, int, int] | None = None
        self._runtime_wake_idle_state: tuple[Path, int, float, tuple[int, int]] | None = None
        if isinstance(self.store, ConversationStore):
            install_observation_planner_notifier(self.store.observations)
            install_progress_planner_notifier(self.store.progress)
        # 只捕获运行时；经 self 反指调度器会让全部已退场 owner 一直等到循环回收。
        self._recovery_guard = BackgroundRecoveryGuard(partial(_background_recovery_checker, self.runtime))


# LLM: 只投影当前进度策略及其显式请求代次，不从等待原因正文推导调度或执行身份。
# 函数用途: 将到期策略转换成模型可见的唤醒事实，保留原登记原因和目标引用。
def _progress_policy_wake_payload(policy: ProgressPolicy) -> dict[str, object]:
    metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
    payload: dict[str, object] = {
        "kind": "progress_policy_due",
        "reason": "scheduled_progress_report",
        "policy_id": policy.policy_id,
        "task_id": policy.task_id,
        "interval_seconds": policy.interval_seconds,
        "wait_reason": str(metadata.get("reason") or ""),
        "registered_by_tool": str(metadata.get("tool") or ""),
        "watch_run_id": str(metadata.get("watch_run_id") or ""),
    }
    conversation_request_id = str(metadata.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip()
    if conversation_request_id:
        # task_id 是持久调度身份，conversation_request_id 是同一普通用户回合的
        # Todo/工具轨迹展示代次。二者必须并存，不能拿 task-path 或 task_id 冒充后者。
        payload["metadata"] = {
            CONVERSATION_REQUEST_ID_ATTR: conversation_request_id,
        }
    return payload


def _progress_policy_run_reason(policy: ProgressPolicy) -> str:
    return "scheduled_progress_report"


# LLM: 子代理终态只结束一次整合回合；后续运行仍以精确 active Goal 为准，不读取 Todo 文本或数量。
# 函数用途: 子代理返回后的目标整合轮结束时补一个去重续跑事件，普通任务不自动续跑。
def _ensure_goal_progress_wake_chain(
    scheduler: BackgroundMainAgentScheduler,
    signal: WakeSignal,
    *,
    now: float,
) -> None:
    try:
        task_id = str(getattr(signal, "root_task_id", "") or "").strip()
        thread_id = str(getattr(signal, "thread_id", "") or "").strip()
        agent = getattr(scheduler.runtime, "agent", None)
        ensure_goal_progress_continuation(
            agent,
            task_id=task_id,
            thread_id=thread_id,
            store=scheduler.store,
            now=now,
        )
    except Exception:
        _HEARTBEAT_LOGGER.warning("goal-progress wake chain ensure failed", exc_info=True)


# LLM: 只认 active Goal 与 active task；沿唯一 goal wake 去重，不再创建由 Todo 驱动的第二套周期策略。
# 函数用途: 在安全回合边界为持久目标安排下一轮；子代理尚在工作时留给生命周期事件接续。
def _ensure_goal_progress_continuation_once(
    agent: object,
    *,
    selected_store: ConversationStore,
    task_id: str,
    thread_id: str,
    now: float | None,
    goal_id: str,
) -> tuple[bool, bool]:
    """执行单次 Goal 续跑链校验与唤醒发布；返回 `(是否已入队, 是否可能为瞬态空读导致未入队)`。"""
    resolved_thread_id = str(thread_id or "").strip() or _thread_id_for_task(selected_store, task_id)
    if not resolved_thread_id:
        return False, True
    try:
        goal = selected_store.goals.load(resolved_thread_id, goal_id=goal_id, task_id=task_id)
    except KeyError:
        return False, True
    except (DataCorruptionError, ValueError) as exc:
        # GoalStore 会把文件读 I/O 错误包装成 DataCorruptionError，允许由外层有界重试一次；
        # 选择歧义（ValueError）属于确定性冲突不重试，均不阻断回合收尾。
        _HEARTBEAT_LOGGER.warning(
            "goal continuation skipped code=%s task_id=%s effect_outcome=%s next_action=%s error=%s",
            "GOAL_STATE_UNREADABLE",
            task_id,
            "not_started",
            "repair or remove the unreadable goal file",
            exc,
        )
        return False, isinstance(exc, DataCorruptionError)
    if goal is None:
        return False, True
    if (
        str(getattr(goal, "task_id", "") or "").strip() != task_id
        or str(getattr(goal, "status", "") or "").strip().lower() != "active"
    ):
        return False, False
    request = BackgroundRunRequest(thread_id=resolved_thread_id, task_id=task_id, reason="thread_goal_continue")
    task_status = _background_task_link_status(agent, request, store=selected_store)
    if task_status != "active":
        return False, task_status == ""
    phase, state_error = _goal_subagent_phase(agent, task_id)
    if phase == "subagents_active":
        return False, False
    if state_error:
        return False, True
    from .goal_runtime import raise_goal_continuation_wake

    raise_goal_continuation_wake(selected_store, goal, now=now)
    return True, False


def ensure_goal_progress_continuation(
    agent: object | None,
    *,
    task_id: str,
    thread_id: str = "",
    store: ConversationStore | None = None,
    now: float | None = None,
    goal_id: str = "",
) -> bool:
    """保持显式目标的单一事件续跑链，普通任务不会因此获得执行权。"""
    task_id = str(task_id or "").strip()
    if agent is None or not task_id:
        return False
    selected_store = store or getattr(agent, "conversation_store", None)
    if selected_store is None:
        return False
    # 对瞬态读取空串或单次 I/O 异常做有界 1 次重试，连续两次异常原样上抛。
    for attempt in range(2):
        try:
            published, retryable = _ensure_goal_progress_continuation_once(
                agent,
                selected_store=selected_store,
                task_id=task_id,
                thread_id=thread_id,
                now=now,
                goal_id=goal_id,
            )
        except Exception as exc:
            if attempt == 1:
                raise
            _HEARTBEAT_LOGGER.warning(
                "goal continuation ensure attempt failed; retrying once code=%s task_id=%s "
                "effect_outcome=%s next_action=%s error=%s",
                "GOAL_ENSURE_CONTINUATION_RETRYING",
                task_id,
                "not_yet_raised",
                "retrying idempotent ensure_goal_progress_continuation once",
                exc,
            )
            continue
        if published or not retryable:
            return published
    return False


def _thread_id_for_task(store: ConversationStore, task_id: str) -> str:
    try:
        thread = store.tasks.thread_for(task_id)
    except Exception:
        return ""
    return str(getattr(thread, "thread_id", "") or "").strip()


# LLM: 周期性孤儿 supervision(worker-pool self-healing 的 reconcile 环,零 LLM 成本):
#   事件唤醒只覆盖"有人发信号"的死亡;宿主进程被 SIGKILL/断电类静默死亡不发任何 wake,
#   而定时提醒策略只有模型调过 wait 才存在——这里按 orphan_supervision_interval_seconds
#   (默认 60s,0=关)在调度器 tick 里兜底巡查:盯守死岗补建接管 + durable 复活可派孤儿。
#   无候选即 no-op(list_runs 有 mtime 缓存,近零开销);绝不外抛。
def _maybe_supervise_orphans(scheduler: BackgroundMainAgentScheduler, now: float) -> None:
    interval = scheduler._config_limit("orphan_supervision_interval_seconds")
    if interval <= 0 or (now - scheduler._last_supervision_at) < interval:
        return
    scheduler._last_supervision_at = now
    try:
        from ..agent_core.orchestration.dispatch.capability_auto_sweep import (
            supervise_stalled_orphans,
        )

        supervise_stalled_orphans(scheduler.runtime.agent)
    except Exception:
        _HEARTBEAT_LOGGER.debug("orphan supervision sweep failed", exc_info=True)


def _prefer_progress_policy(first: ProgressPolicy, second: ProgressPolicy) -> ProgressPolicy:
    first_score = (first.last_report_at, first.next_due_at, first.policy_id)
    second_score = (second.last_report_at, second.next_due_at, second.policy_id)
    return second if second_score > first_score else first


def _runnable_due_policies(
    store,
    policies: list[ProgressPolicy],
    *,
    now: float,
    agent: object | None = None,
) -> tuple[list[ProgressPolicy], list[tuple[ProgressPolicy, str]]]:
    selected_by_key: dict[tuple[str, str, str, str], ProgressPolicy] = {}
    suppressed: list[tuple[ProgressPolicy, str]] = []
    for policy in policies:
        reason = _progress_policy_suppression_reason(store, policy, now=now, agent=agent)
        if reason:
            suppressed.append((policy, reason))
            continue
        key = (policy.thread_id, policy.task_id, policy.route_channel, policy.route_target)
        existing = selected_by_key.get(key)
        if existing is None:
            selected_by_key[key] = policy
            continue
        selected = _prefer_progress_policy(existing, policy)
        skipped = existing if selected is policy else policy
        selected_by_key[key] = selected
        suppressed.append((skipped, "duplicate_policy"))
    return list(selected_by_key.values()), suppressed


def _progress_policy_suppression_reason(
    store, policy: ProgressPolicy, *, now: float, agent: object | None = None
) -> str:
    if _is_legacy_child_watch_backstop_policy(policy):
        return "child_watch_backstop_policy"
    if _is_legacy_audit_root_poll_policy(policy):
        return "audit_root_poll_policy"
    if _is_legacy_audit_policy(store, policy):
        return "legacy_audit_task_policy"
    from .input_dependencies import task_has_waiting_input
    if agent is not None and task_has_waiting_input(agent, policy.task_id):
        return "task_input_wait"
    if _is_removed_ordinary_task_resume_policy(policy):
        return "removed_ordinary_task_resume_policy"
    if _is_removed_dispatch_supervision_policy(policy):
        return "removed_dispatch_supervision_policy"
    if _subagent_runner_owns_task(agent, policy.task_id):
        return "subagent_runner_owned_policy"
    if _policy_task_link_is_terminal(store, policy):
        return "terminal_task_link"
    if _progress_policy_is_stale(policy, now=now):
        return "stale_missed_interval"
    return ""


def _is_legacy_child_watch_backstop_policy(policy: ProgressPolicy) -> bool:
    """Retire the exact marker written by the removed child-bound Audit route."""
    metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
    return (
        str(metadata.get("kind") or "") == "subagent_progress_watch"
        and str(metadata.get("tool") or "") == "watch_backlog_backstop"
    )


# LLM: 旧版 create_subagents 自动登记的模型巡场 policy 已从主链移除；
# 只按结构化 tool 标记识别并退休，不能从说明文字猜测。
# 函数用途: 找出部署升级前残留的自动子代理轮询任务，避免它继续消耗模型调用。
def _is_removed_dispatch_supervision_policy(policy: ProgressPolicy) -> bool:
    metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
    return str(metadata.get("tool") or "") == "dispatch_supervision_auto"


# LLM: Ordinary task auto-resume was removed in favor of 会话运行时 explicit
# events and a separate Goal driver. Match only the old typed marker and retire
# it; never infer migration state from prose, task titles, or timestamps.
# 函数用途: 识别升级前遗留的普通任务自动续跑策略，让调度器一次性退休而不执行模型。
def _is_removed_ordinary_task_resume_policy(policy: ProgressPolicy) -> bool:
    metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
    return str(metadata.get("kind") or "") == "ordinary_task_resume"


def _is_legacy_audit_root_poll_policy(policy: ProgressPolicy) -> bool:
    """Retire the removed periodic coordinator poll for durable Audit workers."""
    metadata = policy.metadata if isinstance(policy.metadata, dict) else {}
    return (
        str(metadata.get("kind") or "") == "named_work_progress"
        and str(metadata.get("tool") or "") == "audit_durable_backstop"
    )


def _is_legacy_audit_policy(store: object, policy: ProgressPolicy) -> bool:
    """只按原策略绑定的精确任务判定，兼容旧任务状态和字段。"""
    loader = getattr(getattr(store, "tasks", None), "load", None)
    if not callable(loader) or not policy.task_id:
        return False
    try:
        link = loader(policy.task_id)
    except (OSError, DataCorruptionError):
        return False
    return (
        link is not None
        and getattr(link, "task_id", "") == policy.task_id
        and getattr(link, "thread_id", "") == policy.thread_id
        and getattr(link, "work_kind", "") == "audit"
    )


# LLM: 优先按 policy.task_id 单条读取任务关联判断终态，不兼容直读的测试桩回退 list(thread_id)。
# 函数用途: 判断进度策略观察的任务关联是否已进入可退休终态。
def _policy_task_link_is_terminal(store, policy: ProgressPolicy) -> bool:
    if not policy.task_id:
        return False
    tasks_store = getattr(store, "tasks", None)
    load_report = getattr(tasks_store, "load_report", None)
    if callable(load_report):
        try:
            link, error = load_report(policy.task_id)
        except Exception:
            return False
        if error is not None or link is None:
            return False
        if str(getattr(link, "thread_id", "") or "") != str(policy.thread_id or ""):
            return False
        return str(getattr(link, "status", "") or "").upper() in _POLICY_RETIRE_TERMINAL_STATUSES
    try:
        links = tasks_store.list(policy.thread_id)
    except Exception:
        return False
    for link in links:
        if (
            link.task_id == policy.task_id
            and str(link.status or "").upper() in _POLICY_RETIRE_TERMINAL_STATUSES
        ):
            return True
    return False


# LLM: 原claim领取后、模型请求构造前重查准确SessionTask；终态只结原wake，不重执或改学习候选。
#   原TaskLink/受管进程补报和委派结果补账保持；业务上下文中的身份不匹配仍拒绝，未放宽原ValueError门。
# 函数用途: 持原执行责任拦截终态任务的迟到唤醒，同时保留既有无模型补账入口。
def _claimed_background_task_is_terminal(
    agent: object,
    store: object,
    kwargs: dict,
) -> bool:
    """Recheck exact terminal state at the final background-run admission edge."""
    thread_id = str(kwargs.get("thread_id") or "").strip()
    task_id = str(kwargs.get("task_id") or "").strip()
    signal = kwargs.get("wake_signal")
    wake = signal.to_dict() if isinstance(signal, WakeSignal) else signal
    if str(kwargs.get("reason") or "").strip().lower() == "session_task" and isinstance(wake, dict):
        request = BackgroundRunRequest(thread_id=thread_id, reason="session_task", wake_signal=wake)
        session_task_id = _session_task_id_from_wake(request)
        task = store.session_tasks.load(session_task_id) if session_task_id else None
        if task is not None and task.status in SESSION_TASK_TERMINAL_STATUSES:
            if task.target_thread_id != thread_id:
                raise ValueError("business wake context identity mismatch")
            if "business_context" in task.metadata:
                from .business_contracts import BusinessExecutionContext

                context = BusinessExecutionContext.from_dict(task.metadata["business_context"])
                thread = store.threads.require(thread_id)
                if (task.task_id != context.task_id or context.owner_id != str(agent.home_paths.owner_id)
                        or thread.owner_id != context.owner_id):
                    raise ValueError("business wake context identity mismatch")
            from .host_actor import is_plugin_business_source_thread
            from .session_task_report import delegated_result_report_pending

            # 终态wake结案前先让无模型补账入口运行：委派结果还欠原sender，或插件业务任务要重报原结果。
            if delegated_result_report_pending(agent, thread_id, task_id=task_id):
                return False
            if is_plugin_business_source_thread(store, task.sender_thread_id, owner_id=str(agent.home_paths.owner_id)):
                return False
            return True
    if not thread_id or not task_id:
        return False
    from .process_events import process_completion_delivery_state
    from .session_task_report import delegated_result_report_pending

    if delegated_result_report_pending(agent, thread_id, task_id=task_id):
        return False  # 原claim只进入metadata补账入口，recover_delegated_result在模型前返回。
    if (isinstance(signal, WakeSignal)
        and signal.thread_id == thread_id and signal.root_task_id == task_id
        and signal.reason == kwargs.get("reason")
        and process_completion_delivery_state(agent, signal) == "ready"):
        return False
    status = _background_task_link_status(
        agent,
        BackgroundRunRequest(
            thread_id=thread_id,
            task_id=task_id,
            reason=str(kwargs.get("reason") or ""),
        ),
        store=store,
    )
    return status.upper() in _TASK_LINK_TERMINAL_STATUSES






# LLM: recovery-blocked policy 只能进入本轮观测投影，不得 disable 或改写 next_due_at。
# 函数用途: 记录一条因主代理 unknown 而暂停的到期策略。
def _record_recovery_blocked_policy(
    scheduler: object,
    policy: ProgressPolicy,
    recovery_block: dict[str, str],
) -> None:
    scheduler.last_progress_policy_suppressed.append(
        {
            "policy_id": policy.policy_id,
            "thread_id": policy.thread_id,
            "task_id": policy.task_id,
            "reason": "authority_recovery_required",
            "recovery_reason": str(recovery_block.get("reason") or ""),
        }
    )


def _settled_lifecycle_batch(agent: object, batch: tuple[ObservationEvent, ...]) -> bool:
    """通用观察不能由根任务终态推断结案；混合批仅识别同一孩子的完成和活动提醒。"""
    from ..contracts.protocol_status import SUBAGENT_RECOVERY_CLOSED_STATUSES

    kinds = {item.event_type for item in batch}
    mixed = len(kinds) > 1
    if not kinds <= SUBAGENT_LIFECYCLE_WAKE_REASONS:
        return False
    children = {item.source_agent_id for item in batch}
    finished: dict[str, ObservationEvent] = {}
    if mixed:
        if kinds != {"subagent_runner_finished", "subagent_activity_notice"} or not all(children):
            return False
        for item in batch:
            if item.metadata.get("task_id", item.source_agent_id) != item.source_agent_id:
                return False
            if item.event_type == "subagent_runner_finished":
                if (item.source_agent_id in finished
                        or str(item.metadata.get("status")) not in SUBAGENT_RECOVERY_CLOSED_STATUSES):
                    return False
                finished[item.source_agent_id] = item
        if finished.keys() != children:
            return False
        for item in batch:
            completion = finished[item.source_agent_id]
            if item.observed_at >= completion.observed_at and item.metadata.get("status") != completion.metadata["status"]:
                return False
    closed = all(str(item.metadata.get("status")) in SUBAGENT_RECOVERY_CLOSED_STATUSES for item in batch)
    manager = getattr(agent, "subagents", None)
    for run_id in children:
        if not run_id or manager is None:
            if mixed:
                return False
            continue
        try:
            task = manager.load(run_id)
        except FileNotFoundError:
            # 已清理的旧运行只接受封存的确定终态；活动、阻塞、失败等非确定状态均保留。
            if mixed and not closed:
                return False
            continue
        except Exception:  # noqa: BLE001 - 权威暂不可读不能结案
            return False
        if _child_awaits_parent_decision(task):
            return False
        if mixed and (getattr(task, "id", None) != run_id or getattr(task, "root_id", None) != batch[0].root_task_id
                      or getattr(task, "status", None) != finished[run_id].metadata.get("status")):
            return False
    return True


def _retire_claimed_observations(
    scheduler: BackgroundMainAgentScheduler, batch: tuple[ObservationEvent, ...], request: dict, receipt: dict,
) -> None:
    """终态 CAS 后复核原批，未知来源、换代、恢复中和待裁决的孩子均留给下拍。"""
    task_id, thread_id = request["task_id"], request["thread_id"]
    if not task_id or any(not item.observation_id or item.thread_id != thread_id or item.root_task_id != task_id
                          for item in batch):
        return
    if current_slice_stopping() or current_slice_restart_parked() or is_interrupted():
        return
    store, agent = scheduler.store, scheduler.runtime.agent
    if not _settled_lifecycle_batch(agent, batch):
        return
    selected = {item.observation_id: item for item in batch}
    ids = _terminal_observation_ids(store, thread_id, task_id, selected)
    if len(ids) != len(batch):
        return
    if scheduler._recovery_guard.block_for_task(task_id) is not None:
        return
    if not _claimed_background_task_is_terminal(agent, store, request):
        return
    current, error = store.claims.load_report(thread_id, claim_scope_id=receipt["claim_scope_id"])
    if error or current != receipt:
        return  # 复核期间另一份工作已接管这条车道。
    if not (current_slice_stopping() or current_slice_restart_parked() or is_interrupted()):
        store.observations.mark_handled(ids, now=now())


def _terminal_observation_ids(
    store: object, thread_id: str, task_id: str, requested: dict[str, ObservationEvent | None],
) -> list[str]:
    """只复核原观察 ID，不能用归档历史或同一线程的后到观察替代。"""
    if not requested:
        return []
    events, errors = store.observations.unhandled_requiring_main_report(thread_id, observation_ids=tuple(requested))
    if errors:
        return []
    link, error = store.tasks.load_report(task_id)
    if (error or link is None or link.thread_id != thread_id
            or str(link.status or "").strip().upper() not in _TASK_LINK_TERMINAL_STATUSES):
        return []
    return [item.observation_id for item in events if item.observation_id in requested
            and item.thread_id == thread_id and item.root_task_id == task_id
            and (requested[item.observation_id] is None or requested[item.observation_id] == item)
            and not _observation_waits_for_linked_wake(store, item)]


# LLM: 只结案本次确切的来源：唤醒 mark_handled、进度策略 disable；两种调用时机——任务已终态（terminal_task_link），
#   或领取后准入判定来源已处理完（会话消息内容已被消费，background_claim._SOURCE_FINISHED_ADMISSIONS）。写失败只吞掉，
#   来源留在原队列下次再判。副作用：写唤醒 handled 回执 / 停用策略。
# 函数用途: 把已经不需要再执行的后台来源（任务已终态、内容已被消费）从待处理队列里结掉。
def _retire_terminal_background_source(store: object, kwargs: dict) -> None:
    """Consume the exact wake/policy whose work is already settled: the task is terminal or the content was consumed."""
    wake = kwargs.get("wake_signal")
    if isinstance(wake, WakeSignal):
        try:
            store.wakes.mark_handled(wake.wake_signal_id, now=now())
        except Exception:  # best-effort: 业务已结算，消费失败保留原字条供后续幂等补账。
            pass
        return
    if not isinstance(wake, dict):
        return
    policy_id = str(wake.get("policy_id") or "").strip()
    if wake.get("kind") == "observation_fallback":
        thread_id, task_id = str(kwargs.get("thread_id") or ""), str(kwargs.get("task_id") or "")
        if not task_id or wake.get("root_task_id") != task_id:
            return
        requested = dict.fromkeys(wake.get("observation_ids") or ())
        ids = _terminal_observation_ids(store, thread_id, task_id, requested)
        if ids:
            # 观察账只收一个位置参数（精确 ID 列表）；写失败照常上抛，观察留在原账下一拍再结。
            store.observations.mark_handled(ids, now=now())
        return
    if not policy_id:
        return
    try:
        store.progress.disable(policy_id, now=now())
    except Exception:  # best-effort: 策略禁用是已结算业务的投影清理，不改变原业务结果。
        pass


# 被抑制后应"退休"(disable)而非"续命"的原因:被观察任务已终态,或策略早已 stale(错过整个
# 追赶窗口=任务多半已死/无可挽回)。这两类若继续 mark_progress_reported 续命,会被无限复活、
# 每个间隔唤醒后台主代理发一次 LLM 进度汇报,占满 gateway worker(churn 根因)。
# duplicate_policy 不退休(只是本轮去重,真身仍活),继续续命留作后备。
_LEGACY_AUDIT_POLICY_REASONS = frozenset({
    "child_watch_backstop_policy",
    "audit_root_poll_policy",
    "legacy_audit_task_policy",
})
_RETIRE_SUPPRESSION_REASONS = frozenset(
    {
        "terminal_task_link",
        "stale_missed_interval",
        *_LEGACY_AUDIT_POLICY_REASONS,
        "removed_dispatch_supervision_policy",
        "removed_ordinary_task_resume_policy",
        "subagent_runner_owned_policy",
    }
)


def _suppressed_policy_action(agent: object | None, policy: ProgressPolicy, reason: str) -> str:
    """被抑制 policy 的处置裁决(纯结构信号):retire=退休 / renew=续命推进排期。
    g8 问题B·stale 不杀活任务:错过追赶窗常见于唤醒轮长期领不到 claim/网关中断,任务本身
    可能还活着——清单还有未闭环项时不 disable,只把排期推到 now+interval 继续追(账没对完
    唤醒链不许死,与收口退休守卫同一原则)。churn 有界:每 interval 至多一轮 + 无进展退避
    8× 封顶;任务终态走 terminal_task_link 照常退休,清单全闭后收口自动退休——终点都在。
    无清单/读账失败按 0,行为与旧版完全一致。"""
    if reason not in _RETIRE_SUPPRESSION_REASONS:
        return "renew"
    if (
        reason == "stale_missed_interval"
        and ledger_open_progress_item_count(agent, policy.task_id) > 0
    ):
        return "renew"
    return "retire"


def _apply_suppressed_policy(store, policy: ProgressPolicy, action: str, *, now: float) -> None:
    try:
        if action == "retire":
            store.progress.disable(policy.policy_id, now=now)
        else:
            store.progress.mark_reported(policy.policy_id, now=now)
    except Exception:  # best-effort: 抑制后的策略更新允许下一轮重试，不授予新的业务执行权。
        pass


def _snooze_suppressed_policies(
    store,
    suppressed: list[tuple[ProgressPolicy, str]],
    *,
    now: float,
    agent: object | None = None,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for policy, reason in suppressed:
        rows.append(
            {
                "policy_id": policy.policy_id,
                "thread_id": policy.thread_id,
                "task_id": policy.task_id,
                "reason": reason,
            }
        )
        _apply_suppressed_policy(
            store, policy, _suppressed_policy_action(agent, policy, reason), now=now
        )
    return rows


def _progress_policy_is_stale(policy: ProgressPolicy, *, now: float) -> bool:
    if policy.next_due_at <= 0:
        return False
    interval = max(1, int(policy.interval_seconds or 1))
    catchup_window = max(
        _MIN_PROGRESS_POLICY_CATCHUP_SECONDS, interval * _MAX_PROGRESS_POLICY_CATCHUP_INTERVALS_COUNT
    )
    return now - policy.next_due_at > catchup_window


def _agent_config_int(config: object | None, key: str) -> int:
    if config is None:
        return default_config_int(key, minimum=0)
    try:
        return max(0, int(getattr(config, key)))
    except (TypeError, ValueError):
        return default_config_int(key, minimum=0)


# ---------------------------------------------------------------------------
# Goal/手动续跑共享 gate：只判断一轮的结构化收口原因是否允许继续，
# 不授予普通任务自动调度权；是否真正续跑仍由显式 Goal 或用户命令决定。


# 可继续收口 reason 白名单。普通模式只据此给出诚实阶段状态；显式 Goal
# 可以据此排下一轮，用户显式 resume 也可沿同一任务继续。


def resume_prompt_for(*, continuation_reason: str, continuation_seq: int, user_task: str) -> str:
    """续跑提示：只引用结构化 continuation_reason + 原任务，不含验收语义。

    2026-08-14 设计 v2(审查意见4)：提示词不得出现「代码规模/测试达标」
    等专项验收词——完成判断只由结构化收口信号 + 预算决定。唯一权威在
    conversation 层(gate 层): CLI resume_loop 与 gateway handoff 接管
    用同一构造(cli.resume_contract 反向 import, 避免 RUNTIME_IMPORTS_CLI)。
    """
    return (
        f"【系统续跑 #{continuation_seq}】上一轮因 {continuation_reason} 收口，"
        f"任务尚未完成。请基于已有进度继续推进原任务：{user_task}"
    )


# LLM: 只取本回合原交付项（_delivery_artifact_from_registry_ref 已核 ready 与根目录）里自带的登记 ID；
#   没有登记 ID 的交付项不补造，由公开投影计为未解析。不查最新版本、不扫描文件系统。
# 函数用途: 从执行结果的交付项提取随任务终态冻结的产物身份。
def delivery_result_artifacts(execution: object) -> tuple[dict, ...]:
    return tuple({"path": str(item["path"]), "artifact_id": str(item.get("artifact_id") or ""),
                  "sha256": str(item.get("sha256") or ""), "size_bytes": item.get("size_bytes"),
                  **{key: item[key] for key in ('task_id', 'run_id')
                     if isinstance(item.get(key), str) and item[key].strip()}}
                 for item in getattr(execution, "delivery_artifacts", ()) or ()
                 if isinstance(item, dict) and isinstance(item.get("path"), str) and item.get("artifact_id"))
