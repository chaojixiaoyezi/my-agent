# LLM: 控制状态沿 owner/thread 和持久回执处理；首次 Goal 目录共用请求校验，不改变已有执行目录。
# Goal 状态页只读共享 goal_clock，不持有独立计时或用量状态。
# 整任务停止在任务锁内关闭主执行权和冻结资源；实际回收在锁外，不追随恢复轮。
# 插话的宿主owner在原控制解析点冻结进guidance，恢复不依据新绑定或sender重新选择归属。
# 模块用途: 按认证身份分派会话、目录、分叉、用户管理及资产投递控制，保持任务、历史、权限和中断边界。
from __future__ import annotations

from ..conversation.verbose import effective_verbose_level, initial_verbose_settings

"""Conversation task controls backed by request and durable task ledgers.

给人看的解释：
飞书或终端发来的控制命令在这里查找“这个用户、这个会话”正在运行的任务。
短请求结束后仍沿着持久任务链接工作，只允许纠偏和停止自己的当前任务。
"""

import json
import math
import os
import sqlite3
import stat
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from contextvars import Context, ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

from ..common import hot_json
from ..common.fast_dataclass import fast_replace
from ..common.opaque_id import is_opaque_id
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..concurrency.interrupt import (
    interrupt_by_name,
    is_interrupted,
    register_interruptible,
)
from ..contracts.protocol_status import SUBAGENT_ENDED_STATUSES
from ..conversation.channels import redact_host_absolute_paths
from ..conversation.compact import (
    ConversationCompactOptions,
    inspect_conversation_context,
    prepare_conversation_context,
    render_conversation_context_usage,
)
from ..conversation.compact_guard import ConversationCompactError
from ..conversation.compact_provider_surface import ConversationCompactModelSurface
from ..conversation.control_commands import (
    ConversationControlCommand,
    ConversationControlResult,
    ConversationTaskStatus,
    NamedConversationWorkStatus,
    conversation_compact_interrupt_name,
    conversation_request_interrupt_name,
    render_conversation_task_status,
    render_verbose_control,
    session_task_interrupt_name,
)
from ..conversation.models import (
    THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES,
    GuidanceEntry,
    new_id,
    thread_task_run_started_at,
)
from ..conversation.run_claim import (
    ConversationRunLaneRequest,
    claim_heartbeat_interval_seconds,
    conversation_claim_interrupt_name,
    conversation_run_lane,
)
from ..io.bounded_directory import directory_generation
from ..memory_store.lifecycle import (
    MemoryCuratorLifecycleRequest,
    request_memory_curator_for_session,
)
from ..owner_scoped_pool import PoolCapacityExceededError
from ..runtime_errors import DataCorruptionError
from ..user_space.approval_mode import read_permission_state
from ..user_space.home_layout import home_paths
from ..user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    owner_identity_from_config,
    resolve_owner_home,
)
from ..user_space.runtime_paths import runtime_paths_for_agent
from . import io as gateway_io
from . import request_active_index as active_index
from .end_task_control import execute_end_task_control
from .execution_control import (
    background_stop_guard,
    bind_execution_scope,
    execute_running_stop,
    execution_scope_guard,
    read_control_execution_target,
    resolve_execution_control,
)
from .execution_target import (
    GatewayExecutionTarget,
    _background_target,
    _claim_is_current,
)
from .goal_control_service import GoalControlRequest, execute_goal_control_operation
from .io import (
    gateway_turn_transition,
    read_json_file_report,
    read_json_snapshot,
    update_json_file_atomic,
)
from .managed_owner_runtime import managed_local_user_id
from .owner_conversation_store import owner_conversation_store_from_config
from .owner_retention import gateway_terminal_exists
from .paths import GatewayPaths, gateway_chunk_path, gateway_paths_from_root
from .recovery_pending_index import projection_file_stamp, projection_key
from .request_owner_binding import MANAGED_BUSINESS_INGRESS_KEY, frozen_request_owner
from .restart_control import execute_restart_control
from .session_status_roots import collect_status_roots, status_lineage
from .status_projection import (
    background_started_at,
    context_usage_from_thread,
    public_model_metrics,
    public_model_timing,
)
from .status_rendering import snapshot_status_model_name
from .stop_convergence import (
    STOP_CHILD_REDO_WINDOW_SECONDS,
    STOP_REDO_PENDING_DETAIL,
    StopRequestLockBusy,
    active_stop_operation_id,
    allowed_stop_process_ids,
    allowed_stop_request_ids,
    defer_stop_authority_close,
    defer_stop_authority_close_inputs,
    defer_stop_empty_task_input_cleanup,
    first_claim_stop_process_ids,
    frozen_stop_request_delivery,
    note_cleanup_abandoned,
    note_cleanup_started,
    note_stop_acted_partial,
    note_stop_target,
    report_cleanup_escape,
    run_tracked_cleanup,
    stop_authority_close_key,
    stop_claim_allowed,
    stop_request_generation_allowed,
    stop_root_allowed,
    stop_root_generation_allowed,
    stop_target_allowed,
    stop_turn_has_frozen_claim,
    try_frozen_stop_request,
)
from .turn_recovery_control import execute_turn_recovery_control
from .wake_ops_control import execute_wake_ops_control
from .workspace_scope import GatewayWorkspaceScopeError, gateway_request_workspace_scope

_ACTIVE_SUBAGENT_STATUSES = frozenset({
    "PLANNING",
    "PENDING",
    "RUNNING",
    "BLOCKED",
    "PAUSED",
})
_DONE_SUBAGENT_STATUSES = frozenset({"DONE", "CANCELLED"})


# LLM: 前四项保持原四元组的位置与含义（_control_record_is_executing 等按下标读）；other_labels 是“异常”那一类按
#   runner_display_projection 唯一标签分的计数（宿主停机中断、额度不足、失败等），/status 文字与 TUI 共用。
# 类用途: 当前请求派生子代理的运行、完成、异常计数，以及异常按界面标签的细分。
class _SubagentStatusCounts(NamedTuple):
    total: int
    running: int
    done: int
    other: int
    other_labels: tuple[tuple[str, int], ...] = ()


# LLM: 认证发起人和一次解析的owner分别保存；持久回执不能从正文或后续配置恢复AGENTS活请求授权。
# persist both; callers must never derive owner authority from command text or a later config read.
# workspace 是未校验的客户端 JSON，必须经过共享目录校验才可写入线程，不能据此取得权限。
# event_hub 是 B6 观察计数用的只读事件中心句柄，全进程只有 Gateway server 一个来源；
#   它是纯展示依赖，不参与身份、权限或 owner 判定，缺省 None 时展示“暂无记录”。
#   因此从相等、哈希和 repr 里排除：两个只差 hub 的 scope 必须相等、哈希相同，打印 scope 也不该带出对象地址。
# 类用途: 保存控制的可信来源及短期人工封印；封印不序列化，恢复回执不能重建当前批准。
# LLM: input_media 只承接 HTTP 顶层原输入，不从 metadata 猜图；落 guidance 前必须通过当前 owner 的媒体校验。
@dataclass(frozen=True)
class GatewayControlScope:
    user_id: str
    channel: str
    conversation_id: str
    metadata: dict[str, object] = field(default_factory=dict)
    all_user_access: bool = False
    resolved_owner: OwnerIdentity | None = None
    workspace: object = None
    event_hub: object | None = field(default=None, compare=False, hash=False, repr=False)
    agents_ingress: object | None = field(default=None, compare=False, hash=False, repr=False)
    memory_ingress: object | None = field(default=None, compare=False, hash=False, repr=False)
    input_media: tuple[dict, ...] = ()
    active_model_name: Callable[[OwnerIdentity, str], str] | None = field(
        default=None, compare=False, hash=False, repr=False,
    )


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 类用途: 保存Gateway活动请求及原始运行事实，供精确控制定位。
@dataclass(frozen=True)
class _GatewayRequestRecord:
    path: Path | None
    payload: dict[str, object]
    target_kind: str = "request"
    linked_request: _GatewayRequestRecord | None = None


class _PreparedNewSession(NamedTuple):
    owner_agent: object
    busy: bool
    expected_thread_id: str = ""
    before_switch: Callable[[str], None] | None = None


# LLM: 承接本次控制锁内的整树停止准备；错误保留固定清单，接纳不等于资源已退出。
# 类用途: 让控制应答与后台清理共享同一份准备结果，包括部分失败。
@dataclass(frozen=True)
class _MainTaskStop:
    task_link: object | None = None
    resources: object | None = None
    preparation_errors: tuple[str, ...] = ()
    authority_deferred: bool = False


# LLM: 回执状态只来自所有者隔离的 ConversationStore；控制路由先据此区分终态重放与写入中操作，再检查活动请求。
# 类用途: 保存一条活动回合补充消息的持久回执及其权威存储位置。
@dataclass(frozen=True)
class _SteerReceiptState:
    store: object
    dedupe_key: str
    status: str
    entry: GuidanceEntry
    input_matches: bool = True


@dataclass(frozen=True)
class _PreparedControlActivity:
    scope: GatewayControlScope
    active: _GatewayRequestRecord | None = None
    steer_receipt: _SteerReceiptState | None = None
    result: ConversationControlResult | None = None


# LLM: 通道消息在同一所有者及线程内唯一；回执保存经验证的准确回合身份，即使回合消失，仍可沿这个查找身份找到回执。
# 函数用途: 生成跨重试可查询的活动回合补充消息幂等键。
# LLM: 新的跨进程入口键使用任何活动回合副作用发生前就已确定的认证通道作用域，所有者存储仍是外层隔离边界。
# 函数用途: 为普通消息预先生成可持久化的 guidance 幂等键，Gateway 崩溃后无需猜 thread。
def active_turn_guidance_dedupe_key(scope: GatewayControlScope) -> str:
    return json.dumps(
        {
            "schema_version": "active_turn_guidance_key.v2",
            "kind": "active_turn_user_input",
            "user_id": str(scope.user_id or "").strip(),
            "channel": str(scope.channel or "").strip(),
            "conversation_id": str(scope.conversation_id or "").strip(),
            "channel_message_id": _steer_channel_message_id(scope),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


# LLM: v1 查找仅供显式读取磁盘旧记录进行迁移，新写入绝不使用它。
# 函数用途: 生成旧版 thread 作用域幂等键，以便升级后仍能查询已有回执。
def _legacy_active_turn_guidance_dedupe_key(thread_id: str, channel_message_id: str) -> str:
    return json.dumps(
        {
            "kind": "active_turn_user_input",
            "thread_id": str(thread_id or "").strip(),
            "channel_message_id": str(channel_message_id or "").strip(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


# LLM: 预期回合权威是类型化入口事实，消息正文和当前任务标签绝不能替代这个准确身份。
# 函数用途: 读取客户端提交时看到的活动回合 ID。
def _steer_expected_turn_id(scope: GatewayControlScope) -> str:
    return str(scope.metadata.get("expected_turn_id") or "").strip()


# LLM: 客户端关联只接受适配器显式携带的通道消息身份。
# 函数用途: 读取补充消息在客户端侧生成的稳定 ID。
def _steer_channel_message_id(scope: GatewayControlScope) -> str:
    return str(scope.metadata.get("message_id") or "").strip()


# LLM: 持久任务可拥有引导队列，而其关联的处理中请求仍是客户端观察到的活动回合；准确回合比较因此必须使用该关联请求。
# 函数用途: 返回当前控制目标对应的真实前台回合 ID。
def _active_turn_request_id(active: _GatewayRequestRecord | None) -> str:
    if active is None:
        return ""
    if active.payload.get("execution_turn_id"):
        return str(active.payload["execution_turn_id"])
    linked = active.linked_request
    if linked is not None and linked.path is not None and linked.path.exists():
        return _record_id(linked)
    return _record_id(active)


# LLM: 未提交控制只预留版本；Stop仅供同T内取消JSON成功后的原写者发布；sequencer只try-lock，不持T等待Actor worker。
# 函数用途: 分开可被拒绝的停止意图与已持久化的停止事实。
def _control_command_decision(paths, scope, kind, turn_id, *, agent=None):
    """预留版本不停止请求；已提交的取消只做非阻塞内存通知。"""
    from ..conversation.conversation_actor import Steer, Stop
    from .request_worker import gateway_conversation_scheduler

    if kind == "stop_committed":
        from .conversation_status_view import note_conversation_status_write

        note_conversation_status_write(paths, scope)
    scheduler = gateway_conversation_scheduler(paths, agent)
    if scheduler is None:
        return None
    key = "\x1f".join((scope.user_id, scope.channel, scope.conversation_id))
    command = (Stop if kind == "stop_committed" else Steer)(scope.user_id, key, turn_id)
    return scheduler.sequencer, key, scheduler.sequencer.decide(command)


def _control_decision_current(token):
    return token is None or token[0].check_still_current(token[1], token[2].expected_seq)


# LLM: 插话持久操作经 guidance 领域组件； Receipt lookup resolves the same owner/thread store as control routing and validates all
# available ingress facts. It never scans another owner's files or infers identity from content.
# 函数用途: 查询一条补充消息是否已经有持久化投递结果。
def _active_turn_steer_receipt(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> _SteerReceiptState | None:
    message_id = _steer_channel_message_id(scope)
    if not message_id:
        return None
    owner_agent = _request_agent_for_scope(base_agent, scope)
    store = owner_agent.conversation_store
    thread = store.threads.resolve(**_control_scope_binding_fields(scope))
    if thread is None:
        return None
    key = active_turn_guidance_dedupe_key(scope)
    receipt = store.guidance.receipt(key)
    if receipt is None:
        legacy_key = _legacy_active_turn_guidance_dedupe_key(thread.thread_id, message_id)
        receipt = store.guidance.receipt(legacy_key)
        if receipt is not None:
            key = legacy_key
    if receipt is None:
        return None
    metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
    expected_turn_id = _steer_expected_turn_id(scope)
    input_matches = all(
        (
            receipt.entry.message == str(command.value or "").strip(),
            str(metadata.get("thread_id") or "").strip() == thread.thread_id,
            str(metadata.get("channel_message_id") or "").strip() == message_id,
            not expected_turn_id
            or str(metadata.get("expected_turn_id") or "").strip() == expected_turn_id,
        )
    )
    return _SteerReceiptState(
        store=store,
        dedupe_key=key,
        status=receipt.status,
        entry=receipt.entry,
        input_matches=input_matches,
    )


# LLM: 终态回执投影把投递三态与命令正文分开保留，被拒回执绝不能变成队列接收成功的确认。
# 函数用途: 把持久回执转换成 Gateway 控制响应。
def _control_result_from_steer_receipt(
    receipt: _SteerReceiptState,
) -> ConversationControlResult:
    if not receipt.input_matches:
        return ConversationControlResult(
            "steer",
            False,
            "同一消息 ID 已用于另一条内容或另一回合，本次补充被拒绝。",
            request_id=str(receipt.entry.metadata.get("expected_turn_id") or ""),
            delivery_status="rejected",
            guidance_dedupe_key=receipt.dedupe_key,
        )
    if receipt.status == "consumed":
        return ConversationControlResult(
            "steer",
            True,
            "该补充消息已由当前回合接收。",
            request_id=str(receipt.entry.metadata.get("expected_turn_id") or "")
            or receipt.entry.target_id,
            delivery_status="accepted",
            guidance_dedupe_key=receipt.dedupe_key,
        )
    if receipt.status == "rejected":
        return ConversationControlResult(
            "steer",
            False,
            "目标回合已结束或切换，补充消息未进入其他任务。",
            request_id=str(receipt.entry.metadata.get("expected_turn_id") or ""),
            delivery_status="rejected",
            guidance_dedupe_key=receipt.dedupe_key,
        )
    return ConversationControlResult(
        "steer",
        True,
        "补充消息仍在确认；请使用同一消息 ID 继续对账。",
        request_id=str(receipt.entry.metadata.get("expected_turn_id") or ""),
        delivery_status="unknown",
        guidance_dedupe_key=receipt.dedupe_key,
    )


# LLM: 持久控制操作对账只检查已有引导回执；POST 结果不明后的 GET 或状态重试绝不能再次追加引导。
# 函数用途: 只读查询同一条 `/btw` 是否已有权威投递回执，不存在时返回 None。
def reconcile_gateway_steer_delivery(
    agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult | None:
    if command.kind != "steer" or not command.valid:
        return None
    try:
        receipt = _active_turn_steer_receipt(agent, command, scope)
    except Exception:
        return None
    if receipt is not None:
        if not receipt.input_matches or receipt.status in {"consumed", "rejected"}:
            return _control_result_from_steer_receipt(receipt)
        turn_id = str(
            receipt.entry.metadata.get("expected_turn_id")
            if isinstance(receipt.entry.metadata, dict)
            else ""
        ).strip() or _steer_expected_turn_id(scope)
        return _reconcile_existing_steer_receipt(paths, scope, receipt, turn_id)
    turn_id = _steer_expected_turn_id(scope)
    if not turn_id:
        return None
    # A crash may leave the wrapper operation after executing but before append_guidance_once.
    # Re-read the exact receipt while holding T so a concurrent append/terminal cannot be missed.
    decision = _control_command_decision(paths, scope, "steer", turn_id, agent=agent)
    with gateway_turn_transition(paths, turn_id):
        if not _control_decision_current(decision):
            return None
        try:
            receipt = _active_turn_steer_receipt(agent, command, scope)
        except Exception:
            return None
        lifecycle = _exact_gateway_turn_lifecycle_locked(paths, scope, turn_id)
        if receipt is None and lifecycle == "terminal":
            return ConversationControlResult(
                "steer",
                False,
                "目标回合已结束，且未发现该补充消息的投递记录。",
                request_id=turn_id,
                delivery_status="rejected",
                guidance_dedupe_key=active_turn_guidance_dedupe_key(scope),
            )
    if receipt is None:
        return None
    if not receipt.input_matches or receipt.status in {"consumed", "rejected"}:
        return _control_result_from_steer_receipt(receipt)
    return _reconcile_existing_steer_receipt(paths, scope, receipt, turn_id)


# LLM: 三类控制分别调度 Goal、中断回合或停止任务资源；只有明确 stop 才组合，未知控制不能回退到停止。
# /recover 只交给 turn_recovery_control 按当前会话的工作任务处理，不经过 live request 或停止分支；
# /model 文字形式交给 model_profile_service，与 TUI 菜单共用 owner/线程解析和写入口；
# /restart 只交给 restart_control 校验管理员后写安全重启请求；
# /admin、/approve、/deny 交给 admin_control_service：只读 base agent 的 home/config 与 Gateway 队列，不构造 scoped Agent。
# /skills 交给 skill_control_service：只读写当前范围 owner 的技能提案与自动 Skill，必须在 steer/stop 默认路径之前分派。
# /plugins 交给 plugin_command_service：与 TUI 同一管理服务，IM 权限取已解析 owner，不能落入 steer/stop 默认路径。
#   事件中心（B6 观察计数）只有一个来源，就挂在 Gateway server 上：调用方（http_handlers 拿到 server）把它放进
#   scope.event_hub 带下来，本函数只转发、不自己去找；为空（如无 handler 的调用）就按“暂无记录”展示。
#   用 scope 承载而不新增形参：本函数已有四个位置参数，再加会触发尺寸守卫的参数告警。
# 原管理员绑定/审批服务自己裁决私聊、密码和角色；不能被目录的通用拒绝替换成不可行动的提示。
# 函数用途: 从已认证 owner 投影命令权限/帮助后分派原控制，保留原管理员批准的精确安全门和恢复提示。
# LLM: 各控制共用目录鉴权；delivery在活动任务路径前只交可信root/owner，不构造Agent；Memory人工确认仍须原活封印。
#   S12 只按看这条回复的人判定一次（_control_reply_keeps_host_paths）；审批类回执（admin/approve/deny）沿目标请求
#   冻结的展示值，这里不升级。
# 函数用途: 按准确身份分派即时命令和资产投递，不把控制输入交给普通任务。
def execute_gateway_conversation_control(
    agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *,
    new_session_owner: _PreparedNewSession | None = None,
    control_activity: _PreparedControlActivity | None = None,
) -> ConversationControlResult:
    try:
        keep = _control_reply_keeps_host_paths(agent, scope)
    except (BlockingIOError, PoolCapacityExceededError) as exc:
        if command.kind == "stop":
            raise
        return control_resource_refusal(command.kind, exc)
    result = _dispatch_gateway_conversation_control(
        agent, paths, command, scope, preserve_host_paths=keep, new_session_owner=new_session_owner,
        control_activity=control_activity,
    )
    note_control_status_change(paths, scope, command, result)
    if keep and result.kind not in {"admin", "approve", "deny"}:
        return fast_replace(result, host_path_display="full")
    return result


def note_control_status_change(paths, scope, command, result):
    """现场执行和读回确认使用同一状态刷新条件。"""
    stopped = command.kind == "stop" and command.operation != "interrupt"
    switched = command.kind == "new" and (result.details or {}).get("binding_confirmed") is True
    verbose_changed = command.kind == "verbose" and bool(command.value)
    if result.ok and (stopped or switched or verbose_changed):
        from .conversation_status_view import note_conversation_status_write

        note_conversation_status_write(paths, scope)


# LLM: 与普通 /ask 受理同一判据（admin_private_host_paths：已核实的管理员私聊绑定 + 本机主 owner 的有效
#   full-access），群聊、非管理员、非 full-access、本机通道和读不出的绑定都按 basename；不读正文、不建目录。
# 函数用途: 判断这条控制回复的查看者能否按 S12 看到完整宿主路径。
def _control_reply_keeps_host_paths(agent: object, scope: GatewayControlScope) -> bool:
    from .request_worker import admin_private_host_paths

    payload = _scope_request_payload(scope)
    payload["metadata"]["host_path_display"] = "basename"
    return admin_private_host_paths(getattr(agent, "config", None),
                                    getattr(getattr(agent, "home_paths", None), "root", None), payload)


# LLM: preserve_host_paths 只由上面的入口或 /sessions control 按本次查看者传入，只影响状态正文里的宿主路径展示。
# 函数用途: 分派一条已鉴权的会话控制命令，返回未带 S12 展示标记的原结果。
def _dispatch_gateway_conversation_control(
    agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *,
    preserve_host_paths: bool = False,
    new_session_owner: _PreparedNewSession | None = None,
    control_activity: _PreparedControlActivity | None = None,
) -> ConversationControlResult:
    if not command.valid:
        return ConversationControlResult(command.kind, False, command.usage)
    if command.kind in {"admin", "approve", "deny"}:
        from .admin_control_service import execute_admin_channel_control
        return execute_admin_channel_control(agent, paths, command, scope)
    from ..command_catalog import (
        COMMAND_INDEX,
        CommandAccessContext,
        command_access_error,
        render_command_help,
    )
    from ..conversation.channels import supports_transcript_delivery
    from ..user_space.owner_resolver import OwnerIdentity
    from .request_worker import private_channel_identity

    access = CommandAccessContext(
        surface="local" if supports_transcript_delivery(scope.channel) else "im",
        is_admin=resolve_gateway_scope_owner(agent, scope) == OwnerIdentity.local_main(),
        private_chat=private_channel_identity(_scope_request_payload(scope)) is not None,
    )
    spec = COMMAND_INDEX.get(command.kind)
    error = command_access_error(spec, access, command.operation) if spec is not None else ""
    if error:
        return ConversationControlResult(command.kind, False, "当前身份或入口不能使用此命令。输入 /help 查看可用命令。", error_code=error)
    if command.kind == "help":
        return ConversationControlResult("help", True, render_command_help(access, command.value))
    # 领域处理器通过本模块解析 owner，在鉴权后按命令导入以避免循环引用。
    if command.kind == "users":
        from .users_control_service import execute_users_control

        return execute_users_control(agent, paths, command, scope)
    if command.kind == "sessions":
        from .session_control import execute_session_control

        return execute_session_control(agent, paths, command, scope)
    if command.kind == "memory":
        from .memory_candidate_control import execute_memory_candidate_control

        return execute_memory_candidate_control(agent, paths, command, scope)
    if command.kind == "schedule":
        from .schedule_control import execute_schedule_control

        return execute_schedule_control(agent, command, scope)
    if command.kind in {"script", "skill"}:
        from .asset_view_control import asset_view_usage, execute_asset_view_control

        return execute_asset_view_control(agent, command, scope, usage_provider=asset_view_usage)
    if command.kind == "delegate":
        return ConversationControlResult("delegate", False,
            "/delegate 已退役；请用 /route true、/route false 或 /route status。旧的当天 enable 不会自动开启永久模式；已接任务继续。")
    if command.kind == "model":
        from .model_profile_service import execute_model_text_control

        return execute_model_text_control(agent, command, scope)
    if command.kind == "skills":
        from .skill_control_service import execute_skill_control

        return execute_skill_control(agent, command, scope)
    if command.kind == "agents":
        from .agents_control_service import execute_agents_control

        return execute_agents_control(agent, command, scope)
    if command.kind == "settings":
        from .settings_control_service import execute_settings_control

        return execute_settings_control(agent, command, scope)
    if command.kind == "delivery":
        return _execute_gateway_delivery_control(agent, command, scope)
    if command.kind == "group":
        if resolve_gateway_scope_owner(agent, scope).owner_kind != 'group':
            return ConversationControlResult('group', False, '请在群里单独 @ 助手后使用 /group。', error_code='GROUP_AUTHORIZATION_INVALID')
        from .group_authorization_control import execute_group_authorization_control
        return execute_group_authorization_control(agent, command, scope)
    if command.kind == "route":
        from ..conversation.route_mode import execute_route_control

        owner_agent = _request_agent_for_scope(agent, scope)
        thread = _settings_thread(owner_agent, scope) if scope.conversation_id else None
        return execute_route_control(owner_agent, command, thread, actor_id=scope.user_id, channel=scope.channel)
    if command.kind == "goal":
        return _execute_goal_control(agent, command, scope)
    if command.kind == "verbose":
        return _execute_verbose_control(agent, command, scope)
    if command.kind == "context":
        return _execute_context_control(agent, command, scope)
    if command.kind == "compact":
        return _execute_compact_control(agent, paths, command, scope, control_activity=control_activity)
    if command.kind == "effort":
        return _execute_effort_control(agent, command, scope)
    if command.kind == "recover":
        return _execute_recover_control(agent, command, scope)
    if command.kind == "restart":
        return _execute_restart_control(agent, paths, command, scope)
    if command.kind == "endtask":
        return _execute_end_task_control(agent, command, scope)
    if command.kind == "wakes":
        return _execute_wake_ops_control(agent, command, scope)
    if command.kind == "plugins":
        from .plugin_command_service import execute_plugin_control

        return execute_plugin_control(agent, command, scope, event_hub=scope.event_hub)
    if command.kind == "new":
        if new_session_owner is not None:
            return _execute_gateway_new_session(new_session_owner, command, scope)
        with ExitStack() as leases:
            prepared, failure = prepare_gateway_new_session(agent, paths, scope, leases)
            if failure is not None:
                return failure
            return _execute_gateway_new_session(prepared, command, scope)
    if command.kind in {"dir", "fork"}:
        return _execute_gateway_workspace_control(agent, command, scope, is_admin=access.is_admin)
    if command.kind in {"space", "team"}:
        import shlex as _shlex
        import uuid as _uuid

        from ..conversation.business_access import BusinessError
        from ..conversation.host_actor import HostChannelActor
        from ..plugin_host.errors import HostAPIError
        from .business_api import (
            _local_business_services,
            bind_business_context,
            business_command_request,
            dispatch_business_action,
            resolve_business_action_spec,
        )
        from .business_api_v13_session_space import session_space_operation

        def _dispatch_business_control() -> ConversationControlResult:
            usage_hint = spec.usage if spec is not None else f"/{command.kind}"
            try:
                owner_agent = _request_agent_for_scope(agent, scope)
            except Exception as exc:  # noqa: BLE001 - owner resolution failure must not fall through to /stop.
                return ConversationControlResult(
                    command.kind,
                    False,
                    f"当前宿主尚未就绪，无法执行 {usage_hint}（{type(exc).__name__}）。请稍后重试。",
                    error_code="HOST_NOT_READY",
                )
            home = getattr(owner_agent, "home_paths", None)
            if home is None or getattr(owner_agent, "config", None) is None:
                return ConversationControlResult(
                    command.kind,
                    False,
                    f"当前宿主尚未初始化业务空间能力，无法执行 {usage_hint}；请改用 `/client/business`。",
                    error_code="HOST_NOT_READY",
                )
            raw_text = str(command.value or "").strip()
            try:
                tokens = _shlex.split(raw_text)
            except ValueError as exc:
                return ConversationControlResult(
                    command.kind,
                    False,
                    f"命令参数格式无效：{exc}。\n用法：{usage_hint}",
                    error_code="INVALID_ARGUMENTS",
                )
            operation = tokens[0].lower() if tokens else "list"
            if operation == "show":
                operation = "get"
            owner_id = home.owner_id
            owner_home = str(home.owner_home_dir)

            def _authorize(action: str, facts: dict) -> bool:
                if resolve_business_action_spec(action).human_authorization_required:
                    return False
                return facts.get("owner_id", owner_id) == owner_id

            def _actor_factory(action: str):
                store = getattr(owner_agent, "conversation_store", None)
                if store is None:
                    raise HostAPIError("HOST_NOT_READY", 503)
                binding = _control_scope_binding_fields(scope)
                source, load_error = store.threads.resolve_report(**binding)
                if load_error:
                    raise HostAPIError("HOST_NOT_READY", 503)
                if source is None:
                    if resolve_business_action_spec(action).metadata["effect"] == "read":
                        raise BusinessError(
                            "ACTOR_REQUIRED",
                            details={
                                "reason": "conversation_thread_not_bound",
                                "side_effect_state": "not_started",
                                "next_action": "当前通道会话尚未绑定对话线程，本次未读取也未创建任何内容；"
                                "请先发送一条消息或在已绑定的 TUI/Web 会话中查看后台团队。",
                            },
                        )
                    source = store.threads.get_or_create(
                        {
                            **binding,
                            "canonical_user_id": scope.user_id,
                            "owner_id": owner_id,
                            "owner_home": owner_home,
                        },
                        metadata_workspace_unbound=(action == "sessions.space.set"),
                    )
                if source.owner_id != owner_id or source.owner_home != owner_home:
                    raise BusinessError("RESOURCE_NOT_FOUND")
                return HostChannelActor(
                    owner_id,
                    source.thread_id,
                    f"control-{_uuid.uuid4().hex}",
                    scope.channel,
                    scope.conversation_id,
                    scope.user_id,
                )

            context = bind_business_context(
                owner_agent,
                authorize=_authorize,
                subject_id=scope.user_id,
                actor_factory=_actor_factory,
            )
            services = _local_business_services(owner_agent)

            if command.kind == "space" and operation in {"use", "clear"}:
                if operation == "use" and len(tokens) != 2:
                    return ConversationControlResult(
                        "space", False, "用法：/space use <空间ID>", error_code="INVALID_ARGUMENTS"
                    )
                if operation == "clear" and len(tokens) != 1:
                    return ConversationControlResult(
                        "space", False, "用法：/space clear（不带参数）", error_code="INVALID_ARGUMENTS"
                    )
                store = getattr(owner_agent, "conversation_store", None)
                if store is None:
                    return ConversationControlResult(
                        "space", False, "当前宿主会话存储尚未就绪，未修改空间选择。", error_code="HOST_NOT_READY"
                    )
                try:
                    context.check("sessions.space.set", {"owner_id": owner_id})
                    if not services.ready("sessions.space.set"):
                        raise HostAPIError("HOST_NOT_READY", 503)
                    binding = {
                        **_control_scope_binding_fields(scope),
                        "canonical_user_id": scope.user_id,
                        "owner_id": owner_id,
                        "owner_home": owner_home,
                    }
                    thread = store.threads.get_or_create(binding, metadata_workspace_unbound=True)
                    current = session_space_operation(
                        home,
                        store.threads,
                        thread,
                        actor_id=scope.user_id,
                        action="sessions.space.get",
                        params={},
                        services=services,
                        context=context,
                    )
                    target_space_id = None if operation == "clear" else tokens[1]
                    updated = session_space_operation(
                        home,
                        store.threads,
                        thread,
                        actor_id=scope.user_id,
                        action="sessions.space.set",
                        params={"space_id": target_space_id},
                        services=services,
                        context=context,
                        expected_revision=current["revision"],
                        idempotency_key=f"control-{_uuid.uuid4().hex}",
                    )
                except (HostAPIError, BusinessError) as exc:
                    err_code = getattr(exc, "code", None) or getattr(exc, "error_code", None) or "BUSINESS_ACTION_FAILED"
                    err_msg = str(getattr(exc, "message", "") or exc or err_code)
                    return ConversationControlResult(
                        "space", False, err_msg, error_code=str(err_code)
                    )
                selected = updated.get("space_id")
                msg = "当前会话空间：默认" if selected is None else f"当前会话空间：{selected}"
                return ConversationControlResult(
                    "space",
                    True,
                    msg,
                    details={"business": {"ok": True, "state": "completed", "data": updated}},
                )

            normalized_text = raw_text
            if tokens and tokens[0].lower() == "show":
                normalized_text = "get" + raw_text[len(tokens[0]):]
            elif command.kind == "space" and operation == "create":
                create_name = " ".join(tokens[1:]).strip()
                if create_name:
                    normalized_text = f"create {_shlex.quote(create_name)}"
            try:
                request = business_command_request(command.kind, normalized_text)
            except HostAPIError as exc:
                if exc.code == "UNSUPPORTED_ACTION":
                    return ConversationControlResult(
                        command.kind,
                        False,
                        f"当前控制入口暂不支持 `/{command.kind} {operation}`。\n用法：{usage_hint}；完整管理操作请使用 `/client/business`。",
                        error_code="UNSUPPORTED_BUSINESS_COMMAND",
                    )
                return ConversationControlResult(
                    command.kind,
                    False,
                    f"命令参数无效。\n用法：{usage_hint}",
                    error_code=exc.code or "INVALID_ARGUMENTS",
                )
            except (ValueError, TypeError) as exc:
                return ConversationControlResult(
                    command.kind,
                    False,
                    f"命令参数解析失败：{exc}。\n用法：{usage_hint}",
                    error_code="INVALID_ARGUMENTS",
                )
            envelope = dispatch_business_action(request, authenticated_context=context, services=services)
            err = envelope.get("error")
            if err is not None or envelope.get("state") == "failed":
                err_obj = err if isinstance(err, dict) else {}
                err_code = str(err_obj.get("code") or "BUSINESS_ACTION_FAILED")
                err_msg = str(err_obj.get("message") or err_code)
                err_details = err_obj.get("details")
                if isinstance(err_details, list):
                    next_action = next(
                        (str(item.get("value") or "") for item in err_details if isinstance(item, dict) and item.get("key") == "next_action"),
                        "",
                    )
                    if next_action and next_action not in err_msg:
                        err_msg = f"{err_msg}（{next_action}）"
                return ConversationControlResult(
                    command.kind,
                    False,
                    err_msg,
                    error_code=err_code,
                    details={"business": envelope},
                )
            data = envelope.get("data") or {}
            action = str(request.get("action") or "")
            if action == "spaces.list":
                items = data.get("items") or []
                if not items:
                    rendered = "当前没有业务空间。"
                else:
                    lines = [f"- {item.get('name', '')} ({item.get('space_id', '')}) [{item.get('state', '')}]" for item in items]
                    rendered = "业务空间列表：\n" + "\n".join(lines)
            elif action == "spaces.get":
                space_obj = data.get("space") or {}
                rendered = f"业务空间：{space_obj.get('name', '')} ({space_obj.get('space_id', '')}) · 状态：{space_obj.get('state', '')}"
            elif action == "spaces.create":
                rendered = f"已创建业务空间：{data.get('name', '')} ({data.get('space_id', '')})"
            elif action == "background_agents.list":
                items = data.get("items") or []
                if not items:
                    rendered = "当前没有后台团队代理。"
                else:
                    lines = [f"- {item.get('name', '')} ({item.get('agent_id', '')}) [{item.get('state', '')}]" for item in items]
                    rendered = "后台团队列表：\n" + "\n".join(lines)
            elif action == "background_agents.get":
                ag = data.get("agent") or {}
                rendered = f"后台代理：{ag.get('name', '')} ({ag.get('agent_id', '')}) · 状态：{ag.get('state', '')}"
            else:
                rendered = hot_json.dumps(data, ensure_ascii=False)
            return ConversationControlResult(
                command.kind,
                True,
                rendered,
                details={"business": envelope},
            )

        return _dispatch_business_control()
    if command.kind == "stop":
        return _execute_stop(agent, paths, scope, command)
    active = None
    if command.kind == "steer":
        if control_activity is None:
            control_activity, refusal = prepare_gateway_control_activity(agent, paths, command, scope)
            if refusal is not None:
                return refusal
        if control_activity.result is not None:
            return control_activity.result
        scope = control_activity.scope
        active = control_activity.active
        steer_receipt = control_activity.steer_receipt
        expected_turn_id = _steer_expected_turn_id(scope)
        receipt_turn_id = (
            str(steer_receipt.entry.metadata.get("expected_turn_id") or "").strip()
            if steer_receipt is not None
            else ""
        )
        required_turn_id = expected_turn_id or receipt_turn_id
        active_turn_id = _active_turn_request_id(active)
        if steer_receipt is not None:
            return _reconcile_existing_steer_receipt(
                paths,
                scope,
                steer_receipt,
                required_turn_id,
            )
        if expected_turn_id and expected_turn_id != active_turn_id:
            return ConversationControlResult(
                "steer",
                False,
                "目标回合已结束或切换，补充消息未进入其他任务。",
                request_id=active_turn_id,
                delivery_status="rejected",
            )
    if command.kind == "status":
        from ..concurrency.lock_order import lockdep_snapshot

        active = _active_control_target(agent, paths, scope)
        with ExitStack() as leases:
            status = _gateway_task_status(agent, paths, scope, active, leases)
        diagnostics = lockdep_snapshot()
        message = render_conversation_task_status(status, preserve_host_paths=preserve_host_paths, local_host=False)
        if diagnostics["violations"] or diagnostics["handler_overruns"]:
            message += f"\n锁顺序违反：{diagnostics['violations']}；邮箱处理超时：{diagnostics['handler_overruns']}。"
        return ConversationControlResult(
            "status",
            True,
            message,
            request_id=_record_id(active),
            status=status,
            details={"lockdep": diagnostics},
        )
    if active is None:
        message = (
            "当前没有运行中的内容，补充要求未保存。"
            if command.kind == "steer"
            else "当前没有运行中的内容，无需停止。"
        )
        return ConversationControlResult(
            command.kind,
            False,
            message,
            delivery_status="rejected" if command.kind == "steer" else "",
        )
    if command.kind == "steer":
        return _steer_active_request(agent, paths, active, command, scope)
    return ConversationControlResult(command.kind, False, "不支持的会话控制命令。", error_code="UNKNOWN_CONVERSATION_CONTROL")


class TurnStopTargetUnavailable(ValueError):
    """停止目标不属于本次认证会话，或原会话绑定不可读。"""


def execute_client_turn_stop(handler_context: object, body: dict) -> ConversationControlResult:
    from .control_operation_service import (
        execute_gateway_control_operation,
        gateway_control_operation_status_payload,
    )
    from .http_handlers import _gateway_control_scope, _http_conversation_id, _request_channel

    handler, server = handler_context
    if not isinstance(body, dict):
        raise ValueError("请求正文必须是 JSON 对象。")
    message_id = body.get("message_id")
    target = body.get("thread_id", "")
    turn = body.get("expected_turn_id", "")
    stop_scope = body.get("scope", "thread")
    execution = body.get("expected_execution")
    if type(message_id) is not str or not message_id.strip():
        from .control_operation_service import GatewayControlOperationIdentityRequired

        raise GatewayControlOperationIdentityRequired("message_id 必须是非空字符串。")
    if type(stop_scope) is not str or stop_scope not in {"thread", "session"}:
        raise ValueError("scope 必须是 thread 或 session。")
    if type(target) is not str or type(turn) is not str or (target.strip() and stop_scope == "session"):
        raise ValueError("thread_id 与 expected_turn_id 必须是字符串，且 thread_id 仅用于 thread 范围。")
    if execution is not None:
        expected = GatewayExecutionTarget.from_dict(execution)
        if expected is None or (turn.strip() and turn.strip() != expected.turn_id):
            raise ValueError("expected_execution 必须是与 expected_turn_id 一致的执行快照。")
    # thread_id 在本路由仅表示停止目标，不能被旧通用正文适配器当作会话编号。
    normalized = {
        "command": "/stop", "conversation_id": _http_conversation_id({key: value for key, value in body.items()
                                                                       if key not in {"thread_id", "metadata"}}),
        "metadata": {"message_id": message_id.strip(), "stop_scope": stop_scope,
                     "target_thread_id": target.strip(), "expected_turn_id": turn.strip(),
                     **({"expected_execution": execution} if execution is not None else {})},
    }
    user_id, channel = _request_channel(handler)
    scope = _gateway_control_scope(handler, normalized, user_id=user_id, channel=channel, turn_stop=True)
    receipt = execute_gateway_control_operation(
        server.agent, server.paths, ConversationControlCommand("stop"), scope, command_text="/stop",
    )
    payload = gateway_control_operation_status_payload(receipt)
    return ConversationControlResult(
        "stop", payload["ok"], payload["message"], request_id=payload.get("request_id", ""),
        delivery_status=payload.get("delivery_status", ""), operation_id=receipt.operation_id,
        control_state=receipt.state, error_code=payload.get("error_code", ""),
        details={"stop_scope": receipt.stop_scope, "target_thread_ids": list(receipt.target_thread_ids),
                 "queued_cancelled": 0, "active_stopped": 0, "roots_stopped": 0, "processes_stopped": 0,
                 "pending_identity_checks": 0, "partial": receipt.state != "completed",
                 **(payload.get("details") or {})},
        host_path_display=payload.get("host_path_display", ""),
    )


# LLM: 前任记录干净缺失（读无错误且记录为 None，如 threads.delete/归档后）是已核验链的边界，不是损坏：返回逐环核过的
#   线程并带 lineage_complete=False 供状态诊断；读错误、成环、跨 owner、发表指针不符仍拒绝。
# 函数用途: 返回认证会话逐环核验的线程链及链是否完整。
def _session_stop_threads(store, scope, *, target_thread_id="", expected_owner=None):
    """只沿原线程继任事务确认的通道链回读，拒绝跨 owner 或中断的链。"""
    from ..conversation.store_threads import thread_publication_matches

    current, error = store.threads.resolve_report(**_control_scope_binding_fields(scope))
    if error:
        raise TurnStopTargetUnavailable("会话绑定不可读。")
    if current is None:
        return (), True
    binding = [scope.channel, scope.user_id, scope.conversation_id]
    if target_thread_id and (
        (expected_owner is not None and (current.owner_id, current.owner_home) != expected_owner)
        or _matching_control_thread_binding(current, scope) is None
    ):
        raise TurnStopTargetUnavailable("当前线程的渠道绑定或归属无法确认。")
    lineage = {current.thread_id: current}
    while current.thread_id != target_thread_id and current.metadata.get("predecessor_binding") == binding:
        prior_id = current.metadata.get("predecessor_thread_id")
        if not isinstance(prior_id, str) or prior_id in lineage:
            raise TurnStopTargetUnavailable("会话继任记录存在冲突。")
        if target_thread_id:
            prior, error = store.threads.load_published_predecessor_report(current, binding)
        else:
            prior, error = store.threads.load_report(prior_id)
        if error is None and prior is None:
            return tuple(lineage.values()), False
        if (error or prior is None or (prior.owner_id, prior.owner_home) != (current.owner_id, current.owner_home)
                or not thread_publication_matches(current.thread_id, prior, binding)):
            raise TurnStopTargetUnavailable("会话前任或归属无法确认。")
        lineage[prior.thread_id] = current = prior
    return tuple(lineage.values()), True


def resolve_turn_stop_targets(store, scope: GatewayControlScope, *, expected_owner=None) -> tuple[str, ...]:
    requested = scope.metadata.get("target_thread_id")
    execution = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    if requested or scope.metadata["stop_scope"] == "session":
        threads, _complete = _session_stop_threads(
            store, scope, target_thread_id=requested or "", expected_owner=expected_owner,
        )
    else:
        current = _conversation_thread_for_scope(store, scope)
        threads = (current,) if current is not None else ()
    if requested:
        if requested not in {thread.thread_id for thread in threads}:
            raise TurnStopTargetUnavailable("目标线程不在本次认证会话中。")
        threads = tuple(thread for thread in threads if thread.thread_id == requested)
    if execution is not None and execution.thread_id not in {thread.thread_id for thread in threads}:
        raise TurnStopTargetUnavailable("预期执行不在停止范围内。")
    return tuple(sorted(thread.thread_id for thread in threads))


def _control_stop_thread(store, scope):
    thread_id = scope.metadata.get("selected_stop_thread_id")
    if not thread_id:
        return _conversation_thread_for_scope(store, scope)
    if thread_id not in scope.metadata.get("target_thread_ids", ()):
        return None
    thread = store.threads.load(thread_id)
    if thread is None or _matching_control_thread_binding(thread, scope) is None:
        return None
    return thread


def _stop_request_thread_id(payload):
    conversation = payload.get("conversation")
    claim = payload.get("conversation_claim")
    bound = claim.get("thread_id") if isinstance(claim, dict) else None
    requested = conversation.get("thread_id") if isinstance(conversation, dict) else None
    return str(bound or payload.get("conversation_thread_id") or requested or "")


def _stop_request_owner_matches(payload, scope):
    try:
        owner = frozen_request_owner(payload)
    except DataCorruptionError:
        return False
    return (owner is None or owner == scope.resolved_owner) and _request_matches_scope(payload, scope)


def _settle_stopped_queued_turn(paths, scope, request_id, thread_ids, expected, conversation_store) -> bool:
    from .queue_service import finish_settled_pending_stop_locked
    from .request_worker import gateway_conversation_execution_identity
    from .response_renderer import read_gateway_terminal_envelope_report

    if expected is None or conversation_store is None:
        return False
    report = read_gateway_terminal_envelope_report(
        paths.terminal / f"{request_id}.json", request_id=request_id, include_sealed=True,
    )
    payload = report.payload
    result = payload.get("terminal_response")
    if (report.load_error is not None or not isinstance(result, dict)
            or result.get("cancel_stage") != "queued" or result.get("status") != "cancelled"
            or not _stop_request_owner_matches(payload, scope)
            or _stop_request_thread_id(payload) not in thread_ids
            or gateway_conversation_execution_identity(payload)["execution_attempt_id"] != expected.execution_attempt_id
            or not stop_target_allowed("requests", request_id) or not stop_request_generation_allowed(request_id, payload)):
        return False
    finish_settled_pending_stop_locked(payload, request_id, conversation_store)
    note_stop_target("requests", request_id)
    return True


def _stop_request_transition(paths, request_id):
    if frozen_stop_request_delivery():
        return try_frozen_stop_request(paths, request_id)
    return gateway_turn_transition(paths, request_id)


def _stop_queued_turns(
    paths: GatewayPaths, scope: GatewayControlScope, thread_ids: tuple[str, ...], *, conversation_store=None,
) -> int:
    """在原 T 下重读 inbox 或同一请求的待启动 claim，再提交原取消事实。"""
    if scope.metadata.get("target_control_message_id"):
        return 0

    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    turn_id = _steer_expected_turn_id(scope) or (expected.turn_id if expected else "")
    include_detached = scope.metadata.get("stop_scope") == "session" or bool(scope.metadata.get("target_thread_id"))
    if expected is not None and expected.kind != "request":
        return 0
    pending = ([_GatewayRequestRecord(paths.inbox / f"{turn_id}.json", {"id": turn_id})]
               if turn_id else _matching_requests(paths.inbox, scope))
    cancelled = 0
    for row in pending:
        request_id = _record_id(row)
        if row.path is None or not request_id or row.path.stem != request_id or not stop_target_allowed("requests", request_id):
            continue
        with _stop_request_transition(paths, request_id):
            if gateway_terminal_exists(paths, row.path.name):
                if _settle_stopped_queued_turn(paths, scope, request_id, thread_ids, expected, conversation_store):
                    cancelled += 1
                continue
            path = row.path
            claimed = not path.exists()
            if claimed and scope.metadata.get("pending_stop_exact_requeue"):
                continue
            if claimed:
                path = paths.processing / path.name
            report = read_json_file_report(path, context="gateway.control.pending_stop.read", **(
                {"blocking": False} if frozen_stop_request_delivery() else {}))
            if report.lock_busy and frozen_stop_request_delivery():
                raise StopRequestLockBusy(request_id)
            payload = report.payload
            fresh = _GatewayRequestRecord(path, payload)
            bound_thread = _stop_request_thread_id(payload)
            if (report.load_error or not payload or payload.get("id") != request_id
                    or not _stop_request_owner_matches(payload, scope)
                    or (bound_thread and bound_thread not in thread_ids)
                    or (not bound_thread and not scope.metadata.get("include_unbound_stop_turns"))
                    or payload.get("source") == "plugin"
                    or (not include_detached and _request_is_detached(fresh))
                    or (expected is not None and not isinstance(payload.get("active_turn_recovery"), dict))
                    or (claimed and payload.get("conversation_runtime"))
                    or (not claimed and payload.get("status", "pending") != "pending")):
                continue
            if expected is not None:
                from .request_worker import gateway_conversation_execution_identity

                attempt = gateway_conversation_execution_identity(payload)["execution_attempt_id"]
                if attempt and expected.execution_attempt_id != attempt:
                    continue
            settle_now = not claimed and (payload.get("route") or payload.get("conversation_claim")
                                           or payload.get("lease_epoch"))
            marked, _, _ = _mark_request_stopping_locked(
                fresh, scope, queued_paths=paths if settle_now else None,
                conversation_store=conversation_store,
            )
            if not marked:
                continue
            cancelled += 1
        if expected is not None and expected.claim_id:
            interrupt_by_name(conversation_claim_interrupt_name(expected.claim_id))
        elif claimed:
            interrupt_by_name(conversation_request_interrupt_name(request_id))
    return cancelled


def _execute_stop(agent, paths, scope, command):
    interrupt = command.operation == "interrupt"
    frozen_threads = scope.metadata.get("frozen_stop_thread_ids")
    if interrupt:
        compact_stop = _stop_targeted_manual_compact(scope)
        if compact_stop is not None:
            return compact_stop
        if frozen_threads is None:
            return _execute_current_stop(agent, paths, scope, command)
    new_route = "stop_scope" in scope.metadata
    owner = _request_agent_for_scope(agent, scope)
    store = getattr(owner, "conversation_store", None)
    if store is None and not new_route and frozen_threads is None:
        return _stop_targeted_manual_compact(scope) or _execute_current_stop(agent, paths, scope, command)
    current = _conversation_thread_for_scope(store, scope) if store is not None else None
    current_id = current.thread_id if current is not None else ""
    if new_route:
        thread_ids = tuple(scope.metadata.get("target_thread_ids", ()))
    elif frozen_threads is not None:
        thread_ids = frozen_threads
    else:
        thread_ids = (current_id,) if current_id else ()
    scoped = fast_replace(scope, metadata={**scope.metadata,
        "target_thread_ids": thread_ids,
        "include_unbound_stop_turns": current_id in thread_ids or (not current_id and not thread_ids),
        "unbound_stop_thread_id": current_id,
    })
    frozen_unbound = (new_route or frozen_threads is not None) and bool(current_id) and not thread_ids
    if interrupt:
        if frozen_unbound:
            return ConversationControlResult("stop", False, "首次受理时没有绑定线程。")
        scoped = fast_replace(scoped, metadata={**scoped.metadata,
            "selected_stop_thread_id": thread_ids[0] if thread_ids else "",
        })
        return _execute_current_stop(agent, paths, scoped, command)
    queued = _stop_queued_turns(paths, scoped, thread_ids, conversation_store=store)
    compact_stop = _stop_targeted_manual_compact(scope)
    if compact_stop is not None:
        return compact_stop
    if new_route and (scope.metadata["stop_scope"] == "session" or scope.metadata.get("target_thread_id")):
        result, active, roots, processes, pending, schedules = _stop_selected_threads(
            agent, paths, scoped, command, owner, thread_ids,
        )
    else:
        selected = thread_ids[0] if thread_ids else ""
        scoped = fast_replace(scoped, metadata={**scoped.metadata, "selected_stop_thread_id": selected})
        if frozen_unbound:
            result = ConversationControlResult("stop", False, "首次受理时没有绑定线程。")
        else:
            result = _execute_current_stop(agent, paths, scoped, command)
        active = int(result.ok and bool(result.request_id))
        roots = 0
        processes = 0
        pending = int(result.delivery_status == "unknown")
        schedules = []
    if queued and not result.ok and result.delivery_status != "unknown":
        result = ConversationControlResult("stop", True, f"已取消 {queued} 个排队回合。",
                                           request_id=_steer_expected_turn_id(scope), delivery_status="accepted")
    if new_route:
        result = fast_replace(result, details={**(result.details or {}),
            "stop_scope": scope.metadata["stop_scope"], "target_thread_ids": list(thread_ids),
            "queued_cancelled": queued, "active_stopped": active, "roots_stopped": roots,
            "processes_stopped": processes, "pending_identity_checks": pending,
            "partial": bool(pending), "durable_schedules": schedules,
        })
    return result


def _execute_current_stop(agent, paths, scope, command):
    running_stop = execute_running_stop(agent, paths, scope, command)
    if running_stop is not None:
        return running_stop
    live_requests = _live_window_requests(paths, scope)
    expected_turn_id = _steer_expected_turn_id(scope)
    if expected_turn_id:
        live_requests = [
            record
            for record in live_requests
            if _active_turn_request_id(record) == expected_turn_id
        ]
        if len(live_requests) != 1:
            return _stop_bound_background_turn(agent, paths, scope, command)
    if len(live_requests) > 1:
        return ConversationControlResult(
            "stop",
            False,
            "检测到多个冲突的活动回合，未猜测停止其中一个；请先让 Gateway 恢复器收口。",
        )
    if live_requests:
        return _stop_live_window_request(
            agent, paths, live_requests[0], scope,
            interrupt_only=command.operation == "interrupt",
        )
    # 会话运行时 interrupts the session's authoritative active turn.  Our
    # foreground request may already have yielded while its durable root
    # waits for children, so the ConversationThread active-task index—not
    # an ephemeral process/claim probe—owns this fallback.
    live_task = _active_conversation_task(agent, scope, ordinary_only=True)
    if live_task is not None:
        return _stop_active_task(
            agent, live_task, scope, interrupt_only=command.operation == "interrupt",
        )
    return _stop_session_leftovers(agent, scope, command)


def _stop_selected_threads(agent, paths, scope, command, owner, thread_ids):
    store = owner.conversation_store
    active = roots = processes = pending = 0
    deferred_cleanups: set[str] = set()
    failures: dict[str, str] = {}

    def unconfirmed(outcome):
        if outcome.delivery_status != "unknown":
            return 0
        redo = (outcome.details or {}).get(STOP_REDO_PENDING_DETAIL)
        keys = [redo] if isinstance(redo, str) else redo
        if isinstance(keys, list) and keys and all(isinstance(key, str) and key for key in keys):
            deferred_cleanups.update(keys)
        elif outcome.error_code:
            # 精确执行已退出不能代替未纳入四证的资源或身份核验。
            failures.setdefault(outcome.error_code, outcome.message)
            note_stop_acted_partial()
        return 1

    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    expected_turn_id = _steer_expected_turn_id(scope)
    live_by_thread = {}
    if expected is None and not expected_turn_id:
        for record in _live_window_requests(paths, scope):
            thread_id = _stop_request_thread_id(record.payload) or scope.metadata["unbound_stop_thread_id"]
            live_by_thread.setdefault(thread_id, []).append(record)
    for thread_id in thread_ids:
        if expected is not None and expected.thread_id != thread_id:
            continue
        scoped = fast_replace(scope, metadata={**scope.metadata, "selected_stop_thread_id": thread_id})
        if expected is not None or expected_turn_id:
            result = _execute_current_stop(agent, paths, scoped, command)
            active += int(result.ok)
            pending += unconfirmed(result)
            continue
        for record in live_by_thread.get(thread_id, ()):
            result = _stop_live_window_request(agent, paths, record, scoped)
            active += int(result.ok)
            pending += unconfirmed(result)
        target = read_control_execution_target(paths, store, thread_id)
        if target is not None and (target.kind != "task" or not target.runtime_authority):
            target = None
        claim, claim_error = store.claims.load_report(thread_id)
        if claim_error:
            note_stop_acted_partial()
            pending += 1
        if _claim_is_current(claim, thread_id):
            authority = claim.get("runtime_authority")
            turn_id = authority.get("invocation_run_id") if isinstance(authority, dict) else None
            if target is None and turn_id and _bound_background_turn_is_running(agent, scoped, turn_id):
                exact = fast_replace(scoped, metadata={**scoped.metadata, "expected_turn_id": turn_id})
                result = _stop_bound_background_turn(agent, paths, exact, command)
                roots += int(result.ok)
                pending += unconfirmed(result)
        links, errors, execution = _control_conversation_links_snapshot(store, thread_id)
        if errors:
            note_stop_acted_partial()
            pending += 1
        if not errors:
            links = _root_control_links(owner, _control_active_conversation_links(
                store, thread_id, links, execution=execution, include_detached=True,
            ))
            for link in links:
                record = _conversation_task_control_record(scoped, store.threads.require(thread_id), link)
                root_scope = scoped
                if target is not None and target.task_id == link.task_id:
                    root_scope = bind_execution_scope(scoped, target)
                    if root_scope is None:
                        note_stop_acted_partial()
                        pending += 1
                        continue
                result = _stop_active_task(agent, record, root_scope)
                roots += int(result.ok)
                pending += unconfirmed(result)
        result = _stop_session_leftovers(agent, scoped, command, wait_for_cleanup=True)
        processes += (result.details or {}).get("processes_stopped", 0)
        unknown = unconfirmed(result)
        pending += (result.details or {}).get("pending_identity_checks", unknown)
    schedules = _durable_stop_schedules(owner, thread_ids)
    ok = bool(active or roots or processes)
    message = f"已停止 {active} 个活动回合、{roots} 个后台根和 {processes} 个托管进程。" if ok else "当前范围内没有已确认的停止目标。"
    if schedules:
        message += f"已保留 {len(schedules)} 个耐久计划。"
    if pending:
        message += f"仍有 {pending} 项身份或退出状态待确认。"
    if failures:
        message += " ".join(failures.values())
    details = {STOP_REDO_PENDING_DETAIL: sorted(deferred_cleanups)} if deferred_cleanups and not failures else None
    error_code = next(iter(failures), "TASK_RESOURCE_STOP_UNCONFIRMED" if deferred_cleanups else "")
    return (ConversationControlResult("stop", ok, message, delivery_status="accepted" if ok or pending else "",
                                      error_code=error_code, details=details),
            active, roots, processes, pending, schedules)


def _durable_stop_schedules(owner, thread_ids):
    repository = getattr(owner, "scheduler_repository", None)
    if repository is None:
        return []
    jobs, _errors = repository.list_jobs()
    selected = set(thread_ids)
    return [{"job_id": job["job_id"], "thread_id": thread_id, "status": job["status"]}
            for job in jobs if (thread_id := job.get("source_thread_id") or job.get("thread_id")) in selected]


def prepare_gateway_new_session(
    base_agent: object, paths: GatewayPaths, scope: GatewayControlScope, leases: ExitStack,
) -> tuple[_PreparedNewSession | None, ConversationControlResult | None]:
    """在写执行回执前取得并保留原 owner 租约，核实前台活动。"""
    from .request_worker import _resolve_request_agent_for_owner

    scope = bind_gateway_control_scope_owner(base_agent, scope)
    try:
        owner_agent = _resolve_request_agent_for_owner(base_agent, scope.resolved_owner, leases)
    except PoolCapacityExceededError:
        return None, ConversationControlResult(
            "new", False, "当前网关的用户执行池已满，本次未切换会话，请稍后重试。",
            delivery_status="rejected", error_code="OWNER_POOL_CAPACITY_EXCEEDED",
            details={"effect_outcome": "not_started", "retryable": True},
        )
    processing, gap = _indexed_control_processing(paths, scope)
    if gap:
        return None, _unavailable_control_activity("new", gap)
    return _PreparedNewSession(owner_agent, any(_request_accepts_active_input(row) for row in processing)), None


def _execute_gateway_new_session(prepared: _PreparedNewSession, command, scope):
    from ..conversation.new_session import new_session_result

    if prepared.busy:
        return ConversationControlResult("new", False, "前台回合仍在运行；请等待完成或先 /stop 再 /new。",
                                         error_code="NEW_SESSION_BUSY")
    agent = prepared.owner_agent
    home = getattr(agent, "home_paths", None)
    store = agent.conversation_store
    current, error = store.threads.resolve_report(**_control_scope_binding_fields(scope))
    if error:
        return ConversationControlResult("new", False, "会话绑定不可读，未切换。", error_code="THREAD_BINDING_UNAVAILABLE")
    if prepared.expected_thread_id and (current is None or current.thread_id != prepared.expected_thread_id):
        # 对账与重新分派之间可能已有另一次切换，不能把新绑定当作原操作的起点。
        raise GatewayNewSessionBindingChanged()
    if current is None:
        current = store.threads.get_or_create({**initial_verbose_settings(getattr(agent, "config", None), scope.metadata, channel=scope.channel), "canonical_user_id": scope.user_id, "channel": scope.channel,
            "channel_user_id": scope.user_id, "channel_conversation_id": scope.conversation_id,
            "owner_id": getattr(home, "owner_id", ""), "owner_home": str(getattr(home, "owner_home_dir", ""))},
            metadata_workspace_unbound=True)
    if home is not None and (current.owner_id != home.owner_id or current.owner_home != str(home.owner_home_dir)):
        return ConversationControlResult("new", False, "会话不属于当前用户。", error_code="THREAD_SUCCESSOR_OWNER_MISMATCH")
    if prepared.before_switch is not None:
        prepared.before_switch(current.thread_id)
    binding = _matching_control_thread_binding(current, scope)
    if binding is None and current.channel_bindings:
        # 2.9：通道索引已解析到本线程却缺本窗口的绑定行时，先在同线程补记本窗口绑定（不改路由），
        # 不让继任事务从别的窗口绑定里猜（单个他人绑定会把新会话建给别的窗口，多个则报歧义）。
        current = store.threads.bind_channel({
            "thread_id": current.thread_id, "channel": scope.channel, "channel_user_id": scope.user_id,
            "channel_conversation_id": scope.conversation_id, "canonical_user_id": scope.user_id,
        })
        binding = _matching_control_thread_binding(current, scope)
    roots = _session_background_roots(agent, scope, include_current=True)
    result = new_session_result(store, current.thread_id, title=command.value, binding=binding,
                                background_root_count=len(roots))
    return _confirm_control_channel_binding(store, scope, current, result)


def control_resource_refusal(kind, exc):
    from .io import GatewayLockDeadlineExpired

    if isinstance(exc, GatewayLockDeadlineExpired):
        code, reason = exc.error_code, "等待会话锁超时"
    elif isinstance(exc, PoolCapacityExceededError):
        code, reason = "OWNER_POOL_CAPACITY_EXCEEDED", "用户执行池已满"
    else:
        code, reason = "GATEWAY_CONTROL_IO_BUSY", "本地读写资源暂时不足"
    return ConversationControlResult(
        kind, False, f"{reason}，本次操作尚未生效。可以等待重试，也可以保留当前状态。",
        delivery_status="rejected", error_code=code, details={"effect_outcome": "not_started", "retryable": True},
    )


class GatewayNewSessionBindingChanged(RuntimeError):
    """原回执指定的前任已失去当前绑定，须重新读回。"""


# 函数用途: 取线程上与本次认证窗口（通道、用户、会话）完全相同的绑定行。
def _matching_control_thread_binding(thread, scope):
    return next((row for row in thread.channel_bindings if row.channel == scope.channel
        and row.channel_user_id == scope.user_id and row.channel_conversation_id == scope.conversation_id), None)


# LLM: 60-TUI 2.9：/new 只有在本窗口的通道绑定确实解析到新建的继任线程（绑定回执）后才报告成功，
#   客户端据此清屏并把下一回合发往新会话；解析不到时如实报告未确认，不让客户端切到网关不会路由的线程。
# 函数用途: 复核本窗口绑定已指向实际继任线程，成功时在结果里标记 binding_confirmed。
def _confirm_control_channel_binding(store, scope, current, result):
    if not result.ok:
        return result
    details = dict(result.details or {})
    successor = str(details.get("thread_id") or "")
    resolved, error = store.threads.resolve_report(**_control_scope_binding_fields(scope))
    binding_scope = [scope.channel, scope.user_id, scope.conversation_id]
    if (
        error is None and resolved is not None and successor == resolved.thread_id
        and successor != current.thread_id and details.get("predecessor_thread_id") == current.thread_id
        and (resolved.owner_id, resolved.owner_home) == (current.owner_id, current.owner_home)
        and resolved.metadata.get("predecessor_thread_id") == current.thread_id
        and resolved.metadata.get("predecessor_binding") == binding_scope
        and _matching_control_thread_binding(resolved, scope) is not None
    ):
        return fast_replace(result, details={**details, "binding_confirmed": True})
    return ConversationControlResult(
        "new", False, "新会话已创建，但当前通道尚未确认切换到新会话；请用 /status 核对后再继续。",
        error_code="THREAD_SUCCESSOR_BINDING_UNCONFIRMED", delivery_status="unknown",
        details={**details, "binding_confirmed": False, "view_reset": False, "effect_outcome": "unknown"},
    )


# LLM: 调用方已完成命令鉴权；首次绑定同时记录认证Home的owner；缺HomePaths时保留canonical storage.root，不猜基础Agent或最新线程。
# 函数用途: 接通目录及分叉领域服务；仅首次dir创建会话，空fork明确拒绝。
def _execute_gateway_workspace_control(base_agent, command, scope, *, is_admin: bool):
    from ..conversation.workspace_context import execute_workspace_control

    owner_agent = _request_agent_for_scope(base_agent, scope)
    store = owner_agent.conversation_store
    home = getattr(owner_agent, "home_paths", None)
    owner_home = Path(getattr(home, "owner_home_dir", "") or store.storage.root.parent)
    thread = store.threads.resolve(**_control_scope_binding_fields(scope))
    if thread is None:
        if command.kind == "fork":
            return ConversationControlResult("fork", False, "当前还没有可分叉的会话。", error_code="WORKSPACE_CONTROL_INVALID")
        thread = store.threads.get_or_create({**initial_verbose_settings(getattr(owner_agent, "config", None), scope.metadata, channel=scope.channel), "canonical_user_id": scope.user_id, "channel": scope.channel,
            "channel_conversation_id": scope.conversation_id, "channel_user_id": scope.user_id,
            "owner_id": getattr(home, "owner_id", ""), "owner_home": str(owner_home)})
    return execute_workspace_control(store, command, thread_id=thread.thread_id, owner_home=owner_home, is_admin=is_admin)


# LLM: Gateway 只解析已认证的 typed session event 并解析 owner；真正 durable reason 仍由 Memory Service 持有。
# 函数用途: 把会话 close/reset 信号提交给正确 owner 的唯一 MemoryCuratorService。
def request_gateway_memory_curator_lifecycle(
    base_agent: object,
    *,
    scope: GatewayControlScope,
    event: str,
) -> MemoryCuratorLifecycleRequest:
    owner_agent = _request_agent_for_scope(base_agent, scope)
    return request_memory_curator_for_session(owner_agent, event=event)


def _ordinary_input_options_match(prepared: dict, processing: _GatewayRequestRecord | None) -> bool:
    from ..conversation.chat_style import CHAT_RESPONSE_STYLE_INJECT
    from .input_target_observation import active_text_options_match
    from .request_client import GatewayAskExecutionOptions

    incoming = GatewayAskExecutionOptions.from_payload(prepared)
    current = GatewayAskExecutionOptions.from_payload(processing.payload if processing is not None else {})
    if active_text_options_match(prepared):
        # 客户端未声明执行选项时沿用原轮；显式的保存、显示、恢复语义不能在插话时丢失。
        if "save" not in prepared:
            return True
        return (not current.inject and not current.prompt_files
                and (incoming.save, incoming.include_prompt, incoming.resume_context)
                == (current.save, current.include_prompt, current.resume_context))
    # 旧 TUI 没有样式来源位，只有原轮与本次都具有完整的默认 TUI 选项，才沿用已生效的设置。
    for observed in (incoming, current):
        canonical = GatewayAskExecutionOptions(
            inject=(CHAT_RESPONSE_STYLE_INJECT,), save=incoming.save, resume_context=incoming.resume_context,
            input_media=observed.input_media, tool_approval=True, rich_transcript=True,
            tui_streaming=True, sealed_chunk_replay=True,
        )
        if observed != canonical:
            return False
    return active_text_options_match({**prepared, "inject": []})


# LLM: 普通输入只用真实 claim 选择实际执行者；processing 等待者和活动链接不能冒充执行权，提交时再复核同一代次。
# 函数用途:把前台或后台正在执行时的补充消息交给当前代理，不让后台 Goal 的插话排到整个任务之后。
def steer_active_conversation_if_running(
    agent: object,
    paths: GatewayPaths,
    *,
    message: str,
    scope: GatewayControlScope,
    prepared_request: dict | None = None,
) -> ConversationControlResult | None:
    """Route ordinary input into the exact active turn, or report no active turn.

    This adapts 会话运行时 ``steer_input`` semantics to the durable Gateway thread:
    structured owner/conversation state selects the exact live run, while the
    message remains opaque user input.  A caller can safely fall back to a normal
    queued request when this returns ``None`` or a non-success result.
    """
    target, active = resolve_execution_control(agent, paths, scope)
    if target is None or active is None:
        return None
    bound_scope = bind_execution_scope(scope, target)
    if bound_scope is None:
        return _execution_changed_result("steer", _steer_expected_turn_id(scope))
    processing = active.linked_request if active.target_kind == "task" else active
    if prepared_request is not None and not _ordinary_input_options_match(prepared_request, processing):
        return None
    user_input = str(message or "").strip()
    result = _steer_active_request(
        agent,
        paths,
        active,
        ConversationControlCommand("steer", value=user_input, valid=bool(user_input)),
        bound_scope,
        prepared_request=prepared_request,
    )
    if result.ok and processing is not None and active is not processing:
        # `/ask` callers keep polling the live Gateway request that already owns
        # the response stream.  The guidance itself remains bound to the linked
        # durable task so it survives the foreground/background handoff.
        return ConversationControlResult(
            result.kind,
            result.ok,
            result.message,
            request_id=_record_id(processing),
            status=result.status,
            delivery_status=result.delivery_status,
            guidance_dedupe_key=result.guidance_dedupe_key,
        )
    return result


# LLM: C12a（2026-10-01）：没有热请求、也没有可控根任务时 `/stop` 的会话级出口。/interrupt 按设计保留已启动的后台进程，
#   几分钟后发现层账本自愈还会把仍 active 的中断任务记成 cancelled——原来这里只回"没有运行中的内容"，这些进程从此
#   没有入口能停。只认本会话精确 thread_id 的托管登记；仍 active 的任务与执行状态里仍在跑的任务（审计、分离任务等由
#   各自入口管）一律保护；会话任务记录或执行状态读不出就 fail closed（报未确认、一个都不停）。`/interrupt` 不进这里：
#   中断不冒充资源清理。冻结同步完成，进程组回收交给锁外线程；回执列出 pid 与 task/run 归属。TUI 与飞书共用本入口。
#   改口径同步 test_gateway_stop_session_leftovers.py 与 cli/chat_parts/control_runtime 的本地同名出口。
# 函数用途: 无运行中回合时 /stop 停止本会话遗留的后台资源（什么都没有时照旧回"没有运行中的内容"），/interrupt 如实回无可中断。
def _stop_session_leftovers(
    agent: object, scope: GatewayControlScope, command: ConversationControlCommand, *, wait_for_cleanup: bool = False,
) -> ConversationControlResult:
    from .background_resource_report import (
        background_resource_lines,
        cleanup_session_leftover_processes,
        freeze_session_leftover_processes,
    )

    if command.operation == "interrupt":
        return ConversationControlResult("stop", False, "当前没有执行中的回合，无需中断。")
    nothing = ConversationControlResult("stop", False, "当前没有运行中的内容，无需停止。")
    allowed_processes = allowed_stop_process_ids()
    if allowed_processes is not None and not allowed_processes:
        # 原冻结已确定没有受管会话，PTY 另由原清单验证；无需重新扫描任务保护集。
        return nothing
    try:
        owner_agent = _request_agent_for_scope(agent, scope)
        store = owner_agent.conversation_store
        thread = _control_stop_thread(store, scope)
        if thread is None:
            return nothing
        owner_home = str(Path(str(owner_agent.home_paths.owner_home_dir)).expanduser().resolve(strict=False))
        frozen = freeze_session_leftover_processes(
            owner_home, thread.thread_id, _session_protected_task_ids(store, thread.thread_id),
            task_link_report=store.tasks.load_report, allowed_session_ids=allowed_processes,
        )
        for row in frozen.processes:
            if row.get("run_id"):
                note_stop_target("processes", row.get("session_id"))
        if frozen.unconfirmed:
            # S1-4：缺 run 归属没停的遗留进程、冻结报错的批次都不在 acted 里，回执不能凭其余目标退出收为 completed。
            note_stop_acted_partial()
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        # S1-4：读不出就一个都没停、也不知道有没有目标，acted 不完整；回执不能凭空的 acted 收为 completed。
        note_stop_acted_partial()
        return ConversationControlResult(
            "stop", False, "本会话资源状态暂时不可读，未执行停止。", delivery_status="unknown",
            error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    if not frozen.processes and not frozen.unconfirmed:
        return nothing
    if wait_for_cleanup:
        reports = cleanup_session_leftover_processes(frozen)
        confirmed = {row["session_id"] for report in reports for row in report.get("sessions", ())
                     if row["confirmed"] is True}
        pending = max(len(frozen.processes) - len(confirmed), int(frozen.unconfirmed))
        return ConversationControlResult("stop", bool(confirmed), "后台进程的停止结果已核对。",
            delivery_status="unknown" if pending else "accepted",
            details={"processes_stopped": len(confirmed), "pending_identity_checks": pending})
    threading.Thread(
        target=cleanup_session_leftover_processes, args=(frozen,),
        name=f"stop-leftovers-{thread.thread_id}", daemon=True,
    ).start()
    lines = "\n".join(background_resource_lines(list(frozen.processes), list(frozen.failed)))
    if frozen.unconfirmed:
        return ConversationControlResult(
            "stop", False, f"已受理停止本会话遗留的 {len(frozen.processes)} 个后台资源，部分停止尚未确认：\n{lines}",
            delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    return ConversationControlResult(
        "stop", True, f"已受理停止本会话遗留的 {len(frozen.processes)} 个后台资源，正在按进程组回收：\n{lines}",
        delivery_status="accepted",
    )


# LLM: 会话级遗留停止的保护集：本会话仍 active 的任务关联（普通根任务前面已走 _stop_active_task，剩下的是审计、
#   分离任务、子代理投影这类由各自入口控制的），加上执行状态里仍在跑的任务。任一来源读不出就抛错，调用方 fail closed。
# 函数用途: 返回本会话里不能被"遗留资源"停止碰到的根任务编号集合。
def _session_protected_task_ids(store: object, thread_id: str) -> frozenset[str]:
    from ..conversation.task_promotion import conversation_thread_execution_state

    links, load_errors = store.tasks.active_report(thread_id)
    execution = conversation_thread_execution_state(store, thread_id)
    if load_errors or execution.get("state_available") is not True:
        raise ValueError("会话任务或执行状态读不出，不能确认哪些资源仍归运行中的任务")
    active = {
        str(getattr(link, "task_id", "") or "") for link in links
        if str(getattr(link, "status", "") or "").strip().lower() == "active"
    }
    return frozenset(active | {str(item) for item in execution.get("running_task_ids") or []})


# LLM: 派活回合跑在后台片里，不属于前台窗口请求集合。它真实存在的结构化事实是**会话任务的绑定**
#   （目标会话确认消费正文时把这一轮的 turn_id 写进 task.conversation_request_id），这一片自己就用
#   同一个 bound turn 注册了专用可中断名。这里只沿绑定 + 后台认领记录确认"它确实在跑"，再打专用名；
#   拿不到绑定或认领已不在跑就如实不确认（fail closed），不改回 done、不伪造成功。
#   普通持久任务已经由统一 execution_target 处理；此入口只保留会话派活的原显式绑定合同。
# 函数用途: 停止一条已绑定但不在前台窗口里的后台会话任务回合。
def _stop_bound_background_turn(
    agent: object,
    paths: GatewayPaths,
    scope: GatewayControlScope,
    command: ConversationControlCommand,
) -> ConversationControlResult:
    # 与调用方同一个来源：本次停止请求携带的精确回合号。
    expected_turn_id = _steer_expected_turn_id(scope)
    # S1-4：只停首次受理时冻结的后台回合，之后才出现的回合与已切换的回合同样按“目标已变”拒绝。
    if (not stop_turn_has_frozen_claim(expected_turn_id) and stop_target_allowed("turns", expected_turn_id)
            and _bound_background_turn_is_running(
            agent, scope, expected_turn_id)):
        if interrupt_by_name(session_task_interrupt_name(expected_turn_id)):
            note_stop_target("turns", expected_turn_id)
            return ConversationControlResult(
                "stop",
                True,
                "已停止目标上执行这个任务的回合。",
                request_id=expected_turn_id,
            )
        return ConversationControlResult(
            "stop",
            False,
            "目标回合已不在执行中，未确认停止。",
            request_id=expected_turn_id,
            delivery_status="rejected",
        )
    return ConversationControlResult(
        "stop",
        False,
        "目标回合已结束或切换，未停止其他回合。",
        request_id=expected_turn_id,
        delivery_status="rejected",
        error_code="EXECUTION_TARGET_CHANGED",
        details={"effect_outcome": "not_started"},
    )


# LLM: 精确后台 claim 的原执行身份给出 task/turn 定位；只读该任务，不让无关坏记录扩大拒绝范围。
# 函数用途: 核对同 owner/thread/task/turn/claim 后，允许原专用中断名停止这一回合；未知身份继续拒绝。
def _bound_background_turn_is_running(
    base_agent: object, scope: GatewayControlScope, expected_turn_id: str,
) -> bool:
    turn_id = str(expected_turn_id or '').strip()
    if not turn_id:
        return False
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        thread = _control_stop_thread(store, scope)
        owner_id = str(owner_agent.home_paths.owner_id)
        if thread is None or not thread.thread_id or thread.owner_id != owner_id:
            return False
        claim, error = store.claims.load_report(thread.thread_id)
        if error or not _claim_is_current(claim, thread.thread_id):
            return False
        authority = claim.get('runtime_authority')
        if (not isinstance(authority, dict) or authority.get('schema_version') != 'conversation_claim_execution.v1'
                or authority.get('claim_id') != claim['claim_id'] or authority.get('invocation_run_id') != turn_id
                or any(not isinstance(authority.get(key), str) or not authority[key]
                       for key in ('task_id', 'run_id', 'agent_run_id', 'attempt_id'))
                or claim.get('task_id') not in {'', authority['task_id']}):
            return False
        task = store.session_tasks.load(authority['task_id'])
        if (task is None or task.task_id != authority['task_id'] or task.target_thread_id != thread.thread_id
                or task.conversation_request_id != turn_id or task.status != 'accepted'):
            return False
        sender = store.threads.require(task.sender_thread_id)
        if sender.owner_id != owner_id or sender.owner_home != thread.owner_home:
            return False
        return True
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


# LLM: 先解析可信 owner；首次创建时共用请求目录校验，仅初始化空 cwd，不能重定向已绑定任务。
# 函数用途: 为显式 `/goal` 命令解析当前 owner/thread 并执行目标操作。
def _execute_goal_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    """Execute an explicit `/goal` lifecycle operation on this exact conversation."""
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        cwd, roots = "", ()
        if command.operation == "create" and scope.workspace is not None:
            cwd, roots = gateway_request_workspace_scope(owner_agent, {"workspace": scope.workspace})
        thread = store.threads.get_or_create(
            {
                **initial_verbose_settings(getattr(owner_agent, "config", None), scope.metadata, channel=scope.channel),
                "canonical_user_id": scope.user_id,
                "owner_id": str(getattr(getattr(owner_agent, "home_paths", None), "owner_id", "") or ""),
                "owner_home": str(
                    getattr(getattr(owner_agent, "home_paths", None), "owner_home_dir", "") or ""
                ),
                **_control_scope_binding_fields(scope),
                "title": command.value[:80] or "持续目标",
            }
        )
        return execute_goal_control_operation(
            GoalControlRequest(
                owner_agent=owner_agent,
                store=store,
                thread=thread,
                command=command,
                scope=scope,
                initial_cwd=cwd,
                initial_workspace_roots=roots,
                resume_registry=lambda task_id: _resume_task_registry_record(owner_agent, task_id),
            )
        )
    except GatewayWorkspaceScopeError as exc:
        return ConversationControlResult("goal", False, str(exc), error_code=exc.error_code)
    except Exception:
        return ConversationControlResult("goal", False, "持续目标状态暂时不可用，请稍后重试。")


_EFFORT_USAGE = ("用法：/effort [auto|off|low|medium|high|xhigh|max|ultra|default]（default 清除本会话设置，回到全局默认）；"
                 "/effort probe 检测当前模型是否支持调节；/effort revert <编号> 撤销检测写入的档案修改")

# LLM: 会话设置类命令（/verbose、/effort）可在第一条消息之前执行，因此按已认证 scope 取或建精确 owner/thread。
# 函数用途: 为会话设置命令取得当前会话线程，不存在时以“会话设置”标题创建。
def _settings_thread(owner_agent: object, scope: GatewayControlScope) -> object:
    home_paths = getattr(owner_agent, "home_paths", None)
    return owner_agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": scope.user_id,
            "owner_id": str(getattr(home_paths, "owner_id", "") or ""),
            "owner_home": str(getattr(home_paths, "owner_home_dir", "") or ""),
            **_control_scope_binding_fields(scope),
            **initial_verbose_settings(getattr(owner_agent, "config", None), scope.metadata, channel=scope.channel),
            "title": "会话设置",
        }
    )


# LLM: 详细输出是逐线程控制设置，命令正文不得进入模型回合。
# 函数用途:在精确 owner/thread 上读取或修改过程显示档位，并返回确定性系统回执。
def _execute_verbose_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        thread = _settings_thread(owner_agent, scope)
        if command.value:
            thread = store.threads.update_verbose_level(thread.thread_id, command.value)
        level = effective_verbose_level(thread, scope.metadata, channel=scope.channel)
        return ConversationControlResult(
            "verbose",
            True,
            render_verbose_control(level, command),
        )
    except Exception:
        return ConversationControlResult(
            "verbose",
            False,
            "当前会话的详细过程设置暂时不可用，请稍后重试。",
        )


# LLM: /recover 只在已认证 scope 解析出的 owner/thread 上执行，不创建线程；读写细节归 turn_recovery_control。
# 函数用途: 为 /recover 解析当前会话的 owner 与线程，再交给恢复控制模块查看或解除阻塞。
def _execute_recover_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        thread = _conversation_thread_for_scope(owner_agent.conversation_store, scope)
        return execute_turn_recovery_control(owner_agent, thread, command)
    except Exception:
        return ConversationControlResult(
            "recover",
            False,
            "当前会话的执行恢复状态暂时不可用，请稍后重试。",
        )


# LLM: /restart 按已认证 scope 解析 owner（不创建线程），管理员判定与请求写入归 restart_control。
# 函数用途: 为 /restart 解析当前会话的 owner 与线程，再交给重启控制模块校验管理员并安排安全重启。
def _execute_restart_control(
    base_agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        thread = _conversation_thread_for_scope(owner_agent.conversation_store, scope)
        return execute_restart_control(owner_agent, thread, command, paths=paths)
    except Exception:
        return ConversationControlResult("restart", False, "暂时无法安排 Gateway 重启，请稍后重试。")


# LLM: /endtask 按已认证 scope 解析 owner（不创建线程）；管理员判定、只读预览和结束动作都归 end_task_control。
# 函数用途: 为 /endtask 解析当前会话的 owner，再交给结束会话任务模块查看或结束卡在等待中的定时会话任务。
def _execute_end_task_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    try:
        return execute_end_task_control(_request_agent_for_scope(base_agent, scope), command)
    except Exception:
        return ConversationControlResult("endtask", False, "暂时无法查看或结束定时会话任务，请稍后重试。")


# LLM: /wakes 按已认证 scope 解析 owner（不创建线程）；管理员判定、列表、预览和重放都归 wake_ops_control。
# 函数用途: 为 /wakes 解析当前会话的 owner，再交给唤醒运维模块查看或重放已结案的后台唤醒。
def _execute_wake_ops_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    try:
        return execute_wake_ops_control(_request_agent_for_scope(base_agent, scope), command)
    except Exception:
        return ConversationControlResult("wakes", False, "暂时无法查看或重放已结案的后台唤醒，请稍后重试。")


# LLM: /context 只读投影Gateway预检所用的同一所有者、线程、提示计量器及压缩策略，不得创建线程或触发压缩。
# 函数用途: 查看当前会话的估算占用、模型窗口、自动压缩线和压缩代际。
def _execute_context_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    del command
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        thread = _conversation_thread_for_scope(store, scope)
        from ..conversation.model_execution_scope import selected_model_scope

        with selected_model_scope(owner_agent, thread_id=thread.thread_id if thread else "", active=False):
            usage = inspect_conversation_context(owner_agent, store, thread)
            model_name = str(getattr(getattr(owner_agent, "config", None), "model_name", "") or "")
        return ConversationControlResult(
            "context",
            True,
            render_conversation_context_usage(usage, model_name=model_name),
        )
    except Exception:
        return ConversationControlResult(
            "context",
            False,
            "当前会话的上下文状态暂时不可用，请稍后重试。",
        )


# 手动压缩在进入摘要车道前登记原消息身份，TUI Esc 只中断该操作及其模型连接。
# status只读同一线程且不注册摘要；比例设置只改metadata，reset/default清除覆盖，锁定错误保留结构化码。
# 函数用途: 设置当前线程比例，或为手动摘要建立精确中断身份。
def _execute_compact_control(
    base_agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *,
    control_activity: _PreparedControlActivity | None = None,
) -> ConversationControlResult:
    if command.operation == "status":
        from ..conversation.compact_threshold_policy import compact_status_result

        owner_agent = _request_agent_for_scope(base_agent, scope)
        return compact_status_result(owner_agent, _conversation_thread_for_scope(owner_agent.conversation_store, scope))
    if command.operation == "threshold":
        from ..conversation.compact_threshold_policy import (
            resolve_thread_compact_policy,
            thread_with_compact_threshold,
        )
        from ..plugin_host.errors import HostAPIError

        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        thread = _conversation_thread_for_scope(store, scope)
        if thread is None:
            return ConversationControlResult("compact", False, "当前会话尚未建立，无法设置压缩比例。", error_code="THREAD_UNAVAILABLE")
        try:
            value = None if command.value in {"reset", "default"} else int(command.value)
            updated = store.threads.update_atomic(thread.thread_id,
                lambda row: thread_with_compact_threshold(owner_agent, row, value))
            policy = resolve_thread_compact_policy(owner_agent, updated, use_frozen=False)
        except HostAPIError as error:
            return ConversationControlResult("compact", False, "管理员已锁定压缩策略，不能修改当前会话比例。",
                                             error_code=error.code, details={"http_status": error.status})
        return ConversationControlResult("compact", True,
            f"当前会话压缩比例：{policy['effective_trigger_percent']}%（{policy['effective_source']}）。",
            details={"compact_policy": policy})
    client_message_id = str(scope.metadata.get("message_id") or "").strip()
    if not client_message_id:
        client_message_id = new_id("manual-compact-local")
    interrupt_name = conversation_compact_interrupt_name(
        scope.user_id,
        scope.channel,
        scope.conversation_id,
        client_message_id,
    )
    if not _MANUAL_COMPACT_ADMISSION.try_enter(base_agent):
        return ConversationControlResult(
            "compact",
            False,
            "网关正有多个手动 /compact 同时进行，本次未压缩，会话历史与游标保持原状；请稍后重试。",
            error_code="COMPACT_CONTROL_BUSY", delivery_status="rejected",
            details={"effect_outcome": "not_started", "retryable": True},
        )
    try:
        with register_interruptible(interrupt_name):
            return _execute_registered_compact_control(
                base_agent, paths, command, scope, control_activity=control_activity,
            )
    finally:
        _MANUAL_COMPACT_ADMISSION.leave()


# LLM: 手动压缩在控制线程上同步调用摘要模型（实测单次 6–16 秒）；在途数达到控制车道线程数一半即回 typed 忙碌，
#   不排队、不后台化、不提前回成功，回执始终是真实完成后的结果。控制线程≥2 时 /control 的 /stop 等请求始终留有
#   另一半控制线程；只有 1 个控制线程时同步 compact 仍会占住它（POST /stop 与 /client/agent-stop 另有停止执行池）。
#   上限只复用 gateway_http_control_lane_workers；为 0（未启用独立控制车道）时沿原行为不设上限。锁只护计数，不跨 I/O。
# 类用途: 进程内有界统计手动压缩同步占用的控制线程数。
class _ManualCompactAdmission:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0

    # 函数用途: 非阻塞领取一个手动压缩名额；名额已满返回 False，调用方不得等待。
    def try_enter(self, agent: object) -> bool:
        workers = getattr(getattr(agent, "config", None), "gateway_http_control_lane_workers", 0)
        workers = workers if type(workers) is int else 0
        with self._lock:
            if workers > 0 and self._active >= max(1, workers // 2):
                return False
            self._active += 1
            return True

    # 函数用途: 归还 try_enter 领取的名额。
    def leave(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


_MANUAL_COMPACT_ADMISSION = _ManualCompactAdmission()


# LLM: 手动Compact显式绕过自动熔断冷却，仍沿原失败账及成功清零；只覆盖车道内已完成来源，历史估算不证明未来容量。
# 原摘要面仍只准备一次，取消或冲突不推进来源游标；按source.messages裁决空来源，不能凭旧全局游标猜。
# 函数用途: 对精确空闲会话执行可恢复自动熔断的手动压缩，保留无来源、停止、占用及失败回执。
def _execute_registered_compact_control(
    base_agent: object,
    paths: GatewayPaths,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *,
    control_activity: _PreparedControlActivity | None = None,
) -> ConversationControlResult:
    from .io import GatewayLockDeadlineExpired, gateway_slow_control_action_scope

    if control_activity is None:
        control_activity, refusal = prepare_gateway_control_activity(base_agent, paths, command, scope)
        if refusal is not None:
            return refusal
    if control_activity.active is not None:
        return ConversationControlResult(
            "compact",
            False,
            "当前任务仍在运行；请等本轮完成或先使用 /stop，再执行 /compact。",
            error_code="COMPACT_TURN_ACTIVE",
        )
    scope = control_activity.scope
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        thread = _conversation_thread_for_scope(store, scope)
        if thread is None:
            return ConversationControlResult(
                "compact",
                True,
                "当前会话还没有可压缩的历史。",
            )
        from ..backends.provider_headers import provider_runtime_scope
        from ..conversation.compact import load_conversation_compact_source
        from ..conversation.compact_scope import THREAD_COMPACT_SCOPE
        from ..conversation.model_execution_scope import selected_model_scope

        with (
            gateway_slow_control_action_scope(config=getattr(owner_agent, "config", None)),
            _manual_compact_lane(owner_agent, store, thread.thread_id),
            selected_model_scope(owner_agent, thread_id=thread.thread_id),
            provider_runtime_scope(owner_agent, SimpleNamespace(thread_id=thread.thread_id)),
        ):
            refreshed = store.threads.load(thread.thread_id)
            if refreshed is None:
                raise OSError("conversation thread disappeared before manual compact")
            source = load_conversation_compact_source(
                owner_agent, store, refreshed, scope=THREAD_COMPACT_SCOPE,
            )
            if not source.messages:
                return _manual_compact_noop_result()
            before = _manual_compact_source_tokens(owner_agent, source)
            compacted = prepare_conversation_context(
                owner_agent,
                store,
                refreshed,
                options=ConversationCompactOptions(
                    force=True,
                    bypass_circuit_breaker=True,
                    custom_instructions=command.value,
                    interrupt_check=is_interrupted,
                    source=source,
                    model_surface=ConversationCompactModelSurface(
                        context_scope="conversation",
                    ),
                ),
            )
        if not compacted.compacted:
            return _manual_compact_noop_result()
        return ConversationControlResult(
            "compact",
            True,
            (
                f"Context compacted · generation {compacted.thread.compact_generation}\n"
                f"会话历史估算（不含下一请求）：{before:,} → "
                f"{compacted.projected_tokens:,} tokens；"
                f"压缩前待处理历史 {len(source.messages)} 条已完成消息。"
            ),
            status=ConversationTaskStatus(
                state="idle",
                compact_generation=compacted.thread.compact_generation,
            ),
        )
    except GatewayLockDeadlineExpired:
        raise
    except InterruptedError:
        if is_interrupted():
            return ConversationControlResult(
                "compact",
                False,
                "上下文压缩已中断；原历史、游标和 compact 次数均保持不变。",
                error_code="COMPACT_INTERRUPTED",
            )
        return ConversationControlResult(
            "compact",
            False,
            "当前会话正被另一个执行轮占用，本次未压缩；请稍后重试。",
            error_code="COMPACT_LANE_BUSY",
        )
    except ConversationCompactError as exc:
        # LLM: 压缩失败是 typed 运行时事实。像 COMPACT_FIXED_PREFIX_TOO_LARGE 这种"当前窗口根本装不下"
        #   的失败重试永远不会成功，不能统一回一句"请稍后重试"误导用户反复等——如实回报失败码与原话。
        # 函数用途: 把 typed 压缩失败如实上报，保留原始原因与失败码。
        code = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or "COMPACT_FAILED")
        detail = str(exc) or "手动 compact 未完成，会话游标保持原状。"
        return ConversationControlResult(
            "compact",
            False,
            f"{detail}（失败码 {code}；会话游标保持原状）",
            error_code=code,
        )
    except Exception:
        return ConversationControlResult(
            "compact",
            False,
            "手动 compact 未完成，会话游标保持原状；请稍后重试。",
            error_code="COMPACT_FAILED",
        )


# LLM: 只估算车道内冻结的thread来源；复用原计量器，不读取更晚head或将数字当未来业务容量证明。
# 函数用途: 给手动回执计算与本次摘要同范围的压缩前历史大小。
def _manual_compact_source_tokens(agent: object, source: object) -> int:
    from ..conversation.compact import _projected_context_tokens

    context = source.compact_context
    return _projected_context_tokens(
        agent, context.view.summary if context is not None else source.thread.summary,
        list(source.messages), "",
        operation_evidence=(context.view.operation_evidence if context is not None else source.thread.compact_operation_evidence),
        recent_operation_evidence=source.recent_operation_evidence,
    )


# LLM: source为空或原Compact返回未提交时均只投影同一个成功no-op，不能补写空摘要或推进代次。
# 函数用途: 返回手动压缩没有新历史时的统一回执。
def _manual_compact_noop_result() -> ConversationControlResult:
    return ConversationControlResult("compact", True, "当前会话没有新的已完成历史需要压缩。")


# LLM: 车道允许五秒短暂争用并始终响应原用户停止令牌；取得后仍由原心跳覆盖摘要和受保护提交，不新增锁权威。
# 函数用途: 为手动Compact有界等待单会话执行权，五秒到期或精确Esc停止时中断排队。
def _manual_compact_lane(owner_agent: object, store: object, thread_id: str):
    config = getattr(owner_agent, "config", None)
    ttl_seconds = max(
        1,
        int(getattr(config, "background_claim_ttl_seconds", 90) or 90),
    )
    deadline = time.monotonic() + 5.0
    # 续约间隔只按租约 TTL 推导，配置里没有单独的心跳键（原 background_claim_heartbeat_interval_seconds 已并入 TTL）。
    return conversation_run_lane(
        ConversationRunLaneRequest(
            store=store,
            thread_id=thread_id,
            claim_task_id=new_id("manual-compact"),
            reason="manual_conversation_compact",
            lease_seconds=ttl_seconds,
            heartbeat_interval_seconds=claim_heartbeat_interval_seconds(ttl_seconds=ttl_seconds),
            interrupt_check=lambda: is_interrupted() or time.monotonic() >= deadline,
            runtime_facts={"execution_source": "conversation_control"},
        )
    )


# LLM: 携带 target_control_message_id 的停止只能中断同一认证用户、通道及会话下登记的手动压缩；
# 精确目标不存在时绝不回落到前台任务、子代理树或其他所有者的操作。
# 函数用途: 处理 TUI 在手动 Compact 动画期间发来的精确 Esc 停止请求。
def _stop_targeted_manual_compact(
    scope: GatewayControlScope,
) -> ConversationControlResult | None:
    target = str(scope.metadata.get("target_control_message_id") or "").strip()
    if not target:
        return None
    if len(target) > 256:
        return ConversationControlResult(
            "stop",
            False,
            "目标 Compact 身份无效，未停止其他内容。",
            request_id=target[:256],
            delivery_status="rejected",
            error_code="COMPACT_STOP_TARGET_INVALID",
        )
    interrupt_name = conversation_compact_interrupt_name(
        scope.user_id,
        scope.channel,
        scope.conversation_id,
        target,
    )
    if interrupt_by_name(interrupt_name):
        return ConversationControlResult(
            "stop",
            True,
            "已请求停止当前上下文压缩；正在保留原历史。",
            request_id=target,
            delivery_status="accepted",
        )
    return ConversationControlResult(
        "stop",
        False,
        "目标上下文压缩已经结束或切换，未停止其他内容。",
        request_id=target,
        delivery_status="rejected",
        error_code="COMPACT_STOP_TARGET_INACTIVE",
    )


# LLM: 智能程度是会话线程设置（reasoning_effort），命令文本不进入模型轮；set 只写本线程字段，default 清除回落全局默认。
#   检测相关（set 时的自动检测、probe、revert）全交给 conversation/reasoning_probe.effort_probe_lines，先执行再渲染，
#   回执里的“当前模型效果”因此反映撤销之后的状态。检测在后台跑，这里不等网络。回执按当前会话模型的结构化控制方式
#   说明实际效果，xhigh/ultra 降档与发送共用唯一表；模型不支持时如实说明不改变请求。查看时末尾附八档提示（IM 没有菜单）。
# 函数用途: 查看或设置本会话的智能程度、检测或撤销检测写入，并说明在当前模型上怎样生效。
def _execute_effort_control(
    base_agent: object,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
) -> ConversationControlResult:
    from ..backends.reasoning_control import describe_level_choices
    from ..conversation.reasoning_probe import effort_probe_lines, read_effort_probe_view
    from ..plugin_host.errors import HostAPIError
    from ..settings.thread_model_selection import thread_model_config
    from ..tooling.delegated_scope import is_delegated_read_only

    try:
        if command.operation == "set":
            from .model_profile_service import execute_model_text_control
            result = execute_model_text_control(base_agent, command, scope)
            if not result.ok:
                return result
            owner_agent = _request_agent_for_scope(base_agent, scope)
            thread_id = str((result.details or {}).get("thread_id") or "")
            extra = effort_probe_lines(owner_agent, thread_id, command) if thread_id else []
            return fast_replace(result, message="\n".join([result.message, *extra])) if extra else result
        if is_delegated_read_only() and command.operation in {"view", "help"}:
            from .model_profile_service import _scoped_model_host

            owner_agent, thread = _scoped_model_host(base_agent, scope)
            config, extra = read_effort_probe_view(owner_agent, thread)
        else:
            owner_agent = _request_agent_for_scope(base_agent, scope)
            thread = _settings_thread(owner_agent, scope)
            extra = effort_probe_lines(owner_agent, thread.thread_id, command)
            try:
                config = thread_model_config(owner_agent, thread.thread_id)
            except Exception:  # 模型尚未配置时仍要能查看当前档位。
                config = None
        hint = [describe_level_choices()] if command.operation == "view" else []
        return ConversationControlResult("effort", True, "\n".join([_render_effort(owner_agent, thread, command, config), *extra, *hint]))
    except Exception as exc:
        if is_delegated_read_only() and command.operation in {"view", "help"} and isinstance(exc, HostAPIError):
            return ConversationControlResult("effort", False, exc.message, error_code=exc.code,
                                             details={"effect_outcome": exc.outcome})
        return ConversationControlResult("effort", False, "当前会话的智能程度设置暂时不可用，请稍后重试。")


# LLM: 只由线程档位、全局默认与当前会话模型的运行配置生成文案（describe_config_reasoning_effect 与发送同一换算）；
#   模型暂不可解析时仍显示用户档位并说明原因；降档必须写出实际发给服务商的值，不把用户八档原样当作已生效。
# 函数用途: 渲染 /effort 的中文回执。
def _render_effort(owner_agent: object, thread: object | None, command: ConversationControlCommand, config: object | None) -> str:
    from ..backends.reasoning_control import LEVEL_LABELS, describe_config_reasoning_effect
    from ..settings.reasoning_effort import THREAD_FIELD, configured_reasoning_level

    own = str(getattr(thread, THREAD_FIELD, "") or "")
    level = own or configured_reasoning_level(getattr(owner_agent, "config", None))
    source = "本会话设置" if own else "全局默认"
    lines = [_EFFORT_USAGE] if command.operation == "help" else []
    lines.append(f"本会话智能程度：{LEVEL_LABELS[level]}（{source}）。")
    if config is None:
        lines.append("当前会话还没有可用的模型；设置会保存，选择模型后生效。")
        return "\n".join(lines)
    lines.append(f"当前模型 {config.model_name}：{describe_config_reasoning_effect(level, config)}")
    return "\n".join(lines)


def _control_scope_binding_fields(scope: GatewayControlScope) -> dict[str, str]:
    return {
        "channel": scope.channel,
        "channel_conversation_id": scope.conversation_id,
        "channel_user_id": scope.user_id,
    }


# LLM: 上下文控制只解析准确认证通道绑定；查询或手动压缩不得顺带创建线程，也不能回落到其他会话。
# 函数用途: 按用户、通道和会话 id 读取当前唯一 thread，找不到就返回空。
def _conversation_thread_for_scope(store: object, scope: GatewayControlScope):
    return store.threads.resolve(**_control_scope_binding_fields(scope))


# LLM: 恢复只更新已有任务投影，绝不登记第二个任务身份。
# 函数用途: 恢复原持续任务在全局任务索引中的 running 状态。
def _resume_task_registry_record(owner_agent: object, task_id: str) -> None:
    try:
        registry = owner_agent.local_store.task_registry
        current = registry.lookup_task(task_id)
        if current is None:
            return
        registry.register_task(
            task_id,
            status="running",
            goal=str(current.get("goal") or ""),
            session_id=str(current.get("session_id") or ""),
            user_id=str(current.get("user_id") or ""),
        )
    except Exception:
        return


# LLM: 持久任务选择优先于临时聊天请求，并且只使用所有者及线程链接。
# 函数用途:先找会话仍活跃的根任务；尚未晋升时才回落 processing 请求。
def _active_control_target(
    base_agent: object,
    paths: GatewayPaths,
    scope: GatewayControlScope,
    *,
    processing: list[_GatewayRequestRecord] | None = None,
) -> _GatewayRequestRecord | None:
    processing = _active_request(paths, scope, processing=processing)
    linked_task_id = _linked_conversation_task_id(processing)
    if linked_task_id:
        durable = _linked_active_task_record(base_agent, processing, scope, linked_task_id)
        if durable is not None:
            return durable
        # The durable task may have crossed to interrupted while its live request
        # is still draining.  Keep controls on that exact request instead of
        # jumping to an unrelated stale task in the same conversation.
        return processing
    return _active_conversation_task(base_agent, scope, ordinary_only=True) or processing


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 按耐久任务编号绑定活动请求，不凭显示名称猜归属。
def _linked_active_task_record(
    base_agent: object,
    processing: _GatewayRequestRecord,
    scope: GatewayControlScope,
    task_id: str,
) -> _GatewayRequestRecord | None:
    """Bind one live request to its exact durable task; cancelled same-id links may repair an unfinished stop."""
    durable = _active_conversation_task(base_agent, scope, task_id=task_id, ordinary_only=True)
    if durable is None:
        if task_id != _record_id(processing):
            return None
        owner = _request_agent_for_scope(base_agent, scope)
        store = owner.conversation_store
        thread = _control_stop_thread(store, scope)
        link = store.tasks.load(task_id)
        if (thread is None or link is None or link.thread_id != thread.thread_id
                or link.status != "cancelled" or getattr(link, "work_kind", "") == "audit"):
            return None
        durable = _GatewayRequestRecord(None, {
            **_scope_request_payload(scope), "id": task_id,
            "conversation_thread_id": thread.thread_id,
            "conversation_task_link_status": link.status,
        }, "task")
    return _GatewayRequestRecord(
        durable.path,
        durable.payload,
        durable.target_kind,
        processing,
    )


# LLM: 请求选择只使用结构化所有者、通道及会话事实，不使用消息正文。
# 函数用途:找到当前会话唯一的 processing 请求；同会话单飞时通常只有一个。
def _active_request(
    paths: GatewayPaths, scope: GatewayControlScope, *, processing: list[_GatewayRequestRecord] | None = None,
) -> _GatewayRequestRecord | None:
    records = [
        record
        for record in (_matching_requests(paths.processing, scope) if processing is None else processing)
        if (not record.payload.get("system_task") and not _request_is_detached(record)
            and _request_accepts_active_input(record))
    ]
    if len(records) != 1:
        # A scope has one active-turn authority. Multiple processing records
        # are a recovery conflict, so ordinary input queues instead of guessing.
        return None
    return records[0]


# LLM: 回合一旦终态关闭，仅存在处理中记录不足以准入；准入必须持有写该阶段所用的同一准确回合锁，再读取结构化阶段。
# 函数用途: 判断 processing 请求是否仍处于允许普通输入插入的开放阶段。
def _request_accepts_active_input(record: _GatewayRequestRecord) -> bool:
    phase = str(record.payload.get("turn_phase") or "open").strip().lower()
    status = str(record.payload.get("status") or "processing").strip().lower()
    control_status = str(record.payload.get("control_status") or "").strip().lower()
    return (
        phase == "open"
        and not bool(record.payload.get("cancel_requested"))
        and control_status != "stopping"
        and status not in {"done", "failed", "cancelled", "stopped"}
    )


def prepare_gateway_control_activity(base_agent, paths, command, scope):
    if command.kind == "steer":
        return _prepare_steer_activity(base_agent, paths, command, scope)
    if command.kind != "compact" or command.operation in {"status", "threshold"}:
        return None, None

    scope = bind_gateway_control_scope_owner(base_agent, scope)
    processing, gap = _indexed_control_processing(paths, scope)
    if gap:
        return None, _unavailable_control_activity(command.kind, gap)
    active = next((row for row in processing if _request_accepts_active_input(row)), None)
    return _PreparedControlActivity(scope, active=active), None


def _prepare_steer_activity(agent, paths, command, scope):
    try:
        receipt = _active_turn_steer_receipt(agent, command, scope)
    except Exception:
        result = ConversationControlResult(
            "steer", False, "补充消息的持久回执暂时无法确认；系统会继续使用同一消息 ID 对账。",
            delivery_status="unknown",
        )
        return _PreparedControlActivity(scope, result=result), None
    if receipt is not None and (not receipt.input_matches or receipt.status in {"consumed", "rejected"}):
        return _PreparedControlActivity(scope, result=_control_result_from_steer_receipt(receipt)), None

    scope = bind_gateway_control_scope_owner(agent, scope)
    target, active = resolve_execution_control(agent, paths, scope)
    if target is not None and active is not None:
        bound = bind_execution_scope(scope, target)
        if receipt is None and bound is None:
            result = _execution_changed_result("steer", _steer_expected_turn_id(scope))
            return _PreparedControlActivity(scope, result=result), None
        return _PreparedControlActivity(bound or scope, active=active, steer_receipt=receipt), None
    if receipt is not None:
        return _PreparedControlActivity(scope, steer_receipt=receipt), None
    if "expected_execution" in scope.metadata:
        result = _execution_changed_result("steer", _steer_expected_turn_id(scope))
        return _PreparedControlActivity(scope, result=result), None
    processing, gap = _indexed_control_processing(paths, scope)
    if gap:
        return None, _unavailable_control_activity("steer", gap)
    return _PreparedControlActivity(scope, active=_active_control_target(agent, paths, scope, processing=processing)), None


def _indexed_control_processing(paths, scope):
    rows, gap = _read_processing_activity(paths, scope)
    return [_GatewayRequestRecord(path, payload) for path, payload in rows if _request_matches_scope(payload, scope)], gap


# 单次控制活动核对最多读取的候选数；超限按覆盖不全处理。
_MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT = 128


def _read_processing_activity(paths, scope):
    """返回原认领快照与覆盖缺口。快照仅用于选择，动作端仍须复核原代次。"""
    shards = active_index.status_scope_shards(scope)
    if not shards or scope.resolved_owner is None:
        return (), "STATUS_ACTIVE_INDEX_SCOPE_UNKEYED"
    try:
        source = directory_generation(paths.processing)
        if source is None:
            return (), ""
    except OSError:
        return (), "STATUS_SPOOL_UNREADABLE"
    # 无法从原件恢复归属的登记项也属于覆盖范围；读失败不能推断当前会话空闲。
    shards = (*shards, "unreadable:", "corrupt:")
    assisted = False
    for _ in range(2):
        view = active_index.read_active_shards(paths.inbox, shards, limit=_MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT)
        if view.gap in active_index.ACTIVE_INDEX_ASSISTABLE_GAPS and not assisted:
            assisted = True
            if view.gap == "STATUS_ACTIVE_INDEX_MISSING" and active_index.active_spool_is_known_empty(paths.inbox):
                return (), ""
            try:
                active_index.reconcile_active_slice(paths.inbox)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                pass
            view = active_index.read_active_shards(paths.inbox, shards, limit=_MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT)
        if view.gap:
            active_index.wake_active_index_after_failure(paths.inbox)
            if view.gap == "STATUS_ACTIVE_INDEX_MISSING" and active_index.active_spool_is_known_empty(paths.inbox):
                return (), ""
            return (), view.gap
        if len(view.names) > _MAX_PROCESSING_ACTIVITY_CANDIDATE_COUNT:
            active_index.wake_active_index_after_failure(paths.inbox)
            return (), "STATUS_ACTIVE_INDEX_SHARD_TRUNCATED"
        records, gap = _read_processing_members(paths, scope.resolved_owner, view.names)
        try:
            current_source = directory_generation(paths.processing)
        except OSError:
            return (), "STATUS_SPOOL_UNREADABLE"
        if current_source is None or current_source[:2] != source[:2]:
            return (), "STATUS_PROCESSING_SOURCE_CHANGED"
        if active_index.read_active_frontiers(paths.inbox, shards) == (view.generation, view.committed):
            return records, gap
    return (), "STATUS_ACTIVE_INDEX_FRONTIER_MOVED"


def _read_processing_members(paths, owner, names):
    records = []
    for name in names:
        try:
            if not projection_key(name).endswith(".json"):
                return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
            path = paths.processing / name
            if projection_file_stamp(path) == "missing":
                continue
            report = read_json_snapshot(path, context="gateway.control.processing_activity", trusted_root=paths.root)
            if report.load_error is not None:
                return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
            payload = report.payload
            if not payload and projection_file_stamp(path) == "missing":
                continue
            frozen_owner = frozen_request_owner(payload)
            if frozen_owner is not None and frozen_owner != owner:
                continue
            attempt = payload.get("execution_attempt_id", "")
            generation = payload.get("lease_epoch", 0)
            if (payload.get("id") != path.stem or payload.get("request_id", path.stem) != path.stem
                    or payload.get("request_identity_error") or type(attempt) is not str
                    or type(generation) is not int or generation < 0):
                return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
            records.append((path, payload))
        except (OSError, ValueError, DataCorruptionError):
            return (), "STATUS_PROCESSING_RECORD_UNREADABLE"
    return tuple(records), ""


def _unavailable_control_activity(command_kind, gap):
    return ConversationControlResult(
        command_kind, False, "暂时无法核实本会话的活动请求，命令尚未执行，请稍后重试。",
        delivery_status="rejected", error_code="GATEWAY_CONTROL_ACTIVITY_UNAVAILABLE",
        details={"effect_outcome": "not_started", "retryable": True, "activity_error_code": gap},
    )


# LLM: 停止及状态选择暴露所有匹配的未关闭回合，让调用方遇恢复冲突时失败关闭，不能把最新时间戳臆造为选择权威。
# 函数用途: 列出本用户会话所有仍开放的精确前台回合，供唯一性检查。
def _live_window_requests(
    paths: GatewayPaths,
    scope: GatewayControlScope,
) -> list[_GatewayRequestRecord]:
    selected = scope.metadata.get("selected_stop_thread_id")
    return [
        record
        for record in _matching_requests(paths.processing, scope)
        if _request_accepts_active_input(record)
        and (not selected or _stop_request_thread_id(record.payload) == selected
             or (not _stop_request_thread_id(record.payload)
                 and scope.metadata.get("unbound_stop_thread_id") == selected))
        and ("target_thread_ids" not in scope.metadata or _stop_request_owner_matches(record.payload, scope))
    ]


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 判断请求是否已转入分离执行，避免把交接当作请求丢失。
def _request_is_detached(record: _GatewayRequestRecord) -> bool:
    if str(record.payload.get("conversation_cancellation_scope") or "") == "detached":
        return True
    system_task = record.payload.get("system_task")
    if not isinstance(system_task, dict):
        return False
    # 旧队列的独立 Audit 请求不能成为普通前台的插话目标。
    if str(system_task.get("kind") or "") == "audit":
        return True
    attributes = system_task.get("attributes")
    return bool(
        isinstance(attributes, dict)
        and str(attributes.get("conversation_cancellation_scope") or "") == "detached"
    )


# LLM: 从规范任务链接解析唯一前台根；显式指定任务时只降级历史缺文件，损坏/权限/活动缺失仍拒绝。
# 函数用途: 按当前用户会话定位可操作的主任务；普通窗口停止也要覆盖 Goal 两轮之间的等待，命名 Audit 保持独立。
def _active_conversation_task(
    base_agent: object,
    scope: GatewayControlScope,
    *,
    task_id: str = "",
    ordinary_only: bool = False,
) -> _GatewayRequestRecord | None:
    """Resolve the latest user-selectable active root task in this exact owner conversation."""
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
        thread = _control_stop_thread(store, scope)
        if thread is None:
            return None
        links, load_errors, execution = _control_conversation_links_snapshot(
            store, thread.thread_id, task_id=task_id,
        )
    except Exception:
        return None
    if load_errors:
        return None
    active = _root_control_links(
        owner_agent,
        _control_active_conversation_links(store, thread.thread_id, links, execution=execution),
    )
    if ordinary_only:
        active = [
            link
            for link in active
            if str(getattr(link, "work_kind", "") or "").strip().lower()
            != "audit"
        ]
    if not active:
        return None
    selected = _select_active_conversation_link(
        active,
        task_id,
        preferred_task_id=str(getattr(thread, "workspace_task_id", "") or ""),
    )
    if selected is None:
        return None
    return _conversation_task_control_record(scope, thread, selected)


def _conversation_task_control_record(scope, thread, selected):
    scope_payload = _scope_request_payload(scope)
    task_id = str(getattr(selected, "task_id", "") or "").strip()
    created_at = float(getattr(selected, "created_at", 0.0) or 0.0)
    payload = {
        **scope_payload,
        "id": task_id,
        "request_id": task_id,
        "goal": str(getattr(selected, "goal", "") or ""),
        "created_at": created_at,
        "lease_started_at": created_at,
        "status": "background",
        "conversation_thread_id": str(getattr(thread, "thread_id", "") or ""),
        "conversation_task_path": str(getattr(selected, "task_path", "") or ""),
        "conversation_task_link_status": str(getattr(selected, "status", "") or ""),
        "conversation_work_kind": str(getattr(selected, "work_kind", "") or ""),
        "conversation_work_name": str(getattr(selected, "work_name", "") or ""),
        "conversation_cancellation_scope": str(
            getattr(selected, "cancellation_scope", "") or "foreground"
        ),
    }
    return _GatewayRequestRecord(None, payload, "task")


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 结合任务投影与耐久执行状态筛选仍可控制的会话任务。
def _control_conversation_links_snapshot(store, thread_id, *, task_id=""):
    """控制只读活动集与准确运行身份；completed交接不依赖历史窗口或全账扫描。"""
    from ..conversation.task_promotion import conversation_thread_execution_state

    links, errors = store.tasks.active_report(thread_id)
    links, errors = list(links), list(errors)
    execution = conversation_thread_execution_state(store, thread_id)
    running = (execution.get("running_task_ids") or []) if execution.get("state_available") is True else []
    known = {str(getattr(link, "task_id", "") or "") for link in links}
    selected = dict.fromkeys([*running, task_id] if task_id else running)
    for identifier in selected:
        if identifier in known:
            continue
        link, error = store.tasks.link_report(thread_id, identifier)
        if error is not None:
            errors.append(error)
        elif link is not None:
            links.append(link)
            known.add(identifier)
        elif identifier in running and store.tasks.contains_task(thread_id, identifier):
            # claim也可属于未晋升的入站回合；仅已知线程成员缺链接才是历史坏账。
            errors.append({"error_type": "FileNotFoundError", "task_id": identifier,
                           "context": "gateway.control.running_task_link"})
    return links, errors, execution


def _control_active_conversation_links(
    store: object,
    thread_id: str,
    links: list[object],
    *,
    execution: dict[str, object] | None = None,
    include_detached: bool = False,
) -> list[object]:
    """Resolve control-active roots from task projection plus durable execution state.

    A task link can cross to ``completed`` just before its background turn consumes
    newly queued guidance.  The exact live claim/progress policy remains the runtime
    authority during that handoff, matching 会话运行时's active-turn semantics.  An
    unreadable execution state never revives a terminal link.
    """
    from ..conversation.task_promotion import (
        conversation_thread_execution_state,
        is_reusable_conversation_workspace,
    )

    if execution is None:
        execution = conversation_thread_execution_state(store, thread_id)
    running_task_ids = execution.get("running_task_ids")
    running_task_ids = (
        {str(item) for item in running_task_ids}
        if isinstance(running_task_ids, list)
        else set()
    )
    execution_available = execution.get("state_available") is True
    candidates: list[object] = []
    for link in links:
        if not is_reusable_conversation_workspace(link):
            continue
        if not include_detached and str(getattr(link, "cancellation_scope", "") or "foreground") == "detached":
            continue
        status = str(getattr(link, "status", "") or "").strip().lower()
        if status == "active":
            candidates.append(link)
            continue
        if status != "completed":
            continue
        task_id = str(getattr(link, "task_id", "") or "")
        if execution_available and task_id in running_task_ids:
            candidates.append(link)
    return candidates


# LLM: 会话 active_task_ids 可能同时包含根任务和子任务投影，不可把每项都当独立根。
# User controls target the root just as 会话运行时 user input targets the current
# root session; child turns are interrupted recursively from that root.
# 函数用途: 从会话活动任务中剔除子代理投影，避免普通 /stop 只停到某一个 child。
def _root_control_links(owner_agent: object, active: list[object]) -> list[object]:
    manager = getattr(owner_agent, "subagents", None)
    loader = getattr(manager, "load", None)
    if not callable(loader):
        return active
    roots: list[object] = []
    for link in active:
        task_id = str(getattr(link, "task_id", "") or "").strip()
        if not task_id:
            continue
        try:
            child = loader(task_id)
        except FileNotFoundError:
            roots.append(link)
            continue
        except (OSError, ValueError):
            continue
        if not str(getattr(child, "parent_id", "") or "").strip():
            roots.append(link)
    return roots


# LLM: 显式任务身份优先，其次是线程的规范固定根；时间戳回退仅供缺少 workspace_task_id 的 v3 前旧记录，
# 自然语言目标及模型摘要不参与选择。
# 函数用途: 选择当前会话应被状态、插入或停止控制的唯一根任务。
def _select_active_conversation_link(
    active: list[object],
    task_id: str,
    *,
    preferred_task_id: str = "",
):
    selected_id = str(task_id or "").strip()
    if selected_id:
        return next(
            (
                link
                for link in active
                if str(getattr(link, "task_id", "") or "").strip() == selected_id
            ),
            None,
        )
    preferred_id = str(preferred_task_id or "").strip()
    if preferred_id:
        preferred = next(
            (
                link
                for link in active
                if str(getattr(link, "task_id", "") or "").strip() == preferred_id
            ),
            None,
        )
        if preferred is not None:
            return preferred
    return max(
        active,
        key=lambda link: (
            float(getattr(link, "created_at", 0.0) or 0.0),
            str(getattr(link, "task_id", "") or ""),
        ),
    )


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 从已校验关联中取得规范会话任务编号。
def _linked_conversation_task_id(record: _GatewayRequestRecord | None) -> str:
    if record is None:
        return ""
    runtime = record.payload.get("conversation_runtime")
    if not isinstance(runtime, dict):
        return ""
    return str(runtime.get("task_id") or "").strip()


def _stop_spool_stamps(folders):
    stamps = []
    for folder in folders:
        try:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode):
                return None
            stamps.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))
        except FileNotFoundError:
            stamps.append(None)
        except OSError:
            return None
    return tuple(stamps)


class _StopSpoolInventory(NamedTuple):
    names: dict[str, Path]
    covered: bool
    stable: bool
    moving_names: frozenset[str]


def _stop_spool_inventory(folders, limit, *, require_same_directories=False, confirm_stable=False, deadline=None):
    """名称只从两份热目录取一页；连同非 JSON 目录项也受枚举预算约束。"""
    names, complete = {}, True
    initial = before = _stop_spool_stamps(folders)
    first_names = None
    changed_folders = set()
    moving_names = frozenset()
    for _ in range(2 if confirm_stable else 1):
        folder_names = [] if confirm_stable else None
        for folder in folders:
            if folder_names is not None:
                folder_names.append(set())
            try:
                with os.scandir(folder) as entries:
                    for index, entry in enumerate(entries):
                        if index >= limit:
                            complete = False
                            break
                        if entry.name.endswith(".json"):
                            names.setdefault(entry.name, folder / entry.name)
                            if folder_names is not None:
                                folder_names[-1].add(entry.name)
            except FileNotFoundError:
                pass
            except OSError:
                complete = False
        after = _stop_spool_stamps(folders)
        if require_same_directories:
            complete = complete and initial is not None and after is not None and all(
                left is not None and right is not None and left[:2] == right[:2]
                for left, right in zip(initial, after, strict=True)
            )
        stable = before is not None and before == after
        if folder_names is not None and complete and before is not None and after is not None:
            changed_folders.update(i for i, (left, right) in enumerate(zip(before, after, strict=True)) if left != right)
            if first_names is not None and not stable:
                changes = [left ^ right for left, right in zip(first_names, folder_names, strict=True)]
                if changed_folders and all(changes[i] for i in changed_folders):
                    moving_names = frozenset().union(*changes)
            first_names = folder_names
        if stable or not complete or deadline is None or time.monotonic() >= deadline:
            break
        # 两次清点保留所见名字的并集；第二次不能换目录，也不能补选原目标。
        before = after
    return _StopSpoolInventory(names, complete, stable, moving_names)


def _stop_queue_original(paths, path, scope):
    from .input_delivery_service import read_gateway_input_receipt
    from .recovery import _same_gateway_request_identity
    from .response_renderer import read_gateway_terminal_envelope_report
    from .stop_convergence import _request_generation_matches

    def read_record(source):
        report = read_json_snapshot(source, context="gateway.control.request.read", trusted_root=paths.root)
        return report.payload if not report.load_error and report.payload.get("id") == source.stem else None

    payload = read_record(path)
    if payload is not None:
        matched = _stop_queue_scope_matches(payload, scope)
        if matched is not None:
            return _GatewayRequestRecord(path, payload) if matched else None, True

    # 按规范 ID 点读原入站回执。只用经校验的归属排除他人，不准用副本取消读坏的原件。
    receipt = read_gateway_input_receipt(paths, path.stem, snapshot_only=True)
    if receipt is None:
        return None, False
    original = receipt.prepared_request
    scope_match = _stop_queue_scope_matches(original, scope)
    if scope_match is not True:
        return None, scope_match is False
    if _spool_folder_absent(path) is not True:
        return None, False

    # 首次入队与首次领取可共用同一原输入。曾重领的请求不能用入站回执替代执行代次。
    def same_original(row):
        return (_same_gateway_request_identity(original, row, request_id=path.stem) and
                _request_generation_matches({path.stem: ["", 0, "", ""]}, path.stem, row))

    other = (paths.processing if path.parent == paths.inbox else paths.inbox) / path.name
    moved = read_record(other)
    if moved is not None:
        return (_GatewayRequestRecord(other, moved), True) if same_original(moved) else (None, False)
    if _spool_folder_absent(other) is not True:
        return None, False
    terminal = read_gateway_terminal_envelope_report(paths.terminal / path.name, request_id=path.stem, include_sealed=True)
    settled = not terminal.load_error and not terminal.durability_pending and same_original(terminal.payload)
    return None, settled


def _stop_queue_report(paths, scope, limit, *, deadline=None):
    from .recovery_pending_index import projection_key
    from .request_active_index import read_active_shards, wake_active_index_after_failure

    folders = (paths.inbox, paths.processing)
    shards = _stop_queue_shards(scope)
    index = (read_active_shards(paths.inbox, shards, limit=limit, include_pending=True, include_cold=True,
                                stop_deadline=deadline) if shards else None)
    cold = index is not None and index.gap == "STATUS_ACTIVE_INDEX_REBUILDING" and bool(index.generation)
    warm = index is not None and not index.gap
    pending_coverage = None
    witnessed = set()
    source_peers = ()
    if index is not None and (not index.gap or cold):
        complete = len(index.names) <= limit
        spool, source_readable = {}, True
        if cold:
            inventory = _stop_spool_inventory(
                folders, limit, require_same_directories=True, confirm_stable=index.needs_stable_spool, deadline=deadline)
            spool = inventory.names
            witnessed = set(index.names).union(spool)
            within_budget = deadline is None or time.monotonic() < deadline
            if (index.needs_stable_spool and not inventory.stable and inventory.moving_names
                    and inventory.covered and within_budget and len(witnessed) <= limit):
                source_peers = _cold_stop_source_peers(paths, scope, shards, index, inventory, limit, deadline)
            source_readable = inventory.covered and (not index.needs_stable_spool or (
                (inventory.stable or bool(source_peers)) and (deadline is None or time.monotonic() < deadline)))
            complete = complete and source_readable and len(witnessed) <= limit
        names = {}
        for name in index.names[:limit]:
            try:
                projection_key(name)
            except ValueError:
                complete = False
                continue
            if not name.endswith(".json"):
                complete = False
                continue
            if name in spool:
                names[name] = spool[name]
            elif source_readable:
                # 冷目录未核实不能点读未见的旧成员。可枚举时才追查已移动原件的原代终态。
                pending = paths.inbox / name
                names[name] = paths.processing / name if _spool_folder_absent(pending) is True else pending
    else:
        inventory = _stop_spool_inventory(folders, limit)
        names = inventory.names
        # 没有原索引水位时，后来的队列子集不能证明首扫时没跨目录漏掉原目标。
        complete = inventory.covered and inventory.stable
    records, unverified_names = [], []
    for path in names.values():
        try:
            record, certain = _stop_queue_original(paths, path, scope)
            if (cold and _spool_folder_absent(paths.processing / path.name) is not True
                    and _spool_folder_absent(paths.inbox / path.name) is not True
                    and _spool_folder_absent(paths.processing / path.name) is not True):
                # 两份同名原件不能互相签发代次。顺序复读避免把正常重排当作同时存在。
                record, certain = None, _stop_peer_exclusion(paths, path.name, scope) is True
        except BlockingIOError:
            # 有原快照时才可补验这份回执的归属。补验只排除他人，不能加入取消候选。
            certain, record = warm, None
            if warm:
                unverified_names.append(path.name)
        except (OSError, ValueError, DataCorruptionError):
            certain, record = False, None
        if record is not None:
            records.append(record)
        complete = complete and certain
    if cold and complete:
        if all(_stop_peer_exclusion(paths, name, scope) is True for name in spool.keys() - names.keys()):
            # 原已受理成员和写前意图均在第一次索引读中冻结。冷扫后来发现的名字只证明不属本范围，绝不成为停止目标。
            pending_coverage = {"generation": index.generation, "frontiers": list(index.committed),
                                "names": sorted(witnessed), "cold": True}
            if source_peers:
                pending_coverage["source_peers"] = list(source_peers)
            wake_active_index_after_failure(paths.inbox)
        else:
            complete = False
    elif complete and warm:
        witness = {"generation": index.generation, "frontiers": list(index.committed), "names": sorted(names)}
        if unverified_names:
            witness["unverified_names"] = sorted(unverified_names)
            pending_coverage = witness
        else:
            verified = verify_frozen_stop_queue_coverage(paths, scope, witness, limit)
            if verified is None:
                pending_coverage = witness
            else:
                complete = verified
    return records, complete, pending_coverage


def _cold_stop_source_peers(paths, scope, shards, original, source, limit, deadline):
    from .request_active_index import active_request_shard, read_active_shards

    initial_names = frozenset(original.names)
    if not initial_names.intersection(source.names):
        return ()
    current = read_active_shards(paths.inbox, shards, limit=limit, include_pending=True, include_cold=True,
                                 stop_deadline=deadline)
    if (current.gap not in {"", "STATUS_ACTIVE_INDEX_REBUILDING"}
            or current.generation != original.generation or len(current.names) > limit):
        return ()
    current_names = frozenset(current.names)
    added = current_names - initial_names
    if not added <= source.names.keys() or not source.names.keys() <= initial_names | current_names:
        return ()
    peers = source.moving_names | added
    admissions = Counter()
    for name in peers:
        try:
            receipt = _stop_peer_input(paths, name, scope)
        except (OSError, ValueError, DataCorruptionError):
            return ()
        if receipt is None:
            return ()
        if name in added:
            # 首次 native 入队推进一次写前登记和一次新成员确认；同一名字的首次领取不推进该水位。
            admissions[active_request_shard(receipt.prepared_request)] += 2
    expected = tuple(frontier + admissions[shard] for shard, frontier in zip(shards, original.committed, strict=True))
    return tuple(sorted(peers)) if current.committed == expected else ()


def _stop_peer_input(paths, name, scope):
    from .input_delivery_service import read_gateway_input_receipt
    from .recovery_pending_index import projection_key

    if projection_key(name).endswith(".json"):
        receipt = read_gateway_input_receipt(paths, Path(name).stem, snapshot_only=True)
        if receipt is not None and _stop_queue_scope_matches(receipt.prepared_request, scope) is False:
            return receipt
    return None


def _stop_peer_exclusion(paths, name, scope):
    try:
        return _stop_peer_input(paths, name, scope) is not None
    except BlockingIOError:
        return None
    except (OSError, ValueError, DataCorruptionError):
        return False


def _stop_queue_shards(scope):
    from .request_active_index import status_scope_shards

    shards = status_scope_shards(scope) if scope.resolved_owner is not None else None
    # 分片缺行只在已证覆盖下有意义。旧正文和归属不明的坏原件都必须包含。
    return (*shards, "unreadable:", "corrupt:") if shards else None


def verify_frozen_stop_queue_coverage(paths, scope, witness, limit):
    from .request_active_index import read_active_frontiers

    shards = _stop_queue_shards(scope)
    if shards is None or len(shards) != len(witness["frontiers"]):
        return False
    unverified_names = witness.get("unverified_names", ())
    for name in (*unverified_names, *witness.get("source_peers", ())):
        excluded = _stop_peer_exclusion(paths, name, scope)
        if excluded is not True:
            return excluded
    current = read_active_frontiers(paths.inbox, shards)
    if current is None and unverified_names:
        return None
    cold = witness.get("cold") is True
    if not cold and current == (witness["generation"], tuple(witness["frontiers"])):
        return True
    if current is not None and current[0] != witness["generation"]:
        return False
    return _stop_queue_members_covered(paths, scope, shards, witness["names"], limit,
                                       generation=witness["generation"], cold=cold)


def _stop_queue_members_covered(paths, scope, shards, original_names, limit, *, generation, cold=False):
    from .recovery_pending_index import projection_key
    from .request_active_index import read_active_shards, wake_active_index_after_failure

    original_names = frozenset(original_names)
    current = read_active_shards(paths.inbox, shards, limit=limit, include_pending=True)
    if current.gap in {"STATUS_ACTIVE_INDEX_REBUILDING", "STATUS_ACTIVE_INDEX_FRONTIER_GAP"}:
        # 重启重建与暂未结算的写前登记不撤销原冻结范围；仍须等原代恢复覆盖。
        if cold:
            wake_active_index_after_failure(paths.inbox)
        return None
    if current.gap == "STATUS_ACTIVE_INDEX_UNREADABLE":
        if cold:
            # 冷证据只有同一索引代次实际核完启动库存后才能确认。
            return None
        # 连接槽忙时由一次受限的原目录快照复核，不能根据过期索引判空。
        inventory = _stop_spool_inventory((paths.inbox, paths.processing), limit)
        if not inventory.covered:
            return False
        if not inventory.stable:
            return None
        records = ((name, path) for name, path in inventory.names.items() if name not in original_names)
    else:
        if current.gap or current.generation != generation or len(current.names) > limit:
            return False
        records = ((name, paths.inbox / name) for name in current.names if name not in original_names)
    for name, path in records:
        try:
            projection_key(name)
            if not name.endswith(".json"):
                return False
            if cold:
                excluded = _stop_peer_exclusion(paths, name, scope)
                if excluded is not True:
                    return excluded
                continue
            if path.parent == paths.inbox and _spool_folder_absent(path) is True:
                path = paths.processing / name
            record, certain = _stop_queue_original(paths, path, scope)
        except BlockingIOError:
            # 已冻结原成员，只把新见名字的归属留给同一份清单复核。
            return None
        except (OSError, ValueError, DataCorruptionError):
            return False
        if not certain or record is not None:
            return False
    return True


# LLM: 损坏请求记录不能证明归属，必须按失败关闭原则排除。
# 函数用途:读取目录中属于当前用户会话的请求记录。
def _matching_requests(folder: Path, scope: GatewayControlScope) -> list[_GatewayRequestRecord]:
    from .recovery_pending_index import projection_key

    records: list[_GatewayRequestRecord] = []
    frozen = allowed_stop_request_ids()
    if frozen is None:
        try:
            paths = list(folder.glob("*.json"))
        except OSError:
            return records
    else:
        paths = []
        for request_id in sorted(frozen):
            try:
                leaf = projection_key(request_id)
            except ValueError:
                note_stop_acted_partial()
                continue
            paths.append(folder / f"{leaf}.json")
    for path in paths:
        if frozen is not None and _spool_folder_absent(path) is True:
            continue
        report = (
            read_json_snapshot(path, context="gateway.control.request.read", trusted_root=folder)
            if frozen is not None
            else read_json_file_report(path, context="gateway.control.request.read")
        )
        if report.load_error is not None or not report.payload:
            continue
        payload = dict(report.payload)
        if frozen is not None and (payload.get("id") != path.stem or not stop_request_generation_allowed(path.stem, payload)):
            continue
        if _request_matches_scope(payload, scope):
            records.append(_GatewayRequestRecord(path, payload))
    return records


# LLM: 即使管理员也按会话作用域选择，除非调用方明确省略用户事实。
# 函数用途:比较请求里的结构化渠道、会话和用户身份。
def _request_scope_parts(payload):
    conversation = payload.get("conversation")
    conversation = conversation if isinstance(conversation, dict) else {}
    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    request_channel = str(conversation.get("channel") or metadata.get("channel") or "").strip()
    request_conversation = str(conversation.get("channel_conversation_id") or "").strip()
    request_user = str(
        payload.get("user_id")
        or conversation.get("canonical_user_id")
        or conversation.get("channel_user_id")
        or metadata.get("user_id")
        or ""
    ).strip()
    return request_channel, request_conversation, request_user


def _stop_queue_scope_matches(payload, scope):
    from .request_owner_binding import frozen_request_owner

    try:
        owner = frozen_request_owner(payload)
    except DataCorruptionError:
        return None
    if owner is not None and owner != scope.resolved_owner:
        return None if scope.resolved_owner is None else False
    expected = (scope.channel, scope.conversation_id, scope.user_id)
    pairs = tuple(zip(expected, _request_scope_parts(payload)))
    if any(want and actual and want != actual for want, actual in pairs):
        return False
    if any(want and not actual for want, actual in pairs):
        return None
    return bool(scope.conversation_id or (scope.all_user_access and scope.user_id))


def _request_matches_scope(payload: dict[str, object], scope: GatewayControlScope) -> bool:
    request_channel, request_conversation, request_user = _request_scope_parts(payload)
    if scope.channel and request_channel != scope.channel:
        return False
    if scope.conversation_id and request_conversation != scope.conversation_id:
        return False
    if scope.user_id and request_user != scope.user_id:
        return False
    return bool(scope.conversation_id or (scope.all_user_access and scope.user_id))


# LLM: 按T→M→task→claim复核原执行绑定；普通input再try原input T至append末提交，queued/busy结果直接返回；首次解析owner不热改属。
# 函数用途:把用户补充写入当前 owner 的当前任务引导收件箱。
def _steer_active_request(
    base_agent: object,
    paths: GatewayPaths,
    active: _GatewayRequestRecord,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    *, prepared_request: dict | None = None,
) -> ConversationControlResult:
    request_id = _record_id(active)
    target_type = "task" if active.target_kind == "task" else "request"
    turn_id = _active_turn_request_id(active)
    decision = _control_command_decision(paths, scope, "steer", turn_id, agent=base_agent)
    try:
        with gateway_turn_transition(paths, turn_id):
            if not _control_decision_current(decision):
                return _execution_changed_result("steer", turn_id)
            expected_turn_id = _steer_expected_turn_id(scope)
            if expected_turn_id and expected_turn_id != turn_id:
                return ConversationControlResult(
                    "steer",
                    False,
                    "目标回合已经结束或已切换，补充消息未进入其他任务。",
                    request_id=turn_id,
                    delivery_status="rejected",
                )
            linked_state = (
                _linked_request_target_state(active.linked_request, request_id)
                if target_type == "task" and active.linked_request is not None
                else ""
            )
            live_record = (
                active.linked_request
                if target_type == "task" and linked_state == "current"
                else active
                if target_type == "request"
                else None
            )
            fresh_payload = None
            if live_record is not None:
                fresh_payload = _load_open_exact_turn(paths, live_record, scope, turn_id)
                if fresh_payload is None:
                    return ConversationControlResult(
                        "steer",
                        False,
                        "当前任务刚刚结束或正在停止，补充要求未应用到下一任务。",
                        request_id=turn_id,
                        delivery_status="rejected",
                    )
                if target_type == "request":
                    active = _GatewayRequestRecord(
                        live_record.path,
                        fresh_payload,
                        live_record.target_kind,
                        live_record.linked_request,
                    )
            scope = bind_gateway_control_scope_owner(base_agent, scope)
            owner_agent = _request_agent_for_scope(base_agent, scope)
            store = owner_agent.conversation_store
            thread_id = _control_thread_id(store, active, scope)
            if not thread_id:
                raise ValueError("conversation thread is unavailable")
            from .control_guidance_payload import validate_guidance_media

            validate_guidance_media(owner_agent, scope, thread_id)
            with store.guidance.ledger.turn_guard(turn_id):
                if target_type == "task":
                    with store.tasks.transition_guard(request_id), execution_scope_guard(paths, store, scope) as matches:
                        if not matches:
                            return _execution_changed_result("steer", turn_id)
                        if not _durable_task_is_current(owner_agent, active):
                            return ConversationControlResult(
                                "steer",
                                False,
                                "当前任务刚刚结束或已切换，补充要求未应用到下一任务。",
                                request_id=request_id,
                                delivery_status="rejected",
                            )
                        entry = _append_control_guidance(
                            store,
                            target_type,
                            request_id,
                            command,
                            scope,
                            thread_id,
                            turn_id,
                            source_request=fresh_payload, prepared_request=prepared_request,
                        )
                        if isinstance(entry, ConversationControlResult):
                            return entry
                        if not _durable_task_is_current(owner_agent, active):
                            winner = _mark_control_guidance_result(store, entry, "rejected")
                            return _control_result_for_guidance_winner(winner, request_id)
                else:
                    with execution_scope_guard(paths, store, scope) as matches:
                        if not matches:
                            return _execution_changed_result("steer", turn_id)
                        entry = _append_control_guidance(
                            store, target_type, request_id, command, scope, thread_id, turn_id,
                            source_request=fresh_payload, prepared_request=prepared_request,
                        )
                        if isinstance(entry, ConversationControlResult):
                            return entry
    except Exception:
        return ConversationControlResult(
            "steer",
            False,
            "当前任务的补充通道状态暂时无法确认；系统会继续使用同一消息 ID 对账。",
            request_id=turn_id,
            delivery_status="unknown",
        )
    if target_type == "task" and (
        active.linked_request is None
        or _linked_request_target_state(active.linked_request, request_id) == "retired"
    ):
        _wake_for_task_guidance(owner_agent, active, entry.guidance_id, scope)
    if target_type == "request":
        from .request_event_hub import publish_request_wake

        publish_request_wake(paths, turn_id, "input")
    return ConversationControlResult(
        "steer",
        True,
        "补充消息已进入精确回合的待认领队列，正在等待下一个模型安全点确认。",
        request_id=turn_id,
        delivery_status="unknown",
        guidance_dedupe_key=str(entry.metadata.get("dedupe_key") or ""),
    )


# LLM: 租约回收把同一回合重排回 inbox 时没有活动执行者；只认同认证会话、精确回合号且带恢复标记的排队记录，
#   沿原取消事务标记，worker 认领时按原取消路径收成 cancelled，不重跑目标；另按用户快照里的原 claim 名中断残留旧执行。
# 函数用途: 停止一个已被重排、尚未重新认领的精确回合；不匹配时返回空交给原拒绝。
def _stop_requeued_exact_turn(
    paths: GatewayPaths, scope: GatewayControlScope, *, conversation_store=None,
) -> ConversationControlResult | None:
    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    turn_id = _steer_expected_turn_id(scope) or (expected.turn_id if expected is not None else "")
    if expected is None or expected.kind != "request" or not turn_id or expected.turn_id != turn_id:
        return None
    exact = fast_replace(scope, metadata={**scope.metadata, "include_unbound_stop_turns": True,
                                     "pending_stop_exact_requeue": True})
    if not _stop_queued_turns(paths, exact, (expected.thread_id,), conversation_store=conversation_store):
        return None
    return ConversationControlResult("stop", True, "已停止当前会话正在执行的内容。", request_id=turn_id)


# LLM: 过期控制只返回明确拒绝，不改写为当前目标、不猜下一轮。
# 函数用途: 告知客户端原执行已经切换，保留用户发出操作时的目标编号。
def _execution_changed_result(kind: str, turn_id: str) -> ConversationControlResult:
    return ConversationControlResult(
        kind, False, "目标执行已结束或切换，本次操作未应用到其他回合。",
        request_id=turn_id, delivery_status="rejected", error_code="EXECUTION_TARGET_CHANGED",
    )


# LLM: 准入必须持有准确回合锁重读选中的处理中记录；预选过期、所有者漂移、停止、关闭及预期回合切换均在追加前拒绝。
# 函数用途: 在插入补充消息前重新确认同一个请求仍开放且仍属于当前用户会话。
def _load_open_exact_turn(
    paths: GatewayPaths,
    record: _GatewayRequestRecord,
    scope: GatewayControlScope,
    expected_turn_id: str,
) -> dict[str, object] | None:
    try:
        if gateway_terminal_exists(paths, f"{expected_turn_id}.json"):
            return None
    except DataCorruptionError:
        # 终态未知按原回合不可用返回，不能向旧执行重新投递输入。
        return None
    if record.path is None or not record.path.exists():
        return None
    report = read_json_file_report(record.path, context="gateway.control.exact_turn.read")
    if report.load_error is not None or not report.payload:
        return None
    payload = dict(report.payload)
    request_id = str(payload.get("id") or record.path.stem).strip()
    if request_id != str(expected_turn_id or "").strip():
        return None
    if any(payload.get(key, default) != record.payload.get(key, default) for key, default in (
        ("execution_attempt_id", ""), ("lease_epoch", 0),
    )):
        return None
    owner = frozen_request_owner(payload)
    if owner != frozen_request_owner(record.payload) or (
        owner is not None and scope.resolved_owner is not None and owner != scope.resolved_owner
    ):
        return None
    fresh = _GatewayRequestRecord(record.path, payload)
    if not _request_matches_scope(payload, scope) or not _request_accepts_active_input(fresh):
        return None
    return payload


# 函数用途: 把补充正文、准确目标及原宿主归属写入同一guidance，供后续收口恢复使用。
def _append_control_guidance(
    store: object,
    target_type: str,
    request_id: str,
    command: ConversationControlCommand,
    scope: GatewayControlScope,
    thread_id: str,
    turn_id: str,
    *,
    source_request: dict | None = None,
    prepared_request: dict | None = None,
):
    from .control_guidance_payload import control_guidance_payload

    if prepared_request is not None and "workspace" in prepared_request:
        from .workspace_scope import active_input_workspace_matches

        # 原 turn/task/claim 锁仍在，后台的目录身份出自相同 claim 的执行发布。
        target = scope.metadata["expected_execution"]
        if target["kind"] == "task":
            claim = store.claims.load(thread_id)
            authority = (claim or {}).get("workspace_ref")
        else:
            authority = target["runtime_authority"].get("workspace_ref")
        if not active_input_workspace_matches(prepared_request, authority):
            return _execution_changed_result("steer", turn_id)

    channel_message_id = _steer_channel_message_id(scope)
    payload = control_guidance_payload(target_type, request_id, command, scope, thread_id, turn_id)
    if source_request is not None and not payload["metadata"]["gateway_input_request_id"]:
        attempt_id = source_request.get("execution_attempt_id")
        lease_epoch = source_request.get("lease_epoch")
        if isinstance(attempt_id, str) and attempt_id and type(lease_epoch) is int and lease_epoch > 0:
            payload["metadata"]["steer_closeout_source"] = {
                "request_id": turn_id,
                "execution_attempt_id": attempt_id,
                "lease_epoch": lease_epoch,
            }
    if channel_message_id:
        return store.guidance.append_once(
            payload,
            dedupe_key=active_turn_guidance_dedupe_key(scope),
        )
    return store.guidance.append(payload)


# LLM: 插话持久操作经 guidance 领域组件； The Gateway writes a terminal receipt before returning or retiring the guidance row.
# Missing dedupe metadata denotes an internal non-idempotent caller; rejection must still retire its
# legacy queue row so a later task cannot consume input that lost the exact-task race.
# 函数用途: 将已写入的补充消息回执确定为接收或拒绝。
def _mark_control_guidance_result(store: object, entry: GuidanceEntry, status: str):
    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    dedupe_key = str(metadata.get("dedupe_key") or "").strip()
    if dedupe_key:
        return store.guidance.mark_status(dedupe_key, status)
    if status == "rejected":
        store.guidance.ledger.mark_delivered([entry.guidance_id])
    return None


# LLM: 并发运行时认领可能先于拒绝落库；调用方必须投影返回的持久胜者，不得假定自己请求的转换已成功。
# 函数用途: 把补充消息状态竞争的真实结果转换成控制响应。
def _control_result_for_guidance_winner(winner: object, request_id: str) -> ConversationControlResult:
    status = str(getattr(winner, "status", "rejected") or "rejected")
    dedupe_key = str(getattr(winner, "dedupe_key", "") or "")
    if status == "consumed":
        return ConversationControlResult(
            "steer",
            True,
            "该补充消息已由当前回合接收。",
            request_id=request_id,
            delivery_status="accepted",
            guidance_dedupe_key=dedupe_key,
        )
    if status in {"reserved", "submitted"}:
        return ConversationControlResult(
            "steer",
            True,
            "补充消息可能已经进入模型请求，当前只能继续按同一消息 ID 对账。",
            request_id=request_id,
            delivery_status="unknown",
            guidance_dedupe_key=dedupe_key,
        )
    return ConversationControlResult(
        "steer",
        False,
        "目标回合已结束或切换，补充消息未进入其他任务。",
        request_id=request_id,
        delivery_status="rejected",
        guidance_dedupe_key=dedupe_key,
    )


# LLM: 按 T→M→task 核对回执原目标生命周期；task 不能借同名运输请求的终态收口，缺失或损坏保持 unknown。
# 函数用途: 对账原 request/task 邮箱，只在精确目标已终态时拒绝尚未认领的记录。
def _reconcile_existing_steer_receipt(
    paths: GatewayPaths,
    scope: GatewayControlScope,
    receipt: _SteerReceiptState,
    expected_turn_id: str,
) -> ConversationControlResult:
    turn_id = str(expected_turn_id or "").strip()
    if not turn_id:
        return _unknown_existing_steer_result(receipt, "")
    decision = _control_command_decision(paths, scope, "steer", turn_id)
    with gateway_turn_transition(paths, turn_id):
        if not _control_decision_current(decision):
            return _unknown_existing_steer_result(receipt, turn_id)
        with receipt.store.guidance.ledger.turn_guard(turn_id), ExitStack() as guards:
            if receipt.entry.target_type == "task":
                from .input_delivery_service import _input_target_lifecycle

                guards.enter_context(receipt.store.tasks.transition_guard(receipt.entry.target_id))
                lifecycle = _input_target_lifecycle(
                    paths, receipt.store, receipt.entry.target_id, target_type="task",
                )
            else:
                lifecycle = _exact_gateway_turn_lifecycle_locked(paths, scope, turn_id)
            if lifecycle != "terminal":
                return _unknown_existing_steer_result(receipt, turn_id)
            winner = receipt.store.guidance.mark_status(
                receipt.dedupe_key,
                "rejected",
            )
    return _control_result_from_steer_receipt(
        _SteerReceiptState(
            store=receipt.store,
            dedupe_key=receipt.dedupe_key,
            status=winner.status,
            entry=winner.entry,
        )
    )


# LLM: 此读取只在持有准确Gateway回合转换锁时运行；规范终态或已关闭热记录可证明终态，开放处理记录及有效收件箱事实仍是活动或可恢复状态。
# 缺失、所有者不符或JSON损坏只能判 UNKNOWN，不能猜测已终止。
# 函数用途: 在精确回合锁内判定活动、待恢复、终态或证据不足。
def _exact_gateway_turn_lifecycle_locked(
    paths: GatewayPaths,
    scope: GatewayControlScope,
    turn_id: str,
) -> str:
    terminal_path = paths.terminal / f"{turn_id}.json"
    try:
        terminal_exists = gateway_terminal_exists(paths, terminal_path.name)
    except DataCorruptionError:
        # 终态未知沿原 unknown 回执路径保留精确目标，不重新投递。
        return "unknown"
    if terminal_exists:
        return _validated_exact_turn_file_state(terminal_path, scope, turn_id, "terminal")
    processing_path = paths.processing / f"{turn_id}.json"
    if processing_path.is_file():
        report = read_json_file_report(
            processing_path,
            context="gateway.control.receipt_processing.read",
        )
        if report.load_error is not None or not report.payload:
            return "unknown"
        record = _GatewayRequestRecord(processing_path, dict(report.payload))
        if _record_id(record) != turn_id or not _request_matches_scope(record.payload, scope):
            return "unknown"
        return "active" if _request_accepts_active_input(record) else "terminal"
    inbox_path = paths.inbox / f"{turn_id}.json"
    if inbox_path.is_file():
        return _validated_exact_turn_file_state(inbox_path, scope, turn_id, "recoverable")
    for folder in (paths.done, paths.failed):
        archive_path = folder / f"{turn_id}.json"
        if archive_path.is_file():
            return _validated_exact_turn_file_state(archive_path, scope, turn_id, "terminal")
    return "unknown"


# LLM: 准确生命周期文件必须可读、标识被请求回合且保持同一认证作用域，才可驱动回执状态。
# 函数用途: 校验一个精确请求文件，并在身份一致时返回指定生命周期。
def _validated_exact_turn_file_state(
    path: Path,
    scope: GatewayControlScope,
    turn_id: str,
    state: str,
) -> str:
    report = read_json_file_report(path, context="gateway.control.receipt_lifecycle.read")
    if report.load_error is not None or not report.payload:
        return "unknown"
    record = _GatewayRequestRecord(path, dict(report.payload))
    if _record_id(record) != turn_id or not _request_matches_scope(record.payload, scope):
        return "unknown"
    return state


# LLM: UNKNOWN 保留原准确目标和去重键，使HTTP及TUI可重查同一回执，不重路由到后来的活动回合。
# 函数用途: 构造已有补充消息仍待精确回合证据的统一响应。
def _unknown_existing_steer_result(
    receipt: _SteerReceiptState,
    request_id: str,
) -> ConversationControlResult:
    return ConversationControlResult(
        "steer",
        False,
        "补充消息仍在按首次绑定的精确回合确认；请使用同一消息 ID 继续对账。",
        request_id=request_id,
        delivery_status="unknown",
        guidance_dedupe_key=receipt.dedupe_key,
    )


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 从控制范围中解析当前线程，避免跨会话误选目标。
def _control_thread_id(
    store: object,
    active: _GatewayRequestRecord,
    scope: GatewayControlScope,
) -> str:
    direct = str(active.payload.get("conversation_thread_id") or "").strip()
    if direct:
        return direct
    runtime = active.payload.get("conversation_runtime")
    if isinstance(runtime, dict):
        direct = str(runtime.get("thread_id") or "").strip()
        if direct:
            return direct
    thread = store.threads.resolve(**_control_scope_binding_fields(scope))
    if thread is None:
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": scope.user_id,
                **_control_scope_binding_fields(scope),
                "title": "当前会话",
            }
        )
    return str(getattr(thread, "thread_id", "") or "").strip()


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 耐久写入后重核目标仍为当前任务，防止并发切换把引导给错回合。
def _durable_task_is_current(owner_agent: object, active: _GatewayRequestRecord) -> bool:
    """会话运行时 expected-turn check: the selected task must still be current.

    The initial lookup and durable append cannot share one filesystem lock.  Re-resolve
    the latest user-selectable active root after the append; if another task became
    current, retire this steer instead of applying it to either task.
    """
    task_id = _record_id(active)
    if active.linked_request is not None:
        linked_state = _linked_request_target_state(active.linked_request, task_id)
        if linked_state == "current":
            return True
        if linked_state != "retired":
            return False
        # The foreground request file is atomically moved to done before the
        # durable continuation owns the next turn.  Keep the same TaskRun
        # steerable through that handoff, while the active-link check below
        # still rejects a real task switch.
    thread_id = str(active.payload.get("conversation_thread_id") or "").strip()
    try:
        links, load_errors, execution = _control_conversation_links_snapshot(
            owner_agent.conversation_store, thread_id, task_id=task_id,
        )
    except Exception:
        return False
    if load_errors:
        return False
    candidates = _control_active_conversation_links(
        owner_agent.conversation_store,
        thread_id,
        links,
        execution=execution,
    )
    if not candidates:
        return False
    current = max(
        candidates,
        key=lambda link: (
            float(getattr(link, "created_at", 0.0) or 0.0),
            str(getattr(link, "task_id", "") or ""),
        ),
    )
    return str(getattr(current, "task_id", "") or "").strip() == task_id


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 区分活动前台请求、正常交接和损坏状态，不把未知当终态。
def _linked_request_target_state(linked: _GatewayRequestRecord, task_id: str) -> str:
    """Classify a claimed foreground turn without conflating handoff with corruption."""
    if linked.path is None:
        return "unavailable"
    if not linked.path.exists():
        return "retired"
    report = read_json_file_report(linked.path, context="gateway.control.linked_request.read")
    if report.load_error is not None or not report.payload:
        return "retired" if not linked.path.exists() else "unavailable"
    current = _GatewayRequestRecord(linked.path, dict(report.payload))
    matches = (
        _record_id(current) == _record_id(linked)
        and _linked_conversation_task_id(current) == task_id
        and _request_accepts_active_input(current)
    )
    return "current" if matches else "mismatch"


# LLM: 只有不存在关联的活动执行回合时才发布唤醒；活动回合直接消费原持久先进先出引导队列。
# 函数用途:只唤醒当前没有执行线的持久任务，避免 `/btw` 为同一任务启动第二个主执行器。
def _wake_for_task_guidance(
    owner_agent: object,
    active: _GatewayRequestRecord,
    guidance_id: str,
    scope: GatewayControlScope,
) -> None:
    """Wake an idle durable root; a linked live turn consumes guidance in-place."""
    try:
        from ..conversation.task_promotion import conversation_task_execution_state

        thread_id = str(active.payload.get("conversation_thread_id") or "")
        execution = conversation_task_execution_state(
            owner_agent.conversation_store,
            thread_id,
            _record_id(active),
        )
        if execution.get("state_available") is not True:
            return
        if execution.get("running") is True:
            return
        reason = "user_guidance"
        metadata = {
            "guidance_id": guidance_id,
            "channel": scope.channel,
            "conversation_id": scope.conversation_id,
        }
        goal = owner_agent.conversation_store.goals.load(
            thread_id,
            task_id=_record_id(active),
        )
        if (
            goal is not None
            and goal.status == "active"
            and goal.task_id == _record_id(active)
        ):
            reason = "thread_goal_continue"
            metadata["goal_id"] = goal.goal_id
        owner_agent.conversation_store.wakes.raise_signal(
            {
                "thread_id": thread_id,
                "root_task_id": _record_id(active),
                "urgency": "urgent",
                "reason": reason,
                "summary": "用户补充了当前任务要求。",
                "dedupe_key": f"guidance:{guidance_id}",
                "metadata": metadata,
            }
        )
    except Exception:
        return


# LLM: T 内关闭请求并读取新鲜绑定，释放 T 后才取 task guard；回填缺失只查询同 request_id 的持久链接，仍由原 owner/thread 门核验。
# 函数用途: 中断当前窗口执行链，明确 stop 时按实际主链冻结资源；缺失身份保留未知，不猜 run/attempt。
def _stop_live_window_request(
    base_agent: object,
    paths: GatewayPaths,
    live_request: _GatewayRequestRecord,
    scope: GatewayControlScope,
    *,
    interrupt_only: bool = False,
) -> ConversationControlResult:
    request_id = _record_id(live_request)
    if not stop_target_allowed("requests", request_id):
        return ConversationControlResult("stop", False, "首次受理的停止清单未包含该回合，本次未向它投递取消。请用 /status 核实。", request_id=request_id)
    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        store = owner_agent.conversation_store
    except Exception:
        owner_agent = None
        store = None
    binding, binding_error = {}, ""
    decision = _control_command_decision(paths, scope, "stop", request_id, agent=base_agent)
    with _stop_request_transition(paths, request_id):
        if not _control_decision_current(decision):
            return _execution_changed_result("stop", request_id)
        with execution_scope_guard(paths, store, scope) as matches:
            if not matches:
                return _execution_changed_result("stop", request_id)
            marked, failure_message, committed = _mark_request_stopping_locked(live_request, scope)
        if marked:
            try:
                from .request_binding import gateway_runtime_authority

                # 原T内复用原子写返回的独立快照；绑定写者也持同T，不再重开刚提交的文件。
                live_request = fast_replace(live_request, payload=committed)
                binding = gateway_runtime_authority(committed, request_id)
                if store is not None:
                    store.guidance.recovery.reject_pending(request_id, target=("request", request_id))
            except (OSError, RuntimeError, TypeError, ValueError):
                binding_error = "request_binding_unconfirmed"
    if not marked:
        return ConversationControlResult(
            "stop",
            False,
            failure_message or "当前执行刚刚结束，无需停止。",
            request_id=request_id,
        )
    expected_execution = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    interrupt_by_name(
        conversation_claim_interrupt_name(expected_execution.claim_id)
        if expected_execution else conversation_request_interrupt_name(request_id)
    )

    linked_task_id = _linked_conversation_task_id(live_request)
    if not linked_task_id and store is not None:
        # 晋升的 task 文件可能早于 conversation_runtime 回填；不从正文或旧绑定猜其他任务。
        try:
            promoted = store.tasks.load(request_id)
        except (OSError, RuntimeError, TypeError, ValueError):
            promoted = None
            binding_error = "request_task_link_unconfirmed"
        if promoted is not None:
            linked_task_id = request_id
    if _request_is_detached(live_request):
        return ConversationControlResult(
            "stop",
            True,
            "已停止当前会话正在执行的内容。",
            request_id=request_id,
        )
    durable = (
        _linked_active_task_record(base_agent, live_request, scope, linked_task_id)
        if linked_task_id
        else None
    )
    if durable is not None:
        result = _stop_active_task(
            base_agent,
            durable,
            scope,
            linked_request_already_stopped=True,
            interrupt_only=interrupt_only,
        )
        if interrupt_only or not result.ok:
            return result
    else:
        if not interrupt_only:
            stop_id = active_stop_operation_id()
            if (stop_id and frozen_stop_request_delivery() and store is not None and not linked_task_id
                    and not binding_error and "runtime_authority" not in live_request.payload
                    and live_request.payload.get("tool_stop_fence") == stop_id):
                # 原回合锁内提交的围栏先于执行绑定；无绑定的原件已无法开始模型或工具。
                return ConversationControlResult(
                    "stop", True, "已停止本轮，模型和工具尚未开始。", request_id=request_id,
                    delivery_status="accepted",
                )
            return _stop_unpromoted_main(owner_agent, live_request, scope, binding, binding_error)
    return ConversationControlResult(
        "stop",
        True,
        "已中断本轮执行链。" if interrupt_only else "已受理停止请求，正在清理本任务资源。",
        request_id=request_id,
    )


# LLM: 释放 T 后只用冻结四元组；先 CG 再 task guard（MP-00），内层 CG 重入；再次排除已晋升任务及 Goal，未知不能降级为空。
# 函数用途: 为尚未晋升持久任务的请求关闭实际主执行权并冻结资源，清理失败与中断受理分别汇报。
def _stop_unpromoted_main(
    owner_agent: object,
    active: _GatewayRequestRecord,
    scope: GatewayControlScope,
    binding: dict,
    binding_error: str,
) -> ConversationControlResult:
    request_id = _record_id(active)
    redo_detail = None
    authority_deferred = False
    try:
        if owner_agent is None or binding_error or not binding or _linked_conversation_task_id(active):
            raise ValueError("本请求缺少可确认的主执行身份")
        store = owner_agent.conversation_store
        with (owner_agent.subagents.creation_guard(), store.tasks.transition_guard(binding["task_id"]),
              owner_agent.subagents.creation_guard()):
            from ..conversation.task_resources import (
                close_main_task_authority,
                freeze_task_resources,
            )

            thread = store.threads.resolve(**_control_scope_binding_fields(scope))
            if thread is None:
                raise ValueError("停止请求的会话身份无法确认")
            if store.tasks.load(binding["task_id"]) is not None:
                raise ValueError("任务已晋升，不能按无持久任务停止")
            if store.goals.load(thread.thread_id, task_id=binding["task_id"]) is not None:
                raise ValueError("任务已有持续目标，不能跳过目标控制")
            process_ids = first_claim_stop_process_ids(request_id)
            try:
                selected = close_main_task_authority(
                    getattr(getattr(owner_agent, "subagents", None), "runtime_db", None),
                    owner_home=getattr(getattr(owner_agent, "home_paths", None), "owner_home_dir", ""),
                    task_id=binding["task_id"], thread_id=thread.thread_id, binding=binding,
                )
            except sqlite3.Error as exc:
                # 可重试准入拒绝且原代次已冻结时登记由停止车道重做关闭与主资源冻结（首领进程选择随登记落盘），孩子照常
                #   在本锁内冻结；其余库错误按资源停止未确认返回，不再中断整轮停止。
                from .logging import _report_gateway_side_effect_error

                _report_gateway_side_effect_error("close_main_task_authority", request_id, exc)
                authority_deferred = defer_stop_authority_close(
                    exc, target_id=request_id, mode="unpromoted", thread_id=thread.thread_id,
                    task_id=binding["task_id"], binding=binding, process_session_ids=process_ids,
                )
                if not authority_deferred:
                    raise
                selected = None
            if selected is None and not authority_deferred:
                raise ValueError("主执行链未受管理，资源归属无法确认")
            if selected is not None and process_ids is not None:
                selected = fast_replace(selected, attempt_id=binding["attempt_id"])
            resources = freeze_task_resources(
                owner_agent, selected, request_id, related_request_ids=(binding["task_id"],),
                process_session_ids=process_ids,
            )
        _cancel_request_execution(request_id, resources=resources)
        if authority_deferred or resources.unconfirmed:
            if not resources.unconfirmed or resources.only_deferred:
                # 两类重做同时欠着时两个登记键都要交出，任一未确认都不能改报成功。
                keys = ([stop_authority_close_key(request_id)] if authority_deferred else []) + (
                    [request_id] if resources.only_deferred else [])
                redo_detail = keys[0] if len(keys) == 1 else keys
            raise ValueError("主资源冻结存在未确认项")
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, sqlite3.Error):
        # 未确认只因可重试步骤待重做（子代理准备，或已登记由停止车道重做的执行权关闭）时带结构化标记（值是锁外清理的
        #   登记键），停止回执收敛后据此改报成功。
        return ConversationControlResult(
            "stop", False, "本轮中断已受理；任务资源停止尚未确认。", request_id=request_id,
            delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
            details={STOP_REDO_PENDING_DETAIL: redo_detail} if redo_detail else None,
        )
    return ConversationControlResult(
        "stop", True, "已受理停止请求，正在清理本任务资源。", request_id=request_id,
        delivery_status="accepted",
    )


# LLM: 停止车道在原操作锁内调用，锁序同首次投递（CG→Goal→任务锁，MP-00）。只认首次受理冻结的精确代次：主链当前代次
#   与登记（或本线程冻结的 stop_attempts）不符即按冲突上抛，后台换代不改投新代。已晋升根须仍是首投写下的链接状态；
#   未晋升项若已被原 worker 以同一精确代次晋升为持久任务，一并关闭该任务链接并暂停其目标。关闭后按原选择（含落盘的
#   首领进程 ID）冻结主资源，再补做欠下的空输入清理，最后交锁外清理，登记键与首次的子代清理分开。冻结之后的步骤一律
#   不再上抛：调用方据此保证同一项不会二次关闭、二次提交清理；可重试的空输入清理交回原输入清理义务，其余后续失败随返回值收口。
#   孩子已在首次投递时冻结并交给原清理，这里的批次只含主资源（空孩子清单取自任务资源模块，网关层不直接依赖子代理层）。
# 函数用途: 重做一次因可重试准入拒绝而延后的原执行权关闭与主资源冻结，返回（仍欠的空输入清理登记，后续失败原因）。
def _redo_stop_authority_close(owner_agent: object, entry: dict, attempts: set) -> tuple[list[str] | None, str]:
    from ..conversation.input_dependencies import cancel_task_inputs
    from ..conversation.task_resources import (
        FrozenSubagentStops,
        FrozenTaskResources,
        close_main_task_authority,
    )
    from ..io.sqlite_connection import sqlite_error_details
    from ..runtime_db.run_cancellation import RuntimeCancellationConflict, RuntimeCancellationTarget
    from ..tooling import process_resource_stop as process_resources

    store, repo = owner_agent.conversation_store, owner_agent.subagents.runtime_db
    target_id, thread_id, task_id = entry["target"], entry["thread_id"], entry["task_id"]
    owed_inputs = stopped = None
    failure = ""
    with owner_agent.subagents.creation_guard(), store.goals.transition_guard(thread_id):
        with store.tasks.transition_guard(task_id):
            row = repo.main_agent_run_for_task(task_id)
            identity = ("", "") if row is None else (str(row["agent_run_id"] or ""), str(row["current_attempt_id"] or ""))
            target = RuntimeCancellationTarget(task_id, "" if row is None else str(row["run_id"] or ""), *identity)
            exact = (identity == (entry["agent_run_id"], entry["attempt_id"]) if entry["agent_run_id"]
                     else (thread_id, *identity) in attempts)
            if row is None or not exact:
                raise RuntimeCancellationConflict(target, "original_attempt_changed")
            link, error = store.tasks.load_report(task_id)
            if error is not None and error.get("category") == "io":
                # 链接文件一时读不出（如描述符耗尽）不是链接变化，也还没有任何改动：留到下一拍重读，原补证窗口约束重试。
                raise BlockingIOError(f"task link read unavailable: {error.get('error_type')}")
            if error is not None or link is not None and link.thread_id != thread_id:
                raise RuntimeCancellationConflict(target, "task_link_unverified")
            if entry["mode"] == "promoted":
                if link is None or link.status != entry["link_status"]:
                    raise RuntimeCancellationConflict(target, "task_link_changed")
            elif link is not None:
                stopped = link
                if link.status == "active":
                    stopped = store.tasks.update_status({
                        "task_id": task_id, "status": "cancelled" if task_id == target_id else "interrupted",
                        "expected_status": "active",
                    })
                if stopped is None or stopped.status not in {"interrupted", "cancelled"}:
                    raise RuntimeCancellationConflict(target, "task_link_changed")
            selected = close_main_task_authority(
                repo, owner_home=getattr(getattr(owner_agent, "home_paths", None), "owner_home_dir", ""),
                task_id=task_id, thread_id=thread_id,
                binding={"task_id": task_id, "run_id": target.run_id, "agent_run_id": identity[0],
                         "attempt_id": identity[1]},
            )
            session_ids = entry["process_session_ids"]
            scope = selected if session_ids is None else fast_replace(selected, attempt_id=identity[1])
            main = process_resources.freeze_process_stop(
                scope, **({} if session_ids is None else {"session_ids": frozenset(session_ids)}),
            )
            if entry["input_cleanup"]:
                try:
                    cancel_task_inputs(owner_agent, task_id)
                except Exception as exc:  # noqa: BLE001 - 冻结后的步骤不能让本项重做
                    if (not link.input_dependency_refs and isinstance(exc, sqlite3.Error)
                            and sqlite_error_details(exc).get("category") == "busy"
                            and getattr(exc, "retryable", True) is not False):
                        owed_inputs = [task_id, thread_id, selected.run_id]
                    else:
                        failure = f"task_input_cancel:{type(exc).__name__}"
        if stopped is not None:
            try:
                _pause_goal_for_stopped_task(store, stopped)
            except Exception as exc:  # noqa: BLE001 - 冻结后的步骤不能让本项重做
                failure = failure or f"goal_pause:{type(exc).__name__}"
    resources = FrozenTaskResources(main, FrozenSubagentStops())
    _cancel_request_execution(stop_authority_close_key(target_id), resources=resources)
    if resources.unconfirmed:
        failure = failure or "main_resource_freeze_unconfirmed"
    return owed_inputs, failure


# LLM: 所有停止写入与转向、供应商准入、确认及终态收口共用准确Gateway回合锁T；已持有T的调用方必须使用下方锁内辅助入口。
# 函数用途: 为任意精确热请求获取回合锁，再安全保存停止状态。
def _mark_request_stopping(
    active: _GatewayRequestRecord,
    scope: GatewayControlScope,
) -> tuple[bool, str]:
    if active.path is None:
        return False, "当前任务刚刚结束，无需停止。"
    processing_dir = active.path.parent
    request_root = processing_dir.parent
    root = request_root.parent if request_root.name == "requests" else request_root
    paths = gateway_paths_from_root(root)
    if not stop_target_allowed("requests", _record_id(active)):
        return False, "首次受理的停止清单未包含该回合，本次未向它投递取消。请用 /status 核实。"
    decision = _control_command_decision(paths, scope, "stop", _record_id(active))
    with _stop_request_transition(paths, _record_id(active)):
        if not _control_decision_current(decision):
            return False, "当前任务刚刚结束，无需停止。"
        marked, failure, _committed = _mark_request_stopping_locked(active, scope)
        return marked, failure


# LLM: 在T内核同请求/attempt/scope并原子保存取消后才发布Stop；内存try-lock竞争不撤销耐久取消，拒绝/错误不发布。
# 函数用途: 在已持回合锁时二次校验并写入 closing/cancel 事实。
def _mark_request_stopping_locked(
    active: _GatewayRequestRecord,
    scope: GatewayControlScope,
    *, queued_paths: GatewayPaths | None = None, conversation_store=None,
) -> tuple[bool, str, dict]:
    from .queue_service import mark_request_stopping_payload, settle_pending_stop_locked

    request_id = _record_id(active)
    updated_ref = [False]
    # S1-4：所有请求停止都经过这里；冻结清单之外（首次受理之后才出现）的请求不写取消标记。
    if not stop_target_allowed("requests", request_id):
        return False, "首次受理的停止清单未包含该回合，本次未向它投递取消。请用 /status 核实。", {}

    # LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
    # 函数用途: 在原取消事务里标记请求取消，保留目标身份与并发检查。
    def mark_cancel(current: dict) -> dict:
        path_stem = active.path.stem if active.path is not None else ""
        if str(current.get("id") or path_stem) != request_id or not stop_request_generation_allowed(request_id, current):
            return current
        if str(current.get("execution_attempt_id") or "") != str(active.payload.get("execution_attempt_id") or ""):
            return current
        fresh = _GatewayRequestRecord(active.path, dict(current))
        if "target_thread_ids" in scope.metadata or "stop_scope" in scope.metadata:
            if not _stop_request_owner_matches(current, scope):
                return current
            if "target_thread_ids" in scope.metadata:
                bound_thread = _stop_request_thread_id(current)
                if bound_thread and bound_thread not in scope.metadata["target_thread_ids"]:
                    return current
        if not _request_matches_scope(current, scope):
            return current
        stop_id = active_stop_operation_id()
        if (stop_id and current.get("tool_stop_fence") == stop_id
                and current.get("status", "pending") == "pending" and not current.get("execution_attempt_id")
                and current.get("cancel_requested") is True and current.get("turn_phase") == "closing"):
            # 围栏已在同一原件上提交取消；由本次操作继续计数和结清。
            updated_ref[0] = True
            return current
        if not _request_accepts_active_input(fresh):
            return current
        updated_ref[0] = True
        return mark_request_stopping_payload(current, user_id=scope.user_id, now=time.time())

    try:
        if active.path is None:
            raise FileNotFoundError(request_id)
        if queued_paths is not None:
            # 已有取消标记的原排队记录可由同一 owner 补交其终态。
            committed = dict(active.payload)
            if not stop_request_generation_allowed(request_id, committed):
                return False, "原请求的执行代次已经改变，无法确认该次停止。", {}
            already_marked = committed.get("cancel_requested") is True and committed.get("turn_phase") == "closing"
            if not already_marked:
                committed = mark_cancel(committed)
            if (already_marked or updated_ref[0]) and not settle_pending_stop_locked(
                queued_paths, active.path, committed, conversation_store=conversation_store,
            ):
                return False, "排队回合的终态尚未提交，请重新核对原回合与所有者。", {}
            updated_ref[0] = already_marked or updated_ref[0]
        else:
            committed = update_json_file_atomic(active.path, mark_cancel, require_existing=True,
                                                **({"blocking": False} if frozen_stop_request_delivery() else {}))
    except BlockingIOError as exc:
        if frozen_stop_request_delivery():
            raise StopRequestLockBusy(request_id) from exc
        return False, "停止请求暂时无法保存，请稍后重试。", {}
    except FileNotFoundError:
        return False, "当前任务刚刚结束，无需停止。", {}
    except OSError:
        return False, "停止请求暂时无法保存，请稍后重试。", {}
    if not updated_ref[0]:
        return False, "当前任务刚刚结束，无需停止。", {}
    note_stop_target("requests", request_id)
    request_root = active.path.parent.parent
    paths = gateway_paths_from_root(request_root.parent if request_root.name == "requests" else request_root)
    _control_command_decision(paths, scope, "stop_committed", request_id)
    from .request_event_hub import publish_request_wake

    publish_request_wake(paths, request_id, "cancel")
    return True, "", committed


# LLM: interrupt 不改变任何 Goal/任务状态或资源；仅已中断的 active Goal 可沿同一 wake/claim 续跑。
#   真的中断到一轮时另记一条“用户中断”运行事实（_record_user_interrupt），让账本自愈在续接窗口内不把任务收成
#   cancelled，用户过一会儿再发消息仍接着原任务；/stop 分支不记，语义不变。
# 函数用途: 将当前回合中断与明确任务停止分支隔离，旧执行退出前不另起执行器。
def _stop_active_task(
    base_agent: object,
    active: _GatewayRequestRecord,
    scope: GatewayControlScope,
    *,
    linked_request_already_stopped: bool = False,
    interrupt_only: bool = False,
) -> ConversationControlResult:
    task_id = _record_id(active)
    linked_request_id = _record_id(active.linked_request)
    if not stop_root_allowed(task_id):
        # S1-4：首次受理之后才出现的根任务不在冻结清单里，旧停止的重试与重跑都不触碰它。
        return ConversationControlResult("stop", False, "该任务在本次停止首次受理之后才出现，不在停止范围内。",
                                         request_id=task_id)
    if linked_request_already_stopped:
        linked_marked = bool(linked_request_id)
    else:
        linked_request_id, linked_marked = _stop_linked_live_request(active, scope)
    if interrupt_only:
        from ..common.cancellation import conversation_request_attempt_interrupt_name
        from ..conversation.named_work import active_task_runtime_interrupt_names

        expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
        if expected is not None:
            owner = _request_agent_for_scope(base_agent, scope)
            with background_stop_guard(owner.conversation_store, scope) as matches:
                if not matches:
                    return _execution_changed_result("stop", expected.turn_id)
                task_interrupted = interrupt_by_name(conversation_claim_interrupt_name(expected.claim_id))
                expected_attempt = str(
                    expected.execution_attempt_id
                    or (
                        expected.runtime_authority.get("attempt_id")
                        if isinstance(expected.runtime_authority, dict)
                        else ""
                    )
                    or ""
                ).strip()
                if expected_attempt:
                    if attempt_name := conversation_request_attempt_interrupt_name(task_id, expected_attempt):
                        task_interrupted = interrupt_by_name(attempt_name) or task_interrupted
        else:
            task_interrupted = interrupt_by_name(conversation_request_interrupt_name(task_id))
            owner = _request_agent_for_scope(base_agent, scope)
            active_thread_id = str(active.payload.get("conversation_thread_id") or "").strip()
            for runtime_target in active_task_runtime_interrupt_names(
                owner, task_id, thread_id=active_thread_id,
            ):
                task_interrupted = interrupt_by_name(runtime_target) or task_interrupted
        if linked_request_id and expected is None:
            interrupt_by_name(conversation_request_interrupt_name(linked_request_id))
        if not (task_interrupted or linked_marked):
            return ConversationControlResult("stop", False, "当前没有执行中的回合，无需中断。", request_id=task_id)
        return _turn_interrupted_result(base_agent, active, scope)
    from .io import GatewayLockDeadlineExpired

    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        prepared = _prepare_main_task_stop(owner_agent, active, task_id, scope)
    except (StopRequestLockBusy, GatewayLockDeadlineExpired):
        raise
    except Exception as exc:
        from .logging import _report_gateway_side_effect_error

        note_stop_acted_partial()
        _report_gateway_side_effect_error("prepare_main_task_stop", task_id, exc)
        if linked_marked:
            interrupt_by_name(conversation_request_interrupt_name(linked_request_id))
        return ConversationControlResult(
            "stop",
            False,
            "本轮已请求中断，但任务资源停止结果尚未确认。",
            request_id=task_id,
            delivery_status="unknown",
            error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
        )
    if prepared.task_link is None:
        return ConversationControlResult("stop", False, "任务状态已经变化，未停止新的执行轮。", request_id=task_id)
    _interrupt_task_registry_record(owner_agent, task_id)
    if linked_marked:
        interrupt_by_name(conversation_request_interrupt_name(linked_request_id))
    _cancel_request_execution(
        task_id, resources=prepared.resources,
    )
    resources = prepared.resources
    if prepared.preparation_errors or prepared.authority_deferred or (resources is not None and resources.unconfirmed):
        # 未确认只因可重试步骤待重做（子代理准备，或已登记由停止车道重做的执行权关闭；没有准备错误或永久失败）时带
        #   结构化标记（值是锁外清理的登记键），停止回执收敛后据此改报成功。
        children_settled = resources is None or not resources.unconfirmed or resources.only_deferred
        redo_pending = not prepared.preparation_errors and children_settled and (
            prepared.authority_deferred or resources is not None and resources.only_deferred)
        authority_unconfirmed = prepared.authority_deferred or any(
            error.startswith("authority_close:") for error in prepared.preparation_errors)
        message = ("本轮已请求中断，但任务资源停止结果尚未确认。" if authority_unconfirmed
                   else "原执行轮已关闭，部分资源停止仍未确认；已选中的资源继续清理。")
        # 两类重做同时欠着时两个登记键都要交出，任一未确认都不能改报成功。
        redo_keys = ([stop_authority_close_key(task_id)] if prepared.authority_deferred else []) + (
            [task_id] if resources is not None and resources.only_deferred else [])
        return ConversationControlResult(
            "stop", False, message,
            request_id=task_id, delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED",
            details={STOP_REDO_PENDING_DETAIL: redo_keys[0] if len(redo_keys) == 1 else redo_keys}
            if redo_pending else None,
        )
    return ConversationControlResult(
        "stop",
        True,
        "已收到停止请求，当前任务正在停止。",
        request_id=task_id,
    )


# LLM: 中断已确认打到一轮后记录续接事实，收口此刻已让出的授权等待；在Goal续接wake之前固定原孩子，不碰运行中独立资源。
#   从 _stop_active_task 抽出只为控制函数长度，语义不变。
# 函数用途: 组装纯中断的成功回执，说明目标是否会继续、资源是否保留。
def _turn_interrupted_result(
    base_agent: object, active: _GatewayRequestRecord, scope: GatewayControlScope,
) -> ConversationControlResult:
    task_id = _record_id(active)
    _record_user_interrupt(base_agent, scope, task_id)
    from ..conversation.agent_activity import (
        close_parent_capability_requests,
        parent_capability_request_snapshot,
    )

    owner = _request_agent_for_scope(base_agent, scope)
    children = parent_capability_request_snapshot(owner, task_id)
    close_parent_capability_requests(owner, task_id, reason="parent_turn_interrupted", run_ids=children)
    continuing = _continue_goal_after_turn_interrupt(base_agent, active, scope)
    return ConversationControlResult(
        "stop", True,
        ("已中断本轮；目标仍在进行，当前执行退出后继续。/goal pause 只暂停自动续跑，/stop 停止任务资源。"
         if continuing else "已中断当前回合；目标状态和已启动的独立任务资源保留。"),
        request_id=task_id,
    )


# LLM: 只追加 runtime_events（runtime_db.user_interrupt），不改任务关联、Goal 或资源；owner 运行库不可用或记录失败时
#   静默退回旧行为（几分钟后账本自愈照旧收成 cancelled），绝不影响中断本身。
# 函数用途: Esc / /interrupt 中断到一轮时，记下“这是用户中断的”，供账本自愈保留可续接的任务。
def _record_user_interrupt(base_agent: object, scope: GatewayControlScope, task_id: str) -> None:
    from ..runtime_db.user_interrupt import record_user_interrupt

    try:
        owner_agent = _request_agent_for_scope(base_agent, scope)
        repo = getattr(getattr(owner_agent, "subagents", None), "runtime_db", None)
        if repo is not None:
            record_user_interrupt(repo, task_id, source="gateway_interrupt")
    except Exception:  # noqa: BLE001 记录是续接的附加事实，失败只退回旧行为
        return


# LLM: 仅精确 active Goal 可保留执行授权；原 claim 未释放时 wake 不能运行，暂停/预算/未知状态不会自动恢复。
# 函数用途: Esc 后保留原目标和任务，并发布一个去重续接事件；不取消仍独立工作的子代理。
def _continue_goal_after_turn_interrupt(
    base_agent: object, active: _GatewayRequestRecord, scope: GatewayControlScope,
) -> bool:
    from ..conversation.goal_runtime import raise_goal_continuation_wake

    store = _request_agent_for_scope(base_agent, scope).conversation_store
    task_id = _record_id(active)
    thread_id = str(active.payload.get("conversation_thread_id") or "")
    with store.goals.transition_guard(thread_id):
        goal = store.goals.load(thread_id, task_id=task_id)
        if goal is None or goal.task_id != task_id or goal.status != "active":
            return False
        raise_goal_continuation_wake(
            store, goal, channel=scope.channel, conversation_id=scope.conversation_id,
        )
        return True


def _is_background_rotated_attempt(
    repo: object, agent_run_id: str, frozen_attempt_id: str, current_attempt_id: str
) -> bool:
    """仅当从原冻结代次到当前执行轮之间每一代均属后台续跑（中间无用户回合接管）时返回 True。"""
    from .stop_convergence import _is_background_continuation_attempt

    return _is_background_continuation_attempt(
        repo, agent_run_id, (frozen_attempt_id,), current_attempt_id
    )


# LLM: 先 CG，前台短读 T 冻结绑定并释放，再 Goal→task→claim（MP-00）；内层 CG 重入，后台使用 core 原绑定不回读旧运输 T。
# 同id晋升且未回填的明确stop收为cancelled（包括索引修复），原中断/其他任务路径保留原合同。
# 函数用途: 精确关闭主任务并取消其必要输入，再固定原资源清单；输入回收失败保留未确认事实。
def _prepare_main_task_stop(
    owner_agent: object,
    active: _GatewayRequestRecord,
    task_id: str,
    scope: GatewayControlScope,
) -> _MainTaskStop:
    store = owner_agent.conversation_store
    expected_status = str(
        active.payload.get("conversation_task_link_status") or "active"
    ).strip().lower()
    thread_id = str(active.payload.get("conversation_thread_id") or "")
    target = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    if not stop_claim_allowed(task_id, target):
        return _MainTaskStop()
    preparation_errors = []
    authority_deferred = False
    with owner_agent.subagents.creation_guard():
        binding = _fresh_stop_runtime_binding(active.linked_request, scope)
        if binding:
            from .stop_convergence import (
                active_stop_operation_id,
                stop_attempt_in_frozen_scope,
            )

            repo = owner_agent.subagents.runtime_db
            row = repo.main_agent_run_for_task(task_id)
            if (row is not None and row["agent_run_id"] == binding["agent_run_id"]
                    and row["current_attempt_id"] != binding["attempt_id"]
                    and _is_background_rotated_attempt(
                        repo,
                        str(row["agent_run_id"] or ""),
                        str(binding["attempt_id"] or ""),
                        str(row["current_attempt_id"] or ""),
                    )):
                rotated_run_id = str(row["agent_run_id"] or "")
                rotated_attempt_id = str(row["current_attempt_id"] or "")
                if stop_attempt_in_frozen_scope(rotated_run_id, rotated_attempt_id) is False:
                    stop_op_id = active_stop_operation_id()
                    if not stop_op_id or not repo.publish_thread_stop(
                        [(thread_id, rotated_run_id, rotated_attempt_id)], stop_op_id
                    ):
                        raise ValueError("停止目标的原运行在补封时发生代次变化")
                binding = {**binding, "attempt_id": rotated_attempt_id}
            if (row is None or row["agent_run_id"] != binding["agent_run_id"]
                    or row["current_attempt_id"] != binding["attempt_id"]):
                raise ValueError("停止目标的原运行与当前执行代次不一致")
        with store.goals.transition_guard(thread_id):
            with store.tasks.transition_guard(task_id), background_stop_guard(store, scope) as matches:
                if not matches or not stop_root_generation_allowed(task_id, getattr(owner_agent.subagents, "runtime_db", None)):
                    return _MainTaskStop()
                current = store.tasks.load(task_id)
                if current is None or current.status != expected_status or current.thread_id != thread_id:
                    return _MainTaskStop()
                from ..conversation.task_resources import (
                    close_main_task_authority,
                    freeze_task_resources,
                )

                same_request_promotion = (active.linked_request is not None
                    and task_id == _record_id(active.linked_request)
                    and not _linked_conversation_task_id(active.linked_request))
                # 先关闭任务链接；即使执行权关闭失败，后续唤醒也不能给本任务换代。
                stopped = store.tasks.update_status({
                    "task_id": task_id, "status": "cancelled" if same_request_promotion else "interrupted",
                    "expected_status": expected_status,
                })
                if stopped is None:
                    raise ValueError("停止时任务状态发生冲突")
                note_stop_target("roots", task_id)
                with owner_agent.subagents.creation_guard():
                    try:
                        resource_scope = close_main_task_authority(
                            getattr(getattr(owner_agent, "subagents", None), "runtime_db", None),
                            owner_home=getattr(getattr(owner_agent, "home_paths", None), "owner_home_dir", ""),
                            task_id=task_id, thread_id=thread_id,
                            binding=binding,
                        )
                    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                        # 链接已关闭后遇到可重试准入拒绝：登记由停止车道按冻结的精确代次重做关闭与主资源冻结，不记部分停止。
                        authority_deferred = defer_stop_authority_close(
                            exc, target_id=task_id, mode="promoted", thread_id=thread_id, task_id=task_id,
                            binding=binding, link_status=stopped.status,
                        )
                        if not authority_deferred:
                            preparation_errors.append(f"authority_close:{type(exc).__name__}")
                        if isinstance(exc, sqlite3.Error):
                            if not authority_deferred:
                                note_stop_acted_partial()
                            from .logging import _report_gateway_side_effect_error

                            _report_gateway_side_effect_error("close_main_task_authority", task_id, exc)
                        resource_scope = None
                    if target is not None and target.kind == "task" and target.runtime_authority:
                        note_stop_target("turns", target.turn_id)
                        interrupt_by_name(conversation_claim_interrupt_name(target.claim_id))
                    else:
                        interrupt_by_name(conversation_request_interrupt_name(task_id))
                        from ..conversation.named_work import active_task_runtime_interrupt_names

                        for runtime_target in active_task_runtime_interrupt_names(
                            owner_agent, task_id, thread_id=thread_id,
                        ):
                            interrupt_by_name(runtime_target)
                    try:
                        from ..conversation.input_dependencies import cancel_task_inputs
                        cancel_task_inputs(owner_agent, task_id)
                    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                        from ..io.sqlite_connection import sqlite_error_details

                        # 无输入 refs 时剩下的只是原任务期限索引清理；已关闭的精确运行可留给停止车道，执行权关闭也已
                        #   延后时随关闭一起重做。
                        busy = (not current.input_dependency_refs and sqlite_error_details(exc).get("category") == "busy"
                                and getattr(exc, "retryable", True) is not False)
                        deferred = busy and (defer_stop_authority_close_inputs(task_id) if authority_deferred
                                             else resource_scope is not None and defer_stop_empty_task_input_cleanup(
                                                 task_id, thread_id, resource_scope.run_id))
                        if not deferred:
                            preparation_errors.append(f"task_input_cancel:{type(exc).__name__}")
                        if isinstance(exc, sqlite3.Error):
                            from .logging import _report_gateway_side_effect_error

                            _report_gateway_side_effect_error("cancel_task_inputs", task_id, exc)
                    resources = freeze_task_resources(
                        owner_agent, resource_scope, task_id, related_request_ids=(_record_id(active.linked_request),),
                    )
                    if resource_scope is None:
                        # 执行权关闭延后时同样立即按原 task/thread 请求回收终端（不访问数据库）：重做可能整窗都拿不到准入，
                        #   不能把终端停止押在重做上。重做冻结主资源时按原 run/attempt 再请求一次，重复请求沿注册表原合同处理。
                        preparation_errors.extend(_request_unmanaged_pty_stop(owner_agent, thread_id, task_id))
            try:
                _pause_goal_for_stopped_task(store, stopped)
            except (OSError, RuntimeError, ValueError) as exc:
                preparation_errors.append(f"goal_pause:{type(exc).__name__}")
    return _MainTaskStop(stopped, resources, tuple(preparation_errors), authority_deferred)


# LLM: 无受管主链时保留原精确 task/thread PTY 入口；异常只能标记未确认，不能丢弃已冻结的孩子清单。
# 函数用途: 请求回收旧本地模式的原终端，把失败交回停止应答，后续清理仍继续。
def _request_unmanaged_pty_stop(owner_agent: object, thread_id: str, task_id: str) -> tuple[str, ...]:
    from ..tooling.pty_sessions import pty_session_registry

    try:
        pty_session_registry.request_stop(
            owner_home=getattr(getattr(owner_agent, "home_paths", None), "owner_home_dir", ""),
            thread_id=thread_id, task_id=task_id,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return (f"pty_stop:{type(exc).__name__}",)
    return ()


# LLM: 后台调用方已持 task→claim 并复核快照，只取原 core 绑定；不能在 C 内倒序读取无关运输 T。
#   前台沿原请求锁短读运输代次。无热请求/尚未发布的后台由任务锁内唯一主链定位，实际关闭仍核对 RuntimeDB。
# 函数用途: 取得被停止执行的准确运行绑定，避免后台借用旧运输身份或产生反向锁序。
def _fresh_stop_runtime_binding(
    record: _GatewayRequestRecord | None, scope: GatewayControlScope,
) -> dict | None:
    from .request_binding import gateway_runtime_authority

    expected = GatewayExecutionTarget.from_dict(scope.metadata.get("expected_execution"))
    if expected is not None and expected.kind == "task":
        return dict(expected.runtime_authority) if expected.runtime_authority else None
    if record is None:
        return None
    if record.path is None:
        raise ValueError("停止请求缺少持久地址")
    request_id = _record_id(record)
    request_root = record.path.parent.parent
    root = request_root.parent if request_root.name == "requests" else request_root
    paths = gateway_paths_from_root(root)
    decision = _control_command_decision(paths, scope, "stop", request_id)
    with _stop_request_transition(paths, request_id):
        if not _control_decision_current(decision):
            return None
        # 运输记录可能已在同一请求锁下归档，任务锁内再取当前主执行轮。
        if not record.path.exists() and gateway_terminal_exists(paths, f"{request_id}.json"):
            return None
        report = read_json_file_report(record.path, **({"blocking": False} if frozen_stop_request_delivery() else {}))
        if report.lock_busy and frozen_stop_request_delivery():
            raise StopRequestLockBusy(request_id)
        if (report.load_error or not _request_matches_scope(report.payload, scope)
                or _record_id(_GatewayRequestRecord(record.path, report.payload)) != request_id
                or str(report.payload.get("execution_attempt_id") or "") != str(record.payload.get("execution_attempt_id") or "")):
            raise ValueError("停止请求的持久身份无法确认")
        return gateway_runtime_authority(report.payload, request_id)


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 停止已精确绑定的活动请求，沿原中断与耐久取消链执行。
def _stop_linked_live_request(
    active: _GatewayRequestRecord,
    scope: GatewayControlScope,
) -> tuple[str, bool]:
    linked = active.linked_request
    linked_request_id = _record_id(linked)
    if linked is None:
        return linked_request_id, False
    marked, _failure = _mark_request_stopping(linked, scope)
    return linked_request_id, marked


# LLM: 调用者已持 Goal 锁且释放任务锁；只暂停精确绑定的 active Goal，来源记为用户控制，错误交还回执。
# 函数用途: `/stop` 冻结资源后沿原 Goal 事务记下暂停及操作者来源，保持与显式恢复的先后顺序。
def _pause_goal_for_stopped_task(store: object, task_link: object) -> None:
    thread_id = str(getattr(task_link, "thread_id", "") or "")
    task_id = str(getattr(task_link, "task_id", "") or "")
    goal = store.goals.load(thread_id, task_id=task_id)
    if goal is None or goal.status != "active" or goal.task_id != task_id:
        return
    updated = store.goals.update(
        {"thread_id": thread_id, "goal_id": goal.goal_id, "status": "paused", "expected_status": "active",
         "transition_source": "user_control"}
    )
    if updated is None:
        raise ValueError("停止时目标状态发生冲突")


# LLM: 全局任务投影把中断记录为可恢复状态，不能当作终态取消。
# 函数用途:同步任务索引中的中断状态，后续明确续接时可以恢复为 running。
def _interrupt_task_registry_record(owner_agent: object, task_id: str) -> None:
    try:
        registry = owner_agent.local_store.task_registry
        current = registry.lookup_task(task_id)
        status = str((current or {}).get("status") or "").strip()
        if status:
            registry.update_task_status(task_id, "interrupted", expected_status=status)
    except Exception:
        return


# 同时进行的停止整树清理上限（个）：清理可在重做窗口里跑到 90 s，池按需长到此数，满了才排队。
_STOP_CLEANUP_WORKERS_COUNT = 128
# S4-1：停止清理改由常驻守护池执行，不再每次停止新建线程（负载下约占全部线程创建的 8%）；空闲工位按池的
#   空闲超时退役。清理是否结束仍由 run_tracked_cleanup 在作业里登记，与线程何时退出无关。
_STOP_CLEANUPS = DurableDaemonThreadPoolExecutor(max_workers=_STOP_CLEANUP_WORKERS_COUNT, thread_name_prefix="stop-cleanup")


# 函数用途: 在池工位上跑一次整树清理；期间把工位线程名改成 cancel-<请求>，栈转储里仍认得出是哪个停止。
def _run_named_cleanup(request_id: str, cleanup) -> None:
    worker = threading.current_thread()
    pooled_name = worker.name
    worker.name = f"cancel-{request_id}"
    try:
        run_tracked_cleanup(request_id, cleanup)
    finally:
        worker.name = pooled_name


# LLM: 异步 worker 不再接收 agent 或任何查询选择器；只能消费在原控制锁内准备好的整树资源。
#   唯一例外：批次自带的重做入口只重做可重试准入拒绝的原冻结步骤（窗口 STOP_CHILD_REDO_WINDOW_SECONDS）。
#   清理在空 Context 里运行：3.14t 的线程默认继承调用方 Context，会把控制面容量车道与停止目标作用域
#   带进长时间运行的清理；3.12 本来就从空 Context 开始，两种解释器由此一致。改用池后每次作业各用一个新的空 Context，
#   前一次清理设置的上下文变量也不会留给下一次。
# 函数用途: 锁外清理原主任务及其原孩子，恢复后新建的任务不会被旧停止请求纳入。
def _cancel_request_execution(request_id: str, *, resources: object) -> None:
    from ..conversation.task_resources import cleanup_task_resources

    # S1-4：本进程发起的整树清理登记结束与否，停止回执的“进程已物理退出”证明据此等待。
    note_cleanup_started(request_id)
    try:
        future = _STOP_CLEANUPS.submit(
            Context().run, _run_named_cleanup, request_id,
            lambda: cleanup_task_resources(resources, redo_window_seconds=STOP_CHILD_REDO_WINDOW_SECONDS),
        )
    except BaseException:
        # T4-05：提交失败时作业不会执行（池的提交是原子的）：登记改记结束且未确认，再原样上抛。
        note_cleanup_abandoned(request_id)
        raise
    # T4-05：清理里漏出的异常不随 Future 静默消失。
    future.add_done_callback(report_cleanup_escape)


# 每个会话视图最多核读这么多份候选记录（本 owner 分片成员，S5-1 起不再是全机目录项）；超出后不能把未知当成空闲。
_STATUS_VIEW_MAX_QUEUE_ENTRIES = 128
_STATUS_VIEW_MAX_TASK_LINKS = 32
# 本次会话状态快照的覆盖缺口诊断码；只在 build_gateway_status_snapshot 调用期间有值。
_STATUS_COVERAGE_GAPS: ContextVar[list[str] | None] = ContextVar("gateway_status_coverage_gaps", default=None)


# 函数用途: 记下一个覆盖缺口诊断码（同码只记一次）；不在快照构建期间时什么也不做。
def _note_status_gap(code: str) -> None:
    gaps = _STATUS_COVERAGE_GAPS.get()
    if gaps is not None and code not in gaps:
        gaps.append(code)


# LLM: 返回 (记录或 None, 是否可读)；不匹配本会话、已分离或已有终态都算可读的“非候选”。S5-1：认领搬运先 rename
#   再改写 claimed 正文，processing 里仍是 pending 状态的记录同样在途，按运行中计，不能落成空闲。
# 函数用途: 核读一份请求原文件并判断它是否为本会话的运行中（processing）或排队（pending）候选。
def _snapshot_status_record(paths, path, scope, *, processing, thread_id=""):
    report = gateway_io.read_json_snapshot(path, context="gateway.conversation_status.request")
    payload = report.payload
    if report.load_error is not None or not payload or payload.get("id") != path.stem:
        return None, False
    if not _stop_request_owner_matches(payload, scope):
        return None, True
    if thread_id:
        conversation, claim = payload.get("conversation"), payload.get("conversation_claim")
        if claim is not None and type(claim) is not dict:
            return None, False
        bindings = (payload.get("conversation_thread_id"), (claim or {}).get("thread_id"),
                    conversation.get("thread_id") if type(conversation) is dict else None)
        if any(binding and binding != thread_id for binding in bindings):
            return None, True
    record = _GatewayRequestRecord(path, payload)
    state = payload.get("status", "processing" if processing else "pending")
    if (_request_is_detached(record)
            or state not in (("processing", "running", "pending") if processing else ("pending",))):
        return None, True
    if processing and (paths.terminal / path.name).is_file():
        return None, True
    return record, True


# 会话判空最多读几次活动索引快照（次）：核读本 owner 原文件期间分片提交前沿变了就重读，仍在变按缺口处理。
_STATUS_ACTIVE_INDEX_READ_ATTEMPTS_COUNT = 2


# LLM: B5A：只有 lstat 明确给出“不存在”（ENOENT/ENOTDIR）才算缺失；权限、I/O 等错误返回 None 交调用方按未知处理。
#   Python 3.14 的 Path.exists() 把这类错误也当成不存在，不能用来证明“没有在途请求”。
# 函数用途: 判断一个热目录是否确定不存在：True 不存在、False 存在、None 无法判定。
def _spool_folder_absent(path) -> bool | None:
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return None
    return False


# LLM: S5-1：判空只读 owner 分片——先在一次只读快照里确认覆盖（表齐全、本进程启动核对完成、提交前沿==已应用前沿），
#   再逐个核读本 owner 自己的原文件，最后复读代次与提交前沿；变了就重来，仍在变按缺口处理。未覆盖一律只给缺口码并唤醒
#   后台分页重建，绝不判空闲；索引缺失或本进程启动核对未完成时先协助一步有界重建（至多约一页未登记正文）。
#   单个会话的候选仍受 _STATUS_VIEW_MAX_QUEUE_ENTRIES 约束，超出按 STATUS_ACTIVE_INDEX_SHARD_TRUNCATED 处理并唤醒后台
#   清理已结束成员（B5A：否则无人清理时该 owner 的状态会一直未知）。
# 函数用途: 用活动请求索引核出本会话的运行中/排队记录，返回 (运行中, 计数, 完整, 排队, 计数, 完整)。
def _snapshot_status_index(paths, scope, *, thread_id=""):
    unknown = (None, 0, False, None, 0, False)
    absent = (_spool_folder_absent(paths.inbox), _spool_folder_absent(paths.processing))
    if None in absent:
        _note_status_gap("STATUS_SPOOL_UNREADABLE")
        return unknown
    if all(absent):
        return None, 0, True, None, 0, True  # 两个热目录都还不存在：没有任何在途请求。
    shards = active_index.status_scope_shards(scope)
    if shards is None:
        _note_status_gap("STATUS_ACTIVE_INDEX_SCOPE_UNKEYED")
        return unknown
    view = active_index.read_active_shards(paths.inbox, shards, limit=_STATUS_VIEW_MAX_QUEUE_ENTRIES)
    if view.gap in active_index.ACTIVE_INDEX_ASSISTABLE_GAPS:
        try:
            active_index.reconcile_active_slice(paths.inbox)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            pass
        view = active_index.read_active_shards(paths.inbox, shards, limit=_STATUS_VIEW_MAX_QUEUE_ENTRIES)
    for attempt in range(_STATUS_ACTIVE_INDEX_READ_ATTEMPTS_COUNT):
        if attempt:
            view = active_index.read_active_shards(paths.inbox, shards, limit=_STATUS_VIEW_MAX_QUEUE_ENTRIES)
        if view.gap:
            _note_status_gap(view.gap)
            active_index.wake_active_index(paths.inbox)
            return unknown
        if len(view.names) > _STATUS_VIEW_MAX_QUEUE_ENTRIES:
            _note_status_gap("STATUS_ACTIVE_INDEX_SHARD_TRUNCATED")
            active_index.wake_active_index(paths.inbox)
            return unknown
        result, gaps, stale = _verify_status_members(paths, scope, view.names, thread_id)
        if active_index.read_active_frontiers(paths.inbox, shards) == (view.generation, view.committed):
            for code in gaps:
                _note_status_gap(code)
            if stale:
                active_index.wake_active_index(paths.inbox)
            return result
    _note_status_gap("STATUS_ACTIVE_INDEX_FRONTIER_MOVED")
    return unknown


# LLM: 每个名字先看 pending 再看 processing：认领搬运（pending→processing）夹在两次 lstat 之间也必在后一处看到。
#   B5A：两处都缺失时再看一次 pending——反向的重排队搬运夹在前两次之间必在第三次看到；不再依赖它推进提交前沿
#   （登记撞锁没登记上、或意图被后台提前转换时都不推进）。只有前两次都缺失才多一次 lstat。
#   消失的文件不算候选；仍在却读不出的记原缺口码。
#   B5B：一个名字在第一处“读时仍在”的位置定论（计入候选、记缺口或不属本作用域）后不再探后面几处，认领夹在中间
#   也不会一条请求在 pending 与 processing 各算一次；lstat 见到、读正文前就被搬走的文件当作这一处没见到，接着探下一处，
#   反向重排队夹在 lstat 与读正文之间同样在第三次看到。
# 函数用途: 逐个核读分片成员名对应的本 owner 原文件，返回 (六元组, 缺口码列表, 无热文件的成员数)。
def _verify_status_members(paths, scope, names, thread_id):
    found = {False: [None, 0, True], True: [None, 0, True]}
    gaps, stale = [], 0
    for name in names:
        hot = False
        for processing, folder in ((False, paths.inbox), (True, paths.processing), (False, paths.inbox)):
            path = folder / name
            if projection_file_stamp(path) == "missing":
                continue
            entry = found[processing]
            record, readable = _snapshot_status_record(paths, path, scope, processing=processing, thread_id=thread_id)
            if record is None and projection_file_stamp(path) == "missing":
                continue
            hot = True
            if not readable:
                entry[2] = False
                gaps.append(f"STATUS_{'PROCESSING' if processing else 'QUEUE'}_RECORD_UNREADABLE")
            if record is not None:
                entry[1] += 1
                if entry[0] is None or _request_timestamp(record.payload) < _request_timestamp(entry[0].payload):
                    entry[0] = record
            break
        stale += not hot
    (active, active_count, active_complete), (queued, queued_count, queued_complete) = found[True], found[False]
    if active_count > 1:
        gaps.append("STATUS_PROCESSING_MULTIPLE_ACTIVE")
    return ((active if active_count == 1 else None), active_count, active_complete,
            queued, queued_count, queued_complete), gaps, stale


def _status_view_exact_active(paths, scope, thread, claim, confirmed_request_ids):
    """已确认输入只定位持有当前前台租约的规范文件，不能证明其它记录为空。"""
    if not _claim_is_current(claim, thread.thread_id) or claim.get("reason") != "gateway_foreground_turn":
        return None
    for request_id in confirmed_request_ids:
        if claim.get("task_id") != f"gateway:{request_id}" or not is_opaque_id(request_id, kind="request_id"):
            continue
        record, _ = _snapshot_status_record(
            paths, paths.processing / f"{request_id}.json", scope, processing=True, thread_id=thread.thread_id,
        )
        if record is None:
            return None
        payload = record.payload
        expected_claim = {"schema_version": "gateway_conversation_claim.v1", "request_id": request_id,
                          "thread_id": thread.thread_id, "task_id": claim["task_id"]}
        if (payload.get("conversation_claim") != expected_claim
                or frozen_request_owner(payload) != scope.resolved_owner
                or payload.get("owner_id") != thread.owner_id):
            return None
        return record
    return None


_LIVE_SUBAGENT_EXECUTION_STATUSES = frozenset({
    "PLANNING",
    "PENDING",
    "RUNNING",
})
_SUBAGENT_LOCATOR_SCHEMA_VERSIONS = frozenset({
    "subagent-state-locator.v1",
    "owner-agent-projection.v1",
})
_CANONICAL_STATE_FILENAME = "canonical_state.json"


def _bounded_trusted_subpath(raw_path: object, trusted_roots: tuple[Path, ...]) -> tuple[Path, Path] | None:
    text = str(raw_path or "").strip()
    if not text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        resolved = candidate.resolve(strict=False)
        if len(resolved.parts) <= 1:
            return None
        for root in trusted_roots:
            root_resolved = root.resolve(strict=False)
            if len(root_resolved.parts) > 1 and resolved.is_relative_to(root_resolved):
                return resolved, root_resolved
    except (OSError, ValueError):
        return None
    return None


def _read_status_subagent_canonical_payload(
    *,
    task_id: str,
    thread,
    subagent_workspace: Path,
    owner_home_dir: Path | None,
    owner_id: str,
    allow_unbound_thread: bool = False,
) -> dict[str, object] | None:
    """读取已核对身份的子代理规范状态，保留工作区和原任务范围。"""
    try:
        ws_resolved = Path(subagent_workspace).resolve(strict=False)
    except (OSError, ValueError):
        return None
    if len(ws_resolved.parts) <= 1:
        return None
    roots: list[Path] = [ws_resolved]
    if owner_home_dir is not None:
        try:
            home_resolved = Path(owner_home_dir).resolve(strict=False)
        except (OSError, ValueError):
            return None
        if len(home_resolved.parts) > 1 and home_resolved not in roots:
            roots.append(home_resolved)
    trusted_roots = tuple(roots)
    task_file = ws_resolved / task_id / "task.json"
    report = read_json_snapshot(
        task_file,
        context="gateway.conversation_status.subagent",
        trusted_root=ws_resolved,
    )
    payload = report.payload
    if report.load_error is not None or not isinstance(payload, dict) or not payload:
        return None
    schema_version = str(payload.get("schema_version") or "").strip()
    is_locator = (
        schema_version in _SUBAGENT_LOCATOR_SCHEMA_VERSIONS
        or "canonical_state_ref" in payload
        or "agent_run_workspace_dir" in payload
    )
    if is_locator:
        if schema_version in _SUBAGENT_LOCATOR_SCHEMA_VERSIONS and payload.get("run_id") != task_id:
            return None
        run_match = _bounded_trusted_subpath(payload.get("agent_run_workspace_dir"), trusted_roots)
        if run_match is None:
            return None
        run_ws, run_anchor = run_match
        raw_task_ws = str(payload.get("task_workspace_dir") or "").strip()
        if raw_task_ws:
            task_match = _bounded_trusted_subpath(raw_task_ws, trusted_roots)
            if task_match is None or not run_ws.is_relative_to(task_match[0]):
                return None
        canonical_path = run_ws / _CANONICAL_STATE_FILENAME
        raw_ref = str(payload.get("canonical_state_ref") or "").strip()
        if raw_ref:
            ref_match = _bounded_trusted_subpath(raw_ref, trusted_roots)
            if ref_match is None or ref_match[0] != canonical_path:
                return None
        canon_report = read_json_snapshot(
            canonical_path,
            context="gateway.conversation_status.subagent.canonical",
            trusted_root=run_anchor,
        )
        if (
            canon_report.load_error is not None
            or not isinstance(canon_report.payload, dict)
            or not canon_report.payload
        ):
            return None
        payload = canon_report.payload
    if payload.get("id") != task_id:
        return None
    expected_owner = str(owner_id or getattr(thread, "owner_id", "") or "").strip()
    canonical_owner = str(payload.get("owner") or "").strip()
    if canonical_owner and expected_owner and canonical_owner != expected_owner:
        return None
    attrs = payload.get("attributes")
    if not isinstance(attrs, dict):
        return None
    bound_thread = str(attrs.get("conversation_thread_id") or "").strip()
    if bound_thread != thread.thread_id and (bound_thread or not allow_unbound_thread):
        return None
    return payload


def _status_view_indexed_tasks(
    store,
    thread,
    *,
    claimed_task_id: str = "",
    subagent_workspace: Path | None = None,
    owner_home_dir: Path | None = None,
    owner_id: str = "",
) -> tuple[bool, tuple[tuple[object, dict[str, object]], ...]]:
    """读取活动链接，使用已核实的子代源状态消解终态发表与关联更新之间的时间差。"""
    # 已标记的已中断链接是停放的待续工作，不在执行：与活动集取交集后不再核读；上限只作用于其余候选。
    marked = frozenset(getattr(thread, "interrupted_task_ids", ()))
    candidates = tuple(task_id for task_id in thread.active_task_ids if task_id not in marked)
    if len(candidates) > _STATUS_VIEW_MAX_TASK_LINKS:
        return False, ()
    unsettled = False
    live_subagents: list[tuple[object, dict[str, object]]] = []
    expected_owner = owner_id or getattr(thread, "owner_id", "")
    for task_id in candidates:
        link, error = store.tasks.link_report(thread.thread_id, task_id)
        if error is not None or link is None:
            return False, ()
        if link.status in THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES:
            if task_id == claimed_task_id and link.status == "completed":
                return False, ()
            continue
        if subagent_workspace is not None and is_opaque_id(task_id, kind="run_id"):
            payload = _read_status_subagent_canonical_payload(
                task_id=task_id,
                thread=thread,
                subagent_workspace=subagent_workspace,
                owner_home_dir=owner_home_dir,
                owner_id=owner_id,
            )
            if payload is not None:
                status = str(payload.get("status") or "").strip().upper()
                if status in _LIVE_SUBAGENT_EXECUTION_STATUSES:
                    live_subagents.append((link, payload))
                    continue
                # 取消和完成先发布规范状态，再更新会话链接。仅以同 owner、无活动执行轮的已结束原代作展示判断。
                # BLOCKED 链接按设计常驻活动集，等待父代或用户处理；它不在执行，不能让状态永久停在未知。
                if (status in SUBAGENT_ENDED_STATUSES and task_id != claimed_task_id
                        and expected_owner and payload.get("owner") == expected_owner
                        and payload.get("runner_active_attempt_id") == ""):
                    continue
        unsettled = True
    return bool(live_subagents) or not unsettled, tuple(live_subagents)


def build_gateway_status_snapshot(paths, scope, config, home_root, owner, confirmed_request_ids: tuple[str, ...] = ()):
    """在视图刷新线程内读取准确会话的既有事实，不初始化 Agent、目录或索引。

    证据不完整时返回 CONVERSATION_STATUS_COVERAGE_UNKNOWN，并在 coverage_gaps 里逐项给出缺口诊断码。
    """
    gaps: list[str] = []
    token = _STATUS_COVERAGE_GAPS.set(gaps)
    try:
        result, coverage = _build_gateway_status_snapshot(
            paths, scope, config, home_root, owner, confirmed_request_ids)
    finally:
        _STATUS_COVERAGE_GAPS.reset(token)
    if coverage == "unknown":
        result = {**result, "coverage_gaps": gaps or ["STATUS_COVERAGE_UNCLASSIFIED"]}
    return result, coverage


def authenticated_control_store(config, home_root, owner):
    """按已认证的 owner 打开规范会话库，外部 owner 不继承宿主的私有目录覆盖。"""

    home = home_paths_with_owner(home_paths(home_root), resolve_owner_home(home_root, owner))
    # 只有宿主本人沿用其路径覆盖；其他 owner 的会话库由同一解析器从各自的 home 计算。
    path_config = config if owner == owner_identity_from_config(config) else None
    return owner_conversation_store_from_config(path_config, home, initialize=False)


def _build_gateway_status_snapshot(paths, scope, config, home_root, owner, confirmed_request_ids):
    scoped = fast_replace(scope, resolved_owner=owner)
    active, thread, claim = None, None, None
    task_status = {}
    background_target = None
    store_complete = True
    subagents_proven = False
    live_subagents = ()
    path_config = config if owner == owner_identity_from_config(config) else None
    home = store = None
    lineage, lineage_gap = (), "STATUS_ROOTS_STORE_UNAVAILABLE"
    background_roots = []
    try:
        home = home_paths_with_owner(home_paths(home_root), resolve_owner_home(home_root, owner))
        store = authenticated_control_store(config, home_root, owner)
        lineage, lineage_gap = status_lineage(store.threads, scoped, home)
        thread = lineage[0] if lineage else None
        store_complete = bool(lineage) or not lineage_gap
        if not store_complete:
            _note_status_gap("STATUS_THREAD_UNRESOLVED")
        if thread is not None and store_complete:
            usage = context_usage_from_thread(thread)
            metrics = getattr(thread, "model_metrics", None)
            task_status.update(
                context_usage=usage,
                compact_generation=thread.compact_generation,
                model_usage=public_model_metrics(metrics),
                model_timing=public_model_timing(metrics),
            )
            claim, claim_error = store.claims.load_report(thread.thread_id)
            if claim_error is not None:
                store_complete = False
                _note_status_gap("STATUS_CLAIM_UNREADABLE")
            elif confirmed_request_ids:
                active = _status_view_exact_active(paths, scoped, thread, claim, confirmed_request_ids)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        store_complete = False
        _note_status_gap("STATUS_STORE_UNAVAILABLE")

    if active is None:
        thread_id = thread.thread_id if thread is not None else ""
        active, active_count, active_complete, queued, queued_count, queued_complete = _snapshot_status_index(
            paths, scoped, thread_id=thread_id,
        )
    else:
        # 原请求与租约已经证明正在执行，不依赖队列重建，也不推断其它排队请求的数量。
        active_count, active_complete = 1, False
        queued, queued_count, queued_complete = None, 0, False

    if thread is not None and store_complete and active is None:
        try:
            live_claim = _claim_is_current(claim, thread.thread_id)
            target = (
                _background_target(store, claim, thread.thread_id)
                if live_claim and claim.get("reason") != "gateway_foreground_turn" else None
            )
            if target is not None:
                background_target = target
                task_status["state"] = "running"
            else:
                subagent_workspace = Path(
                    runtime_paths_for_agent(path_config, home.owner_home_dir, home)["subagent_workspace"]
                )
                store_complete, live_subagents = _status_view_indexed_tasks(
                    store,
                    thread,
                    claimed_task_id=claim.get("task_id", "") if live_claim else "",
                    subagent_workspace=subagent_workspace,
                    owner_home_dir=home.owner_home_dir,
                    owner_id=home.owner_id or getattr(thread, "owner_id", ""),
                )
                subagents_proven = store_complete
                if not store_complete:
                    _note_status_gap("STATUS_TASK_LINKS_UNSETTLED")
                elif live_subagents:
                    task_status["state"] = "running"
                    task_status["subagent_running"] = len(live_subagents)
                    first_link, first_payload = live_subagents[0]
                    goal_text = str(
                        getattr(first_link, "effective_user_prompt", "")
                        or getattr(first_link, "goal", "")
                        or first_payload.get("goal", "")
                        or ""
                    ).strip()
                    if goal_text:
                        task_status["task"] = redact_host_absolute_paths(goal_text[:160])
                    started_candidates = [
                        value
                        for value in (
                            thread_task_run_started_at(
                                link,
                                fallback=getattr(link, "created_at", 0.0) or payload.get("created_at", 0.0),
                            )
                            for link, payload in live_subagents
                        )
                        if isinstance(value, (int, float)) and value > 0 and math.isfinite(value)
                    ]
                    if started_candidates:
                        task_status["elapsed_seconds"] = max(0.0, time.time() - min(started_candidates))
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            store_complete = False
            _note_status_gap("STATUS_STORE_UNAVAILABLE")

    record = active or queued
    if active is not None:
        cancelled = active.payload.get("cancel_requested") is True
        task_status["state"] = "stopping" if cancelled else "running"
        started = _request_started_at(active.payload)
        if started > 0 and math.isfinite(started):
            task_status["elapsed_seconds"] = max(0.0, time.time() - started)
        if isinstance(progress := active.payload.get("status_message"), str):
            task_status["recent_progress"] = redact_host_absolute_paths(progress[:160])
    elif queued is not None and active_complete and active_count == 0:
        task_status.setdefault("state", "queued")
    elif active_complete and active_count == 0 and queued_complete and store_complete:
        task_status.setdefault("state", "idle")

    if store_complete:
        task_status["verbose_level"] = effective_verbose_level(thread, scope.metadata, channel=scope.channel)
    if queued_complete:
        task_status["queued_count"] = queued_count
    if record is not None:
        task_status.setdefault("task", redact_host_absolute_paths(_request_prompt(record.payload)[:160]))

    base = {"kind": "status", "status": "control", "disposition": "system_command"}
    if not (state := task_status.get("state")):
        return {**base, "ok": False, "request_id": "", "error_code": "CONVERSATION_STATUS_COVERAGE_UNKNOWN",
                "message": "当前状态证据不完整，请稍后重新查询同一会话。", "effect_outcome": "not_started"}, "unknown"

    if lineage_gap in {"", "STATUS_ROOTS_PREDECESSOR_MISSING", "STATUS_ROOTS_LINEAGE_BUDGET"} and lineage:
        try:
            background_roots, source_gap = collect_status_roots(
                store, scoped, home, path_config, lineage, lineage_gap=lineage_gap,
                max_task_links=_STATUS_VIEW_MAX_TASK_LINKS,
            )
            lineage_gap = lineage_gap or source_gap
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            lineage_gap = "STATUS_ROOTS_SOURCE_UNAVAILABLE"
    task_status["background_roots"] = background_roots
    task_status["background_roots_coverage"] = "partial" if lineage_gap else "known"
    if lineage_gap:
        task_status["background_roots_gap"] = lineage_gap
    try:
        permission = read_permission_state(home) if home is not None else None
        if permission is not None:
            task_status["permission_mode"] = f"审批 {permission['mode']}（来源 {permission['source']}）"
    except (OSError, TypeError, ValueError, RuntimeError):
        pass
    task_status["user_role"] = "管理员" if owner == OwnerIdentity.local_main() else "普通用户"
    from ..tooling.mcp_client import active_mcp_subprocess_count

    if home is not None:
        task_status["active_mcp_subprocess_count"] = active_mcp_subprocess_count(home.owner_id)
    request_id = _record_id(active) or (background_target.turn_id if background_target else "")
    status = _snapshot_task_status(state, task_status,
        details=_snapshot_status_details(
            home, store, thread, scoped, config, path_config,
            active=active, background_target=background_target, live_subagents=live_subagents,
            subagents_proven=(subagents_proven or thread is None) and store_complete and active_complete,
            thread_proven=thread is not None or not lineage_gap,
        ))
    wire_status = {key: value for key, value in asdict(status).items() if value is not None}
    wire_status.update({key: value for key, value in task_status.items() if key.startswith("background_roots_")})
    return {**base, "ok": True, "request_id": request_id,
            "message": render_conversation_task_status(status, local_host=False),
            "delivery_status": "accepted", "task_status": wire_status}, "partial"


def _snapshot_status_details(home, store, thread, scope, config, path_config, *, active,
                             background_target, live_subagents, subagents_proven, thread_proven):
    """从已认证 owner 资源读取展示字段，某个存储失败时仍保留其余类别。"""
    from ..conversation.agent_activity import open_readonly_subagent_activity
    from ..conversation.im_task_status import snapshot_im_task_status
    from .schedule_control import snapshot_monitor_counts

    details = {"monitors": None, "model_name": None, "im_task_status": None, "durable_work": None, "subagents": None}
    if home is None or store is None:
        return details
    details["monitors"] = snapshot_monitor_counts(home)
    if not thread_proven:
        return details
    active_model = ""
    if thread is not None and scope.active_model_name is not None and (active or background_target):
        active_model = scope.active_model_name(scope.resolved_owner, thread.thread_id)
    details["model_name"] = active_model or snapshot_status_model_name(config, home, thread)
    try:
        details["durable_work"] = _durable_statuses_for_thread(store, thread)
    except (OSError, TypeError, ValueError, RuntimeError):
        pass
    try:
        workspace = Path(runtime_paths_for_agent(path_config, home.owner_home_dir, home)["subagent_workspace"])
        children = open_readonly_subagent_activity(workspace)
        details["im_task_status"] = snapshot_im_task_status(home, config, store, children, thread, scope)
        request_ids = [_record_id(active), _record_id(active.linked_request) if active else ""]
        if background_target is not None:
            request_ids.extend((background_target.turn_id, background_target.task_id))
        request_ids = tuple(dict.fromkeys(item for item in request_ids if item))
        if request_ids or (live_subagents and subagents_proven):
            details["subagents"] = _snapshot_subagent_counts(children, thread, home, request_ids, live_subagents, store)
        elif subagents_proven:
            details["subagents"] = _SubagentStatusCounts(0, 0, 0, 0)
    except (OSError, TypeError, ValueError, RuntimeError, AttributeError, KeyError):
        pass
    return details


def _snapshot_subagent_counts(children, thread, home, request_ids, live_subagents, store):
    from ..conversation.agent_activity import read_conversation_subagent_runs

    def read_payload(run_id):
        if thread is None:
            return None
        return _read_status_subagent_canonical_payload(
            task_id=run_id, thread=thread, subagent_workspace=children.workspace,
            owner_home_dir=home.owner_home_dir, owner_id=home.owner_id, allow_unbound_thread=True,
        )

    runs = read_conversation_subagent_runs(
        children, store=store, owner_id=home.owner_id, request_ids=request_ids,
        live_subagents=live_subagents, read_payload=read_payload,
        workspace_absent=_spool_folder_absent(children.workspace) is True, limit=_STATUS_VIEW_MAX_TASK_LINKS,
    )
    return _count_subagent_statuses(runs) if runs is not None else None


def _snapshot_task_status(state, facts, *, details):
    """将同一组事实交给共享渲染器与 HTTP 回执。"""
    subagents = details["subagents"]
    return ConversationTaskStatus(
        state=state,
        task=str(facts.get("task") or ""),
        elapsed_seconds=float(facts.get("elapsed_seconds") or 0.0),
        queued_count=facts.get("queued_count"),
        recent_progress=str(facts.get("recent_progress") or ""),
        subagent_total=subagents.total if subagents else None,
        subagent_running=subagents.running if subagents else facts.get("subagent_running"),
        subagent_done=subagents.done if subagents else None,
        subagent_failed=subagents.other if subagents else None,
        subagent_other_labels=subagents.other_labels if subagents else (),
        model_name=details["model_name"],
        context_usage=dict(facts.get("context_usage") or {}),
        user_role=str(facts.get("user_role") or ""),
        permission_mode=str(facts.get("permission_mode") or ""),
        im_task_status=details["im_task_status"],
        compact_generation=facts.get("compact_generation"),
        verbose_level=str(facts.get("verbose_level") or ""),
        durable_work=details["durable_work"],
        monitors=details["monitors"],
        model_timing=dict(facts.get("model_timing") or {}),
        model_usage=dict(facts.get("model_usage") or {}),
        background_roots=list(facts.get("background_roots") or []),
        active_mcp_subprocess_count=facts.get("active_mcp_subprocess_count"),
    )


# LLM: 同owner监控与原线程模型累计/匿名request计时只作投影；缺指标不补零，不跨线程或owner统计，不发请求或写配置。
# 函数用途: 汇总当前请求、队列、子代理、压缩及模型等待；只统计 scope 可见的原监控，未知不伪造零数量。
def _gateway_task_status(
    base_agent: object,
    paths: GatewayPaths,
    scope: GatewayControlScope,
    active: _GatewayRequestRecord | None,
    leases: ExitStack,
) -> ConversationTaskStatus:
    from ..tooling.mcp_client import active_mcp_subprocess_count
    from .schedule_control import monitor_counts

    queued = [
        record
        for record in _matching_requests(paths.inbox, scope)
        if not _request_is_detached(record)
    ]
    selected = active or (min(queued, key=lambda item: _request_timestamp(item.payload)) if queued else None)
    live_request = active.linked_request if active is not None else None
    display_selected = live_request or selected
    payload = display_selected.payload if display_selected is not None else _scope_request_payload(scope)
    if display_selected is None and scope.resolved_owner is not None:
        owner_agent = _idle_status_owner_agent(base_agent, scope)
    else:
        owner_agent = _request_agent_or_base(base_agent, payload, paths, leases)
    compact_generation, verbose_level = _conversation_profile(owner_agent, payload, client=scope.metadata)
    from .status_projection import status_display_facts

    facts = status_display_facts(owner_agent, scope=scope)
    subagents = (
        _subagent_status(owner_agent, [_record_id(active), _record_id(live_request)])
        if active is not None
        else _SubagentStatusCounts(0, 0, 0, 0)
    )
    state = "idle"
    if active is not None:
        if bool(payload.get("cancel_requested")):
            state = "stopping"
        elif _control_record_is_executing(owner_agent, active, subagents):
            state = "running"
        elif queued:
            state = "queued"
    elif queued:
        state = "queued"
    is_executing = state in {"running", "stopping"}
    started_at = _request_started_at(payload) if is_executing else 0.0
    progress_request_id = _record_id(live_request or active)
    owner_id = None
    if scope.resolved_owner is not None:
        root = getattr(getattr(base_agent, "home_paths", None), "root", None)
        if root is not None:
            owner_id = resolve_owner_home(root, scope.resolved_owner).owner_id
    return ConversationTaskStatus(
        state=state,
        task=_request_prompt(display_selected.payload) if display_selected is not None else "",
        elapsed_seconds=max(0.0, time.time() - started_at) if started_at else 0.0,
        queued_count=len(queued),
        recent_progress=_recent_progress(paths, progress_request_id) if is_executing else "",
        subagent_total=subagents[0],
        subagent_running=subagents[1],
        subagent_done=subagents[2],
        subagent_failed=subagents[3],
        subagent_other_labels=subagents.other_labels,
        model_name=_status_model_name(owner_agent, idle=display_selected is None, scope=scope),
        compact_generation=compact_generation,
        context_usage=facts["context_usage"],
        user_role=facts["user_role"],
        permission_mode=facts["permission_mode"],
        im_task_status=facts["im_task_status"],
        verbose_level=verbose_level,
        durable_work=_named_durable_statuses(owner_agent, scope),
        quarantined_wakes=_quarantined_wake_count(owner_agent),
        monitors=monitor_counts(owner_agent, scope) if owner_agent is not None else {"unavailable": True},
        model_timing=facts['model_timing'],
        model_usage=facts['model_usage'],
        background_roots=_session_background_roots(owner_agent, scope),
        active_mcp_subprocess_count=active_mcp_subprocess_count(owner_id) if owner_id else None,
    )


def _session_background_roots(owner, scope, *, include_current=False):
    """只投影认证会话的后台活动记录，线程与进程事实沿原只读口。"""
    from ..conversation.background_process_view import list_background_processes

    try:
        store = owner.conversation_store
        threads, lineage_complete = _session_stop_threads(store, scope)
        threads = threads if include_current else threads[1:]
        if not threads:
            return []
        by_id = {thread.thread_id: thread for thread in threads}
        roots = []

        # lineage_complete=False 表示更早的前任已被删除/归档，列出的是仍可核验那一段链上的后台根。
        def add(thread, kind, started_at, run_id):
            roots.append({"thread_id": thread.thread_id, "title": thread.title,
                          "kind": kind, "started_at": background_started_at(started_at),
                          "run_ids": [run_id] if run_id else [],
                          "lineage_complete": lineage_complete})

        for thread in threads:
            links, errors, execution = _control_conversation_links_snapshot(store, thread.thread_id)
            if not errors:
                active = _root_control_links(owner, _control_active_conversation_links(
                    store, thread.thread_id, links, execution=execution, include_detached=True,
                ))
                for link in active:
                    add(thread, "main", thread_task_run_started_at(link, fallback=link.created_at), link.task_id)
            claim, claim_error = store.claims.load_report(thread.thread_id)
            authority = claim.get("runtime_authority") if not claim_error and _claim_is_current(claim, thread.thread_id) else None
            if isinstance(authority, dict) and claim.get("claim_id") == authority.get("claim_id"):
                turn_id = authority.get("invocation_run_id")
                dispatch = store.session_tasks.load(authority["task_id"]) if authority.get("task_id") else None
                kind = ("dispatch" if dispatch and dispatch.status == "accepted" and dispatch.target_thread_id == thread.thread_id
                        and dispatch.conversation_request_id == turn_id else "wake")
                add(thread, kind, claim.get("started_at"), authority.get("run_id") or turn_id)
        home = owner.home_paths
        projected = list_background_processes(home.owner_home_dir, active_only=True, expected_owner_id=home.owner_id)
        for row in projected["items"]:
            thread = by_id.get(row["thread_id"])
            if thread is not None and row["alive"]:
                add(thread, "process", row["started_at"], row["run_id"] or row["session_id"])
        return roots
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return []


# LLM: 只数本 owner 结案目录里的文件（store.wakes.attempts.quarantined_count，不读内容、不含归档）；读不到会话存储时按 0，
#   /status 不能因为这一行统计失败而整体失败。
# 函数用途: 给 /status 取本 owner 已结案、不再自动领取的后台唤醒条数。
def _quarantined_wake_count(owner_agent: object) -> int:
    try:
        return int(owner_agent.conversation_store.wakes.attempts.quarantined_count())
    except Exception:  # noqa: BLE001 - 状态面尽力统计
        return 0


# LLM: 活跃工作片只读实际冻结模型名投影；空闲读取 canonical thread 选择，未绑定才读未来默认；不初始化 backend。
# 函数用途: /status 区分“本轮仍使用原模型”和“下一轮已选择新模型”，不会串到其他会话或暴露密钥。
def _status_model_name(owner_agent: object, *, idle: bool, scope: GatewayControlScope | None = None) -> str:
    config = getattr(owner_agent, "config", None)
    if getattr(owner_agent, "home_paths", None) is not None:
        from ..settings.model_profiles import selected_model_config
        from ..settings.model_scope import active_thread_model_name
        from ..settings.thread_model_selection import thread_model_config

        try:
            store = getattr(owner_agent, "conversation_store", None)
            thread = _conversation_thread_for_scope(store, scope) if store is not None and scope is not None else None
            if thread is not None:
                live_name = active_thread_model_name(owner_agent, thread.thread_id) if not idle else ""
                if live_name:
                    return live_name
                config = thread_model_config(owner_agent, thread.thread_id)
            elif idle:
                config = selected_model_config(owner_agent)
        except (ValueError, OSError, TypeError):
            return "当前模型配置不可用"
    return str(getattr(config, "model_name", "") or "")


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 整理具名耐久任务状态，供用户控制查询使用。
def _named_durable_statuses(
    owner_agent: object,
    scope: GatewayControlScope,
) -> tuple[NamedConversationWorkStatus, ...]:
    try:
        store = owner_agent.conversation_store
        thread = _conversation_thread_for_scope(store, scope)
        return _durable_statuses_for_thread(store, thread, read_only=False)
    except Exception:
        return ()


def _durable_statuses_for_thread(store, thread, *, read_only=True):
    if thread is None:
        return ()
    if read_only:
        goals, error = store.goals.list_report(thread.thread_id)
        if error is not None:
            raise DataCorruptionError("会话 Goal 记录不可读")
    else:
        goals = store.goals.list(thread.thread_id)
    items: list[NamedConversationWorkStatus] = []
    for goal in goals:
        name = str(getattr(goal, "name", "") or "").strip()
        status = str(getattr(goal, "status", "") or "").strip().lower()
        if not name or status == "complete":
            continue
        items.append(
            NamedConversationWorkStatus(
                kind="goal",
                name=name,
                status=_named_work_status_label(status),
                elapsed_seconds=float(store.goal_clock.current_time_seconds(goal)),
            )
        )
    return tuple(
        sorted(
            items,
            key=lambda item: (item.kind, item.name.casefold()),
        )
    )


# LLM: Gateway控制定位/投影；身份与目标仅取原结构化事实，写入和停止沿原锁/取消链，联测会话控制。
# 函数用途: 将具名工作状态码转换为展示标签，不反向驱动状态机。
def _named_work_status_label(status: str) -> str:
    return {
        "active": "运行中",
        "preparing": "准备中",
        "paused": "已暂停",
        "blocked": "已阻塞",
        "usage_limited": "额度受限",
        "budget_limited": "时长或预算已到",
        "interrupted": "已停止",
    }.get(status, status or "未知")


# LLM: 持久任务只表示可恢复会话状态，不能证明执行者仍在运行。
# 函数用途:只按 processing 记录、活跃子代理和持久执行台账判断当前任务是否真在运行。
def _control_record_is_executing(
    owner_agent: object,
    active: _GatewayRequestRecord,
    subagents: tuple[int, int, int, int],
) -> bool:
    if active.target_kind == "request" or active.linked_request is not None:
        return True
    if subagents[1] > 0:
        return True
    thread_id = str(active.payload.get("conversation_thread_id") or "").strip()
    task_id = _record_id(active)
    if not thread_id or not task_id:
        return True
    try:
        from ..conversation.task_promotion import conversation_task_execution_state

        execution = conversation_task_execution_state(
            owner_agent.conversation_store,
            thread_id,
            task_id,
        )
    except Exception:
        return True
    if execution.get("state_available") is not True:
        return True
    return execution.get("running") is True


# LLM: 所有者解析复用请求工作者失败关闭的多用户边界。
# 函数用途:按请求身份取得与真实执行相同的 owner-scoped agent。
def _request_agent(base_agent: object, payload: dict[str, object]):
    from .request_worker import _resolve_request_agent

    return _resolve_request_agent(base_agent, payload)


# LLM: 已绑定控制作用域携带操作回执准备前选定的所有者身份；准确恢复必须使用它，不可重跑可能变化的路由配置。
# 函数用途: 为首次控制请求冻结 owner；已有回执恢复时保留其中已经固定的 owner。
def bind_gateway_control_scope_owner(
    base_agent: object,
    scope: GatewayControlScope,
) -> GatewayControlScope:
    if scope.resolved_owner is not None:
        return scope
    from .request_worker import _resolve_request_owner_identity

    owner = _resolve_request_owner_identity(base_agent, _scope_request_payload(scope))
    return fast_replace(scope, resolved_owner=owner)


# LLM: 基于作用域的控制优先用持久所有者身份；原始通道事实只在持久控制回执创建前查询一次。
# 函数用途: 按控制作用域取得唯一 Agent，确保配置变化后仍回到原 owner 对账。
def _request_agent_for_scope(base_agent: object, scope: GatewayControlScope):
    if scope.resolved_owner is None:
        return _request_agent(base_agent, _scope_request_payload(scope))
    from .request_worker import _resolve_request_agent_for_owner

    return _resolve_request_agent_for_owner(base_agent, scope.resolved_owner)


def _idle_status_owner_agent(base_agent: object, scope: GatewayControlScope):
    owner = scope.resolved_owner
    if (owner.provider, owner.owner_kind) == ("local", "user"):
        from .request_worker import _resolve_loaded_request_agent_for_owner

        # 无原受理回执时只读取已经加载的普通作用域；已有注册和身份不可核验都保留未知。
        try:
            root = getattr(getattr(base_agent, "home_paths", None), "root", None)
            if root is not None and managed_local_user_id(root, owner) is None:
                return _resolve_loaded_request_agent_for_owner(base_agent, owner)
        except Exception:
            return None
        return None
    try:
        return _request_agent_for_scope(base_agent, scope)
    except Exception:
        return base_agent


# LLM: 空闲所有者无法实例化时，只读状态可降级展示基础模型事实。
# 函数用途:状态查询尽量解析 owner；失败时只返回基础 agent，不扩大写权限。
def _request_agent_or_base(base_agent: object, payload: dict[str, object], paths: GatewayPaths, leases: ExitStack):
    if MANAGED_BUSINESS_INGRESS_KEY in payload:
        from .request_worker import _resolve_request_agent

        # 状态查询只借已验证的常驻受管实例，冷启动或失效时只显示同一请求已有的事实。
        try:
            return _resolve_request_agent(base_agent, payload, leases, managed_paths=paths, managed_ready_only=True)
        except Exception:
            return None
    try:
        return _request_agent(base_agent, payload)
    except Exception:
        return base_agent


# LLM: 线程模型档案与普通会话历史必须沿同一结构化通道绑定解析。
# 函数用途:读取当前会话已压缩次数和过程显示档位；未知时明确省略。
def _conversation_profile(agent: object, payload: dict[str, object], *, client=None) -> tuple[int | None, str]:
    conversation = payload.get("conversation")
    if not isinstance(conversation, dict):
        return None, ""
    store = getattr(agent, "conversation_store", None)
    if store is None:
        return None, ""
    try:
        thread = store.threads.resolve(
            channel=str(conversation.get("channel") or ""),
            channel_conversation_id=str(conversation.get("channel_conversation_id") or ""),
            channel_user_id=str(conversation.get("channel_user_id") or ""),
        )
    except Exception:
        return None, ""
    if thread is None:
        return 0, "stream" if conversation.get("channel") == "feishu" else "off"
    return int(getattr(thread, "compact_generation", 0) or 0), effective_verbose_level(thread, payload if client is None else client, channel=str(conversation.get("channel") or ""))


# LLM: 子代理数量只从持久父级及根身份统计，不从流式对话正文推断。
#   异常细分只用 conversation.agent_activity.subagent_display_label（转调 runner_display_projection，与 TUI 名册同一权威），
#   不读正文。
# 函数用途:统计当前主请求派生子代理的运行、完成和异常数量，并把异常按界面标签细分。
def _subagent_status(agent: object, request_ids: list[str]) -> _SubagentStatusCounts:
    selected_ids = list(dict.fromkeys(item for item in request_ids if item))
    if not selected_ids:
        return _SubagentStatusCounts(0, 0, 0, 0)
    by_ids = getattr(getattr(agent, "subagents", None), "list_runs_by_ids_report", None)
    try:
        request_run_ids = {
            run_id
            for request_id in selected_ids
            for run_id in agent.subagent_run_ids_for_request(request_id)
        }
        # 已由请求索引选出精确 id；只回读这些 canonical run，不为状态轮询深拷贝全部历史。
        if callable(by_ids):
            report = by_ids(sorted(request_run_ids))
            if report.load_errors:
                raise DataCorruptionError("子代理状态投影不可用")
            tasks = report.runs
        else:
            tasks = agent.subagents.list_runs()
    except Exception as error:
        if callable(by_ids):
            raise DataCorruptionError("子代理状态投影不可用") from error
        return _SubagentStatusCounts(0, 0, 0, 0)
    return _count_subagent_statuses([task for task in tasks if str(getattr(task, "id", "") or "") in request_run_ids])


def _count_subagent_statuses(related) -> _SubagentStatusCounts:
    from ..conversation.agent_activity import subagent_display_label

    statuses = [str(getattr(task, "status", "") or "").upper() for task in related]
    running = sum(status in _ACTIVE_SUBAGENT_STATUSES for status in statuses)
    done = sum(status in _DONE_SUBAGENT_STATUSES for status in statuses)
    labels = Counter(
        subagent_display_label(task)
        for task, status in zip(related, statuses)
        if status not in _ACTIVE_SUBAGENT_STATUSES and status not in _DONE_SUBAGENT_STATUSES
    )
    other_labels = tuple(sorted(labels.items(), key=lambda item: (-item[1], item[0])))
    return _SubagentStatusCounts(len(related), running, done, max(0, len(related) - running - done), other_labels)


# LLM: /status 只读取最新 typed 等待/终态/内容事件及更新时间；started 不证明仍执行，正文不得参与裁决。
# 函数用途: 从原 chunk 显示最近的真实阶段和更新时间，避免旧开始事件冒充当前运行。
def _recent_progress(paths: GatewayPaths, request_id: str) -> str:
    if not request_id:
        return ""
    rows = _tail_json_rows(gateway_chunk_path(paths, request_id))
    for row in reversed(rows):
        if row.get("kind") in {"model_delta", "model_draft", "assistant_commentary"}:
            return "模型已返回内容，等待后续状态更新"
        progress = row.get("progress")
        if not isinstance(progress, dict):
            continue
        kind = str(row.get("kind") or "")
        phase = str(progress.get("phase") or "")
        updated = str(row.get("updated_at") or "")
        suffix = "（最近更新 " + updated + "）" if updated else "（更新时间未知）"
        if kind == "model_liveness":
            return "等待模型响应" + suffix
        if kind != "tool_progress":
            continue
        if phase == "running":
            return "等待工具结果，已等待 " + str(progress.get("elapsed_seconds", 0)) + " 秒" + suffix
        if phase == "finished":
            return ("一个步骤失败，等待后续状态" if progress.get("ok") is False else "刚完成一个执行步骤") + suffix
        if phase == "interrupted":
            return "正在停止" + suffix
        if phase == "started":
            return "步骤已开始，等待当前状态更新" + suffix
    return "正在处理（尚无当前进度）"


# LLM: 尾部读取以字节数限制，防止 /status 把无界流文件全部载入内存。
# 函数用途:读取进度文件末尾至多 64 KiB 的 JSON 行。
def _tail_json_rows(path: Path, max_bytes: int = 64 * 1024) -> list[dict[str, object]]:
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - max_bytes))
            data = handle.read(max_bytes)
    except OSError:
        return []
    text = data.decode("utf-8", "replace")
    if size > max_bytes and "\n" in text:
        text = text.split("\n", 1)[1]
    rows: list[dict[str, object]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


# LLM: 合成空闲状态事实与 /ask 保持同一所有者及会话结构。
# 函数用途:没有活跃请求时，根据控制请求身份构造只读会话定位信息。
def _scope_request_payload(scope: GatewayControlScope) -> dict[str, object]:
    # `/ask` and control commands must resolve the same owner for every
    # channel, including trusted local/CLI channels.  The authenticated scope
    # wins over optional message metadata so callers cannot redirect a control
    # command into another owner.
    metadata = {
        **dict(scope.metadata),
        "user_id": scope.user_id,
        "channel": scope.channel,
    }
    return {
        "user_id": scope.user_id,
        "metadata": metadata,
        "conversation": {
            **_control_scope_binding_fields(scope),
            "canonical_user_id": scope.user_id,
        },
    }


# LLM: 非会话控制的 Gateway 服务也必须复用同一 owner 裁决；调用方只能传入已认证的 GatewayControlScope。
# 函数用途: 为记忆、历史等薄客户端服务解析与普通请求完全相同的 owner-scoped Agent。
def resolve_gateway_scope_agent(base_agent: object, scope: GatewayControlScope):
    return _request_agent_for_scope(base_agent, scope)


# LLM: 被动磁盘投影与活动请求共用认证所有者裁决，但不得构造Agent；调用方只能凭返回身份定位所有者家目录，
# 不能根据通道正文或文件系统发现选择其他所有者。
# 函数用途: 只解析当前控制请求对应的精确 owner，不加载模型和运行时。
def resolve_gateway_scope_owner(
    base_agent: object,
    scope: GatewayControlScope,
):
    from .request_worker import _resolve_request_owner_identity

    if scope.resolved_owner is not None:
        return scope.resolved_owner
    return _resolve_request_owner_identity(base_agent, _scope_request_payload(scope))


# LLM: root仅取原宿主home_paths/config，owner只取认证scope；缺根失败关闭，不从正文、cwd或owner队列反推宿主根。
# 函数用途: 把Gateway即时投递交给共用工具和原资产事务，不创建模型Agent。
def _execute_gateway_delivery_control(agent, command, scope):
    from ..conversation.control_delivery_command import execute_delivery_control
    from ..user_space.owner_resolver import resolve_owner_home

    root = (getattr(getattr(agent, "home_paths", None), "root", None)
            or getattr(getattr(agent, "config", None), "my_agent_home", None))
    if not root:
        return ConversationControlResult("delivery", False, "宿主根目录尚未就绪。", error_code="HOST_NOT_READY")
    owner = resolve_owner_home(root, resolve_gateway_scope_owner(agent, scope))
    return execute_delivery_control(owner.root, owner.owner_id, command)


# LLM: TUI/Web passive status reads follow 会话运行时 residency: loaded owners
# are queried in memory and cold owners stay cold. This function never records
# activity or constructs an Agent; callers must not use it for writes/controls.
# 函数用途: 只为状态轮询查找已经加载的用户 Agent，避免空闲客户端把 Gateway 拖进反复初始化。
def resolve_loaded_gateway_scope_agent(
    base_agent: object,
    scope: GatewayControlScope,
):
    from .request_worker import _resolve_loaded_request_agent_for_owner

    owner = resolve_gateway_scope_owner(base_agent, scope)
    return _resolve_loaded_request_agent_for_owner(base_agent, owner)


# LLM: 请求身份只取自已认领记录或其文件名。
# 函数用途:读取请求记录的稳定 id。
def _record_id(record: _GatewayRequestRecord | None) -> str:
    if record is None:
        return ""
    path_stem = record.path.stem if record.path is not None else ""
    return str(record.payload.get("id") or record.payload.get("request_id") or path_stem)


# LLM: 时间排序只使用持久队列或租约字段，缺失时回退为零。
# 函数用途:取得请求排序时间。
def _request_timestamp(payload: dict[str, object]) -> float:
    for key in ("lease_started_at", "created_at", "submitted_at"):
        try:
            if value := float(payload.get(key) or 0.0):
                return value
        except (TypeError, ValueError):
            continue
    return 0.0


# LLM: 已用时从已认领租约开始计算，不读用户可控的提示元数据。
# 函数用途:取得任务实际开始时间。
def _request_started_at(payload: dict[str, object]) -> float:
    try:
        return float(payload.get("lease_started_at") or payload.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        return 0.0


# LLM: 状态只暴露有界用户提示，排除内部注入和工具计划。
# 函数用途:读取用户提交的任务正文。
def _request_prompt(payload: dict[str, object]) -> str:
    return str(payload.get("prompt") or payload.get("goal") or "").strip()


__all__ = [
    "GatewayControlScope",
    "execute_gateway_conversation_control",
    "reconcile_gateway_steer_delivery",
    "request_gateway_memory_curator_lifecycle",
    "resolve_gateway_scope_owner",
    "resolve_gateway_scope_agent",
    "resolve_loaded_gateway_scope_agent",
    "steer_active_conversation_if_running",
]
