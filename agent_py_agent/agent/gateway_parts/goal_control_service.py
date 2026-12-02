# LLM: Goal 只控制后续调度；显式控制沿原 revision CAS 标记 user_control，暂停、清除不取消当前执行或关闭资源。
# 模块用途: 维护 owner/thread 内的目标、来源与自动续跑开关，和回合中断、资源停止分别处理。
from __future__ import annotations

"""Persistent `/goal` lifecycle operations for one exact owner conversation.

LLM: This module owns goal lifecycle semantics only; adapter routing and generic task control stay in
``control_service``. Goal mutations must remain owner/thread scoped and transition-guarded.

模块用途: 集中处理持续目标的查看、创建、修改、暂停、恢复和清除，避免 Gateway 主控制器长成一大段分支。
"""

from collections.abc import Callable
from dataclasses import dataclass

from ..conversation.control_commands import (
    ConversationControlCommand,
    ConversationControlResult,
)
from ..conversation.goal_prompting import objective_updated_prompt
from ..conversation.goal_runtime import raise_goal_continuation_wake
from ..tooling.mcp_surface import HOST_TOOL_SURFACE_KEY, recorded_surface
from .ask_surface import current_ask_surface


# LLM: 携带已裁决 owner/thread、目录与副作用回调；initial 目录仅可用于新建空闲 Goal，不从文字解析。
# 类用途: 携带目标状态和恢复所需的可信会话、存储能力，不授予回合或资源停止能力。
@dataclass(frozen=True)
class GoalControlRequest:
    owner_agent: object
    store: object
    thread: object
    command: ConversationControlCommand
    scope: object
    resume_registry: Callable[[str], None]
    initial_cwd: str = ""
    initial_workspace_roots: tuple[str, ...] = ()


# LLM: 编号和名称共用同一目标选择与转换锁；不能把命名 Goal 清除路由为任务资源停止。
# 函数用途: 在当前会话内变更目标定义和自动续跑状态，保持一条权威控制路径。
def execute_goal_control_operation(request: GoalControlRequest) -> ConversationControlResult:
    """Apply one parsed `/goal` operation under the thread's goal transition lock."""
    thread_id = str(getattr(request.thread, "thread_id", "") or "")
    operation = request.command.operation or "view"
    with request.store.goals.transition_guard(thread_id):
        goals = request.store.goals.list(thread_id)
        if operation == "view":
            return _goal_view_result(goals)
        if operation == "create":
            return _create_goal(request)
        current, selection_error = _selected_goal(goals, request.command.name)
        if selection_error:
            return ConversationControlResult("goal", False, selection_error)
        if current is None:
            return ConversationControlResult("goal", False, "当前没有可操作的持续目标。")
        handlers = {
            "edit": _edit_goal,
            "pause": _pause_goal,
            "resume": _resume_goal,
            "clear": _clear_goal,
        }
        handler = handlers.get(operation)
        if handler is None:
            return ConversationControlResult(
                "goal",
                False,
                request.command.usage or "不支持的 /goal 操作。",
            )
        return handler(request, current)


# LLM: Goal 沿原任务绑定；可选选包 pending 仅用于真正新链接，资格读取无模型/正文 I/O，不为旧任务补选。
# 函数用途: 给当前工作建立持续目标；空闲时建立根任务，已有未结束目标则提示修改。
def _create_goal(request: GoalControlRequest) -> ConversationControlResult:
    scope = request.scope
    if any(goal.status != "complete" for goal in request.store.goals.list(request.thread.thread_id)):
        return ConversationControlResult("goal", False, "当前代理已有未结束目标；请修改它或先完成/清除。", error_code="GOAL_STATE_CONFLICT")
    from .control_service import _active_conversation_task

    active = _active_conversation_task(request.owner_agent, scope, ordinary_only=True)
    task_id = str(active.payload.get("id") or "") if active is not None else ""
    if not task_id and request.initial_cwd:
        request.store.threads.bind_channel({
            "thread_id": request.thread.thread_id,
            "canonical_user_id": scope.user_id,
            "channel": scope.channel,
            "channel_conversation_id": scope.conversation_id,
            "channel_user_id": scope.user_id,
            "cwd": request.initial_cwd,
            "runtime_workspace_roots": request.initial_workspace_roots,
            "initialize_workspace": True,
        })
    # 经 /ask 送达的 /goal 命令沿本次 /ask 已校验并绑定的 X-Surface 声明冻结接入面，续跑按它绑定；/control 不声明接入面，
    #   通用接入面不写此键。不读命令正文或请求体。
    surface = recorded_surface(current_ask_surface())
    try:
        goal = request.store.goals.create(
            {
                "thread_id": request.thread.thread_id,
                "objective": request.command.value,
                "name": request.command.name,
                **({"task_id": task_id} if task_id else {}),
                "duration_seconds": request.command.duration_seconds,
                "metadata": {
                    "channel": str(getattr(scope, "channel", "") or ""),
                    "conversation_id": str(getattr(scope, "conversation_id", "") or ""),
                    "created_by": str(getattr(scope, "user_id", "") or ""),
                    **({HOST_TOOL_SURFACE_KEY: surface} if surface else {}),
                },
            }
        )
    except ValueError as exc:
        return ConversationControlResult("goal", False, str(exc), error_code="GOAL_INVALID_REQUEST")
    from ..capability.package_selection_scope import new_task_capability_selection

    selection = new_task_capability_selection(request.owner_agent, workspace_root=(request.initial_cwd or None))
    request.store.tasks.bind(
        {
            "thread_id": request.thread.thread_id,
            "task_id": goal.task_id,
            "goal": goal.objective,
            "status": "active",
            "work_kind": "goal",
            "work_name": goal.name,
            "duration_seconds": goal.duration_seconds,
            "cancellation_scope": "foreground",
        },
        **({"capability_selection": selection} if selection is not None else {}),
    )
    request.owner_agent.local_store.task_registry.register_task(
        goal.task_id,
        status="running",
        goal=goal.objective,
        user_id=str(getattr(scope, "user_id", "") or ""),
    )
    _raise_goal_wake(request.store, goal, scope)
    return ConversationControlResult(
        "goal",
        True,
        (
            f"Goal“{goal.name}”已开始。"
            if goal.name
            else f"持续目标已开始：{goal.objective}"
        ),
        request_id=goal.task_id,
    )


# LLM: 沿原 Goal revision CAS 修改目标，标明 user_control；不改变 goal/task 或 workspace 身份，旧模型收口必须使用旧 revision。
# 函数用途: 保存用户修改的目标及来源，再同步任务显示说明，避免旧执行完成新目标。
def _edit_goal(request: GoalControlRequest, current: object) -> ConversationControlResult:
    updated = request.store.goals.update(
        {
            "thread_id": request.thread.thread_id,
            "goal_id": current.goal_id,
            "objective": request.command.value,
            "expected_revision": current.revision,
            "transition_source": "user_control",
            "status": current.status,
            "expected_status": current.status,
        }
    )
    if updated is None:
        return _goal_race_result()
    request.store.tasks.update_goal({"task_id": current.task_id, "goal": request.command.value})
    request.owner_agent.local_store.task_registry.update_task_description(
        current.task_id,
        request.command.value,
    )
    request.store.guidance.append(
        {
            "target_type": "task",
            "target_id": current.task_id,
            "message": objective_updated_prompt(updated),
            "sender": "goal",
            "priority": "urgent",
            "metadata": {"goal_id": updated.goal_id, "kind": "goal_objective_updated"},
        }
    )
    if updated.status == "active":
        _raise_goal_wake(request.store, updated, request.scope)
    return ConversationControlResult(
        "goal",
        True,
        f"持续目标已修改：{request.command.value}",
        request_id=current.task_id,
    )


# LLM: paused 只撤销后续 Goal 自动调度，不能改任务状态、取消 claim、发中断或关闭资源。
# 函数用途: 暂停目标驱动的自动续跑，让已开始的模型与工具执行链继续完成当前回合。
def _pause_goal(request: GoalControlRequest, current: object) -> ConversationControlResult:
    if current.status == "paused":
        return ConversationControlResult(
            "goal",
            True,
            "持续目标已经暂停。",
            request_id=current.task_id,
        )
    if current.status != "active":
        return ConversationControlResult(
            "goal", False, f"当前目标状态为 {current.status}，不能暂停。", request_id=current.task_id
        )
    updated = _transition_goal(request, current, "paused")
    if updated is None:
        return _goal_race_result()
    return ConversationControlResult(
        "goal",
        True,
        "目标自动续跑已暂停；当前回合和已启动的任务资源继续运行。",
        request_id=current.task_id,
    )


# LLM: 精确显式 resume 可修复旧共享任务绑定；同时清理无进展计数/原因及旧提示，再按原 Goal 身份发布 wake。
# 函数用途: 恢复持久目标；不会因表面 active 就跳过已丢失的任务接续，也不会偷偷挑选多目标。
def _resume_goal(request: GoalControlRequest, current: object) -> ConversationControlResult:
    if current.status not in {"active", "paused", "blocked", "usage_limited"}:
        return ConversationControlResult(
            "goal", False, f"当前目标状态为 {current.status}，不能恢复。", request_id=current.task_id
        )
    from ..conversation.goal_recovery import prepare_goal_resume

    try:
        current = prepare_goal_resume(request.owner_agent, request.store, current)
    except ValueError as exc:
        return ConversationControlResult("goal", False, str(exc), request_id=current.task_id)
    updated = _transition_goal(request, current, "active")
    if updated is None:
        return _goal_race_result()
    if updated.status != "active":
        return ConversationControlResult(
            "goal",
            False,
            "这个 Goal 的时长或预算已经用完，不能继续运行。",
            request_id=current.task_id,
        )
    request.store.tasks.update_status({"task_id": current.task_id, "status": "active"})
    request.resume_registry(current.task_id)
    from ..conversation.goal_progress_fuse import reset_goal_progress_fuse
    from ..conversation.host_notices import clear_host_notices

    reset_goal_progress_fuse(request.store, current.thread_id, clear_reason=True)
    clear_host_notices(request.store, current.thread_id, "goal_continuation")
    _raise_goal_wake(request.store, updated, request.scope)
    return ConversationControlResult(
        "goal",
        True,
        "持续目标已恢复。",
        request_id=current.task_id,
    )


# LLM: 清除仅删除 Goal overlay，不取消当前回合或子树；资源停止须走独立任务控制。
# 函数用途: 移除持续目标，保留当前执行、普通对话和已有工作。
def _clear_goal(request: GoalControlRequest, current: object) -> ConversationControlResult:
    deleted = request.store.goals.delete(
        request.thread.thread_id,
        expected_goal_id=current.goal_id,
    )
    if deleted is None:
        return _goal_race_result()
    return ConversationControlResult(
        "goal",
        True,
        "持续目标已清除；当前执行和普通对话记录保留。",
        request_id=current.task_id,
    )


# LLM: Goal 状态同时核对 goal-id、status 和 revision；user_control 是结构化控制入口的事实，不能从目标正文推导。
# 函数用途: 在原事务切换目标状态并记录用户控制来源，拒绝过期控制器。
def _transition_goal(request: GoalControlRequest, current: object, status: str):
    return request.store.goals.update(
        {
            "thread_id": request.thread.thread_id,
            "goal_id": current.goal_id,
            "status": status,
            "expected_status": current.status,
            "expected_revision": current.revision,
            "transition_source": "user_control",
        }
    )


# LLM: Concurrent transition conflicts are explicit and never silently retried against a newer goal.
# 函数用途: 返回目标刚被其他执行修改时的统一提示。
def _goal_race_result() -> ConversationControlResult:
    return ConversationControlResult("goal", False, "目标刚刚发生变化，请重试。")


# LLM: View renders only public goal fields and never leaks workspace paths or internal wake records.
# 函数用途: 把当前持续目标整理成用户可读的状态文字。
def _goal_view_result(goals: list[object]) -> ConversationControlResult:
    visible = [
        goal
        for goal in goals
        if str(getattr(goal, "status", "") or "") != "complete"
    ]
    if not visible:
        return ConversationControlResult("goal", True, "当前没有持续目标。")
    if len(visible) > 1:
        lines = ["当前 Goal："]
        for goal in sorted(
            visible,
            key=lambda item: float(getattr(item, "created_at", 0.0) or 0.0),
        ):
            name = str(getattr(goal, "name", "") or "").strip() or "未命名"
            status = str(getattr(goal, "status", "") or "")
            lines.append(f"- {name}｜{_GOAL_STATUS_LABELS.get(status, status)}｜{goal.goal_id}")
        lines.append("精确操作：/goal 名称或目标编号 pause|resume|clear")
        return ConversationControlResult("goal", True, "\n".join(lines))
    goal = visible[0]
    status = str(getattr(goal, "status", "") or "")
    objective = str(getattr(goal, "objective", "") or "")
    time_used = max(0, int(getattr(goal, "time_used_seconds", 0) or 0))
    tokens_used = max(0, int(getattr(goal, "tokens_used", 0) or 0))
    token_budget = getattr(goal, "token_budget", None)
    name = str(getattr(goal, "name", "") or "").strip()
    lines = [f"持续目标：{objective}", f"状态：{_GOAL_STATUS_LABELS.get(status, status)}", f"编号：{goal.goal_id}"]
    if name:
        lines.insert(0, f"名称：{name}")
    if time_used:
        lines.append(f"已用时间：{time_used} 秒")
    if token_budget is not None:
        lines.append(f"Token：{tokens_used}/{int(token_budget)}")
    return ConversationControlResult(
        "goal",
        True,
        "\n".join(lines),
        request_id=str(getattr(goal, "task_id", "") or ""),
    )


_GOAL_STATUS_LABELS = {
    "active": "运行中",
    "paused": "已暂停",
    "blocked": "已阻塞",
    "usage_limited": "使用额度受限",
    "budget_limited": "目标预算已用完",
    "complete": "已完成",
}


# LLM: 选择仅来自当前 thread 的精确编号或名称，含糊时返回错误，不按更新时间猜。
# 函数用途: 从当前目标中选中用户要操作的一条；旧无名冲突也可通过编号处理。
def _selected_goal(goals: list[object], name: str) -> tuple[object | None, str]:
    unfinished = [
        goal
        for goal in goals
        if str(getattr(goal, "status", "") or "") != "complete"
    ]
    if name:
        matching = [
            goal
            for goal in unfinished
            if goal.goal_id == name or str(getattr(goal, "name", "") or "").casefold() == name.casefold()
        ]
        if len(matching) > 1:
            return None, "同名 Goal 状态冲突，请先用 /status 核对。"
        return (matching[0], "") if matching else (None, "")
    if len(unfinished) > 1:
        return None, "当前有多个 Goal，请用 /goal 名称或目标编号 pause|resume|clear 指定一个。"
    return (unfinished[0], "") if unfinished else (None, "")


# LLM: Wake identity is the persisted goal/task/thread tuple; dedupe by goal id across retries.
# 函数用途: 为持续目标写入下一轮自动推进信号。
def _raise_goal_wake(store: object, goal: object, scope: object) -> None:
    raise_goal_continuation_wake(
        store,
        goal,
        channel=str(getattr(scope, "channel", "") or ""),
        conversation_id=str(getattr(scope, "conversation_id", "") or ""),
    )


# LLM: 这是宿主内部结构化接缝，不接受JSON构造；lifecycle只提供B/C受限准入与原任务同步，不给main invoker。
# 类用途: 携带插件Goal控制需要的原存储、鲜活授权检查和受限调度端口。
@dataclass(frozen=True)
class PluginGoalControlRequest:
    store: object
    authorized: object
    payload: dict
    revalidate: Callable
    lifecycle: object


# LLM: 原Goal转换锁内精确选ID并核revision；返回原对象而非中文展示串，pause/clear没有资源取消端口。
# 函数用途: 在唯一原Goal状态机上受理插件的有限控制动作。
def execute_plugin_goal_control(request: PluginGoalControlRequest):
    from ..plugin_host.errors import HostAPIError

    payload, store = request.payload, request.store
    operation = request.authorized.call.action.removeprefix("goals.")
    with store.goals.transition_guard(payload["thread_id"]):
        request.revalidate(None)
        goals, error = store.goals.list_report(payload["thread_id"])
        if error is not None:
            raise HostAPIError("STORE_UNAVAILABLE", 503)
        if operation == "create":
            if any(goal.status != "complete" for goal in goals):
                raise HostAPIError("GOAL_STATE_CONFLICT", 409)
            return _create_plugin_goal(request)
        current = next((goal for goal in goals if goal.goal_id == payload["goal_id"]), None)
        if current is None:
            raise HostAPIError("RESOURCE_NOT_FOUND", 404)
        request.revalidate(current)
        if current.revision != payload["expected_revision"]:
            raise HostAPIError("REVISION_CONFLICT", 409)
        if operation == "clear":
            if store.goals.delete(current.thread_id, expected_goal_id=current.goal_id) is None:
                raise HostAPIError("REVISION_CONFLICT", 409)
            return {"goal_id": current.goal_id, "removed": True, "current_execution_cancelled": False}
        return _change_plugin_goal(request, current, operation)


# LLM: 新Goal无伪造用户时限；先核宿主配额与当前grant，原记录带固定reply-only来源；副作用异常不得自动重做。
# 函数用途: 创建原Goal并交给受限调度端口绑定任务。
def _create_plugin_goal(request):
    from ..plugin_host.errors import HostAPIError

    authorized, payload = request.authorized, request.payload
    request.lifecycle.check(authorized, None, "create")
    request.revalidate(None)
    try:
        goal = request.store.goals.create({**payload, "metadata": {
            "transition_source": "plugin_control", "tool_policy": "none",
            "plugin_origin": {"installation_ref": authorized.binding.installation_ref,
                              "activation_id": authorized.binding.activation_id,
                              "grant_revision": authorized.binding.grant_revision},
        }})
    except ValueError:
        raise HostAPIError("GOAL_INVALID_REQUEST", 400) from None
    _plugin_goal_notify(request, "created", goal)
    return goal


# LLM: 不提升预算、不迁移身份、不复活旧执行；状态切换仍由原GoalStore结算时钟并核预算，来源必须plugin_control。
# 函数用途: 修改正文、暂停或恢复同一个Goal。
def _change_plugin_goal(request, current, operation):
    from ..plugin_host.errors import HostAPIError

    if operation == "pause" and current.status == "paused":
        return current
    if ((operation == "pause" and current.status != "active")
            or (operation == "resume" and current.status not in {"active", "paused", "blocked", "usage_limited"})
            or (operation == "update" and current.status == "complete")):
        raise HostAPIError("GOAL_STATE_CONFLICT", 409)
    if operation == "resume":
        if ((current.token_budget is not None and current.tokens_used >= current.token_budget)
                or (current.duration_seconds is not None and current.time_used_seconds >= current.duration_seconds)):
            raise HostAPIError("GOAL_BUDGET_EXHAUSTED", 409)
        request.lifecycle.check(request.authorized, current, "resume")
    request.revalidate(current)
    status = {"update": current.status, "pause": "paused", "resume": "active"}.get(operation)
    if status is None:
        raise HostAPIError("UNSUPPORTED_ACTION", 400)
    updated = request.store.goals.update({**request.payload, "status": status, "expected_status": current.status,
                                         "transition_source": "plugin_control"})
    if updated is None:
        raise HostAPIError("REVISION_CONFLICT", 409)
    if operation == "resume" and updated.status != "active":
        raise HostAPIError("GOAL_BUDGET_EXHAUSTED", 409, "committed")
    if operation in {"update", "resume"}:
        _plugin_goal_notify(request, "updated" if operation == "update" else "resumed", updated)
    return updated


# LLM: lifecycle必须复用原任务注册/指导/熔断重置与B/C固定执行合同，不能投递无插件来源的通用wake；重核失败也保已写事实。
# 函数用途: 提交后同步一次原任务，不把部分提交伪装未开始。
def _plugin_goal_notify(request, event, goal):
    from ..plugin_host.errors import HostAPIError

    callbacks = {"created": request.lifecycle.created, "updated": request.lifecycle.updated,
                 "resumed": request.lifecycle.resumed}
    try:
        request.revalidate(goal if event != "created" else None)
        callbacks[event](request.authorized, goal)
    except Exception:
        raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown") from None


__all__ = ["GoalControlRequest", "execute_goal_control_operation",
           "PluginGoalControlRequest", "execute_plugin_goal_control"]
