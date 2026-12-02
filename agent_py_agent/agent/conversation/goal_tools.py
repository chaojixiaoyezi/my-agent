# LLM: Goal tools bind to structured current-thread authority. Pre-update rejection is
# side-effect-free; generic create/persistence failures must not acquire replay authority.
# 模块用途: 提供会话目标读写工具；不存在或归属冲突交回模型处理，真实写入异常保留保护。
from __future__ import annotations

"""会话运行时 model tools for one persisted thread goal."""

import json
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from ..runtime_context import current_subagent_run_id
from ..tooling.mcp_surface import HOST_TOOL_SURFACE_KEY, recorded_surface
from ..tooling.models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .goal_binding import goal_binding, goal_tool_target

if TYPE_CHECKING:
    from ..core import SimpleAgent

# 本次 create_goal 调用所在回合的冻结接入面；只由 execute_scoped 按调用上下文的快照设置并复位，模型参数不能设置。
_CREATING_TURN_SURFACE: ContextVar[str] = ContextVar("goal_creating_turn_surface", default="")


# LLM: Only the call site observing a pre-write guard may supply not_started. This
# result crosses ToolOperationCoordinator; do not whitelist codes or parse the message.
# 函数用途: 给目标工具返回结构化失败，明确未写入的错误可供模型纠正，其余保持保守处理。
def _error(
    tool: str,
    message: str,
    code: str,
    *,
    effect_outcome: str = "",
    copy_command: str = "",
    copy_commands: tuple[str, ...] | list[str] = (),
) -> ToolHandlerOutcome:
    body: dict[str, object] = {"ok": False, "error": message, "error_code": code}
    if copy_command:
        body["copy_command"] = copy_command
    if copy_commands:
        body["copy_commands"] = list(copy_commands)
    return ToolHandlerOutcome(
        tool,
        False,
        json.dumps(body, ensure_ascii=False),
        error_code=code,
        effect_outcome=effect_outcome,
        failure_stage="validation" if effect_outcome == "not_started" else "",
    )


def _goal_resume_copy_commands(items: list[object]) -> list[str]:
    unfinished = [
        item for item in items if str(getattr(item, "status", "") or "") != "complete"
    ]
    commands: list[str] = []
    seen: set[str] = set()
    for item in (unfinished or list(items)):
        gid = str(getattr(item, "goal_id", "") or "").strip()
        if not gid or any(ch.isspace() for ch in gid):
            continue
        command = f"/goal {gid} resume"
        if command not in seen:
            seen.add(command)
            commands.append(command)
    return commands or ["/goal"]


def _goal_ambiguity_message(copy_commands: list[str]) -> str:
    if copy_commands == ["/goal"]:
        return "目标绑定存在歧义，请先发送 /goal 查看当前目标后再恢复。"
    return f"目标绑定存在歧义，请使用精确目标命令恢复：{' ； '.join(copy_commands)}"


# LLM: 输出真实目标及执行归属；metadata_only 沿 Goal 的白名单投影，不先生成正文再过滤。
# 函数用途: 生成当前代理目标及历史回执，纯元数据查询不输出名字或目标正文。
def _goal_response(
    goal: object | None, *, completion_report: bool = False, execution: dict | None = None,
    goals: list[object] | None = None, metadata_only: bool = False,
) -> str:
    remaining = None
    public = None
    report = None
    if goal is not None:
        public = goal.public_dict(metadata_only=metadata_only)
        budget = getattr(goal, "token_budget", None)
        if budget is not None:
            remaining = max(0, int(budget) - int(getattr(goal, "tokens_used", 0) or 0))
        if completion_report and str(getattr(goal, "status", "") or "") == "complete":
            if budget is not None or int(getattr(goal, "time_used_seconds", 0) or 0) > 0:
                report = (
                    "Goal achieved. Report final usage from this tool result's structured goal "
                    "fields. If `goal.tokenBudget` is present, include token usage from "
                    "`goal.tokensUsed` and `goal.tokenBudget`. If `goal.timeUsedSeconds` is "
                    "greater than 0, summarize elapsed time in a concise, human-friendly form "
                    "appropriate to the response language."
                )
    return json.dumps(
        {
            "goal": public,
            "remainingTokens": remaining,
            "completionBudgetReport": report,
            **({"execution": execution} if execution is not None else {}),
            **({"goals": [item.public_dict(metadata_only=metadata_only) for item in goals]} if goals is not None else {}),
            **({"metadata_only": True} if metadata_only else {}),
        },
        ensure_ascii=False,
        indent=2,
    )


# LLM: 只读当前会话的权威目标；metadata_only 对当前、歧义和历史分支均使用白名单，不放宽 owner 授权。
# 类用途: 查询真实 Goal 和用量，支持无需查看任务内容的诊断。
class GetGoalTool(BaseTool):
    model_spec = ToolModelSpec(
        name="get_goal",
        description="Get this agent's current goal and retained history, including status, budgets, token and elapsed-time usage.",
        input_schema={"type": "object", "properties": {
            "target_run_id": {"type": "string", "description": "Optional exact direct-child run ID; omit for your own Goal."},
            "metadata_only": {"type": "boolean", "description": "只返回编号、状态、版本、时间和用量；排除目标正文与名字。"},
        }, "additionalProperties": False},
        hints=ToolModelHints(
            category="goal",
            use_cases=("Read the current persisted thread goal",),
            keywords=("goal", "status", "budget"),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("current_thread_goal",)),
    )

    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: get 不改变目标生命周期；元数据模式包括歧义和拒绝路径，异常只返回固定原因码，不带目标或路径。
    # 函数用途: 返回当前目标或候选状态列表，仍通过原绑定检查当前代理的读取权限。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        metadata_only = params.get("metadata_only", False)
        if not isinstance(metadata_only, bool):
            return _error("get_goal", "metadata_only 必须是布尔值", "TOOL_INVALID_ARGUMENTS")
        try:
            thread_id, task_id, goal_id, _ = goal_tool_target(self.agent, str(params.get("target_run_id") or ""))
        except (PermissionError, FileNotFoundError) as exc:
            return _error("get_goal", "GOAL_STATE_CONFLICT" if metadata_only else str(exc), "GOAL_STATE_CONFLICT", effect_outcome="not_started")
        except Exception:  # noqa: BLE001 - 绑定读取失败同样不能由通用异常出口回显内容
            if not metadata_only:
                raise
            return _error("get_goal", "目标绑定读取失败", "TOOL_EXECUTION_FAILED", effect_outcome="not_started")
        if not thread_id:
            return _error("get_goal", "current thread context is unavailable", "GOAL_CONTEXT_REQUIRED")
        try:
            return self._read(thread_id, task_id, goal_id, metadata_only=metadata_only)
        except Exception:  # noqa: BLE001 - 元数据诊断不可经通用工具异常出口泄漏存储正文
            if not metadata_only:
                raise
            return _error("get_goal", "目标状态读取失败", "TOOL_EXECUTION_FAILED", effect_outcome="not_started")

    # LLM: 当前与候选列表都复用 GoalStore；不写回、不创建迁移，读取异常交由 execute 的诊断边界处理。
    # 函数用途: 装配目标查询回执，元数据模式不读取公开投影中的正文和名称。
    def _read(self, thread_id: str, task_id: str, goal_id: str, *, metadata_only: bool) -> ToolHandlerOutcome:
        store = self.agent.conversation_store
        try:
            goal = store.goals.load(thread_id, goal_id=goal_id, task_id=task_id)
        except ValueError:
            items = store.goals.list(thread_id)
            copy_commands = _goal_resume_copy_commands(items)
            body: dict[str, object] = {
                "goal": None,
                "goals": [item.public_dict(metadata_only=metadata_only) for item in items],
                **({"metadata_only": True} if metadata_only else {}),
                "error_code": "GOAL_STATE_CONFLICT",
                "message": _goal_ambiguity_message(copy_commands),
                "copy_commands": copy_commands,
            }
            if len(copy_commands) == 1:
                body["copy_command"] = copy_commands[0]
            return ToolHandlerOutcome(
                "get_goal", False,
                json.dumps(body, ensure_ascii=False),
                error_code="GOAL_STATE_CONFLICT", effect_outcome="not_started", failure_stage="validation",
            )
        if goal is None:
            goals = [
                item.public_dict(metadata_only=metadata_only)
                for item in store.goals.list(thread_id)
                if str(getattr(item, "status", "") or "") != "complete"
            ]
            return ToolHandlerOutcome(
                "get_goal",
                True,
                json.dumps({"goal": None, "goals": goals, **({"metadata_only": True} if metadata_only else {})}, ensure_ascii=False, indent=2),
            )
        return ToolHandlerOutcome("get_goal", True, _goal_response(goal, goals=store.goals.list(thread_id), metadata_only=metadata_only))


# LLM: 创建只绑定当前代理会话，名字不授权额外执行器；子代理身份来自 scoped runner。
# 类用途: 把明确要求的持续目标落盘，向用户返回真实目标状态而不是仅写任务清单。
class CreateGoalTool(BaseTool):
    model_spec = ToolModelSpec(
        name="create_goal",
        description=(
            "Create a goal only when explicitly requested by the user or system/developer instructions; "
            "do not infer goals from ordinary tasks. Omit token_budget and duration_seconds unless the user "
            "explicitly supplies a limit; do not invent a timeout. Omission means no time or token cap. "
            "Each agent has at most one unfinished goal. A different name does not create a second executor. "
            "Use update_goal to revise the current objective. Delegated agents have their own goals and "
            "optional task_progress Todo; a Todo is not required to begin or finish work."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "objective": {"type": "string", "description": "Concrete persisted objective."},
                "token_budget": {"type": "integer", "minimum": 1, "description": "Explicitly requested positive token budget."},
                "name": {"type": "string", "minLength": 1, "description": "Optional display name; never starts another agent."},
                "duration_seconds": {"type": "integer", "minimum": 1, "description": "Optional duration explicitly requested by the user."},
            },
            "required": ["objective"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="goal",
            use_cases=("The user or system explicitly requests a persistent goal",),
            avoid_when=("Ordinary tasks that did not explicitly request a goal",),
            keywords=("goal", "persistent objective"),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("current_thread_goal",)),
        promotes_task=True,
    )

    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: 接入面取本次调用上下文里本轮冻结快照的 surface（宿主事实），只在本次 handler 期间绑定并复位，不读模型参数；
    #   宿主续跑该目标时按目标记录上的同一值绑定（conversation/runtime._host_turn_tool_surface）。
    # 函数用途: 经统一调用入口带上创建回合的冻结接入面后创建目标。
    def execute_scoped(self, params: dict[str, Any], context: ToolInvocationContext) -> ToolHandlerOutcome:
        token = _CREATING_TURN_SURFACE.set(recorded_surface(getattr(context.runtime_snapshot, "surface", "")))
        try:
            return self.execute(params)
        finally:
            _CREATING_TURN_SURFACE.reset(token)

    # LLM: 插话持久操作经 guidance 领域组件； Goal lock covers uniqueness and create; retain current task and execution lane. No implicit background dispatch.
    #   ORCH-01：会话任务编号只是提名，先经 proven_goal_binding 与执行事实核对；证明不了就在写目标、任务登记和
    #   attrs 之前返回 not_started，不能借提名给原父任务建目标。子代理与独立命令的身份照旧。
    # 函数用途: 保存当前代理的一个目标，已有未完成目标明确拒绝，避免悄悄重复开工。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        from .goal_binding import proven_goal_binding

        objective = str(params.get("objective") or "").strip()
        try:
            thread_id, task_id, _goal_id, attrs = proven_goal_binding(self.agent)
        except PermissionError as exc:
            return _error("create_goal", str(exc), "GOAL_STATE_CONFLICT", effect_outcome="not_started")
        if not thread_id or not task_id or attrs is None:
            return _error(
                "create_goal", "current thread context is unavailable", "GOAL_CONTEXT_REQUIRED"
            )
        request: dict[str, object] = {
            "thread_id": thread_id,
            "task_id": task_id,
            "objective": objective,
        }
        if "token_budget" in params and params.get("token_budget") is not None:
            request["token_budget"] = params.get("token_budget")
        if str(params.get("name") or "").strip():
            request["name"] = str(params.get("name") or "").strip()
        if params.get("duration_seconds") is not None:
            request["duration_seconds"] = params.get("duration_seconds")
        if surface := _CREATING_TURN_SURFACE.get():
            # 与任务登记同一步落盘的宿主事实：通用接入面不写此键，旧记录与旧版本读法不变。
            request["metadata"] = {HOST_TOOL_SURFACE_KEY: surface}
        store = self.agent.conversation_store
        try:
            with store.goals.transition_guard(thread_id):
                current_link = store.tasks.load(task_id)
                existing_goals = store.goals.list(thread_id)
                if any(item.status != "complete" for item in existing_goals):
                    return _error(
                        "create_goal", "this agent already has an unfinished goal; update it explicitly",
                        "GOAL_STATE_CONFLICT", effect_outcome="not_started",
                    )
                goal = store.goals.create(request)
                if not current_subagent_run_id(self.agent):
                    store.tasks.bind(
                        {
                            "thread_id": thread_id,
                            "task_id": goal.task_id,
                            "goal": goal.objective,
                            "status": "active",
                            "work_kind": "goal",
                            "work_name": goal.name,
                            "duration_seconds": goal.duration_seconds,
                            "cancellation_scope": str(getattr(current_link, "cancellation_scope", "") or "foreground"),
                        }
                    )
                    self.agent.local_store.task_registry.register_task(
                        goal.task_id, status="running", goal=goal.objective
                    )
        except ValueError as exc:
            return _error("create_goal", str(exc), "GOAL_INVALID_REQUEST")
        attrs["thread_goal_id"] = goal.goal_id
        attrs["thread_goal_revision"] = goal.revision
        execution = {
            "mode": "current_turn",
            "task_id": goal.task_id,
            "current_task_id": task_id,
            "current_goal_id": str(attrs.get("thread_goal_id") or _goal_id),
            "guidance": "此目标由当前代理负责；Todo 可选，子代理目标独立，不会另开执行器。",
        }
        current_goal = store.goals.load(thread_id, goal_id=str(execution["current_goal_id"]), task_id=task_id)
        if current_goal is not None:
            from .goal_prompting import goal_execution_scope

            execution.update(goal_execution_scope(current_goal, tuple(store.goals.list(thread_id))))
        return ToolHandlerOutcome("create_goal", True, _goal_response(goal, execution=execution))


# LLM: Goal mutation requires exact current thread/task identity; only structured
# preconditions are recoverable failures. Keep post-write persistence protected.
# 类用途: 由模型标记当前目标完成或阻塞，不创建目标，也不把无目标的普通任务误停成未知副作用。
class UpdateGoalTool(BaseTool):
    model_spec = ToolModelSpec(
        name="update_goal",
        description=(
            "Revise this agent’s existing goal without shrinking scope to claim success. Objective-only changes preserve status, identity and usage. "
            "Mark complete only after all required work is achieved. Mark blocked only when the same blocker has persisted for at least three "
            "consecutive goal turns, including the triggering turn, and no useful progress is possible without external change or user input; "
            "restart that count after a resumed blocked goal. Difficulty, uncertainty, low budget or stopping are not completion/blocking evidence. "
            "Pause, resume and budgets remain user/system controlled. On budgeted completion report actual structured token usage."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["complete", "blocked"],
                    "description": "Optional terminal status under the goal lifecycle rules.",
                },
                "objective": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "description": "Updated persisted goal objective text (1-4000 chars); preserves existing goal lifecycle status, identity, and token usage.",
                },
                "expected_revision": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optimistic concurrency revision integer (>= 1) read from get_goal; required when updating a direct child via target_run_id and prevents stale concurrent overwrites.",
                },
                "target_run_id": {"type": "string", "description": "Optional exact direct-child run ID; omit for your own Goal. A child objective edit preserves its lifecycle."},
            },
            "anyOf": [{"required": ["status"]}, {"required": ["objective"]}],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="goal",
            use_cases=("Mark an existing goal complete or genuinely blocked",),
            avoid_when=("The goal still has useful work available",),
            keywords=("goal", "complete", "blocked"),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"),
        idempotency_policy=IdempotencyPolicy("operation"),
        input_policy=ToolInputPolicy(internal_parameters=("__tool_call_id", "__run_scope")),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("current_thread_goal",)),
    )

    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: 插话持久操作经 guidance 领域组件； CAS 前验证 exact Goal/task；完成 Goal 不能提前关闭仍在执行的 turn/task，执行终态由 finalization 提交。
    # 函数用途: 更新目标并返回真实分工；完成后仍可交付回复，避免中途将子代理所属任务误标为结束。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        status = str(params.get("status") or "").strip().lower()
        objective = str(params.get("objective") or "").strip()
        if (status and status not in {"complete", "blocked"}) or not (status or objective):
            return _error(
                "update_goal",
                "update_goal can only mark the existing goal complete or blocked",
                "TOOL_INVALID_ARGUMENTS",
                effect_outcome="not_started",
            )
        try:
            thread_id, task_id, goal_id, attrs = goal_tool_target(self.agent, str(params.get("target_run_id") or ""))
        except (PermissionError, FileNotFoundError) as exc:
            return _error("update_goal", str(exc), "GOAL_STATE_CONFLICT", effect_outcome="not_started")
        if not thread_id:
            return _error(
                "update_goal", "current thread context is unavailable", "GOAL_CONTEXT_REQUIRED",
                effect_outcome="not_started",
            )
        store = self.agent.conversation_store
        with store.goals.transition_guard(thread_id):
            goals = store.goals.list(thread_id)
            if sum(item.task_id == task_id and item.status != "complete" for item in goals) > 1:
                return _error(
                    "update_goal", "shared task has conflicting goals; resume the exact goal before changing status",
                    "GOAL_STATE_CONFLICT", effect_outcome="not_started",
                )
            goal = store.goals.load(thread_id, goal_id=goal_id, task_id=task_id)
            if goal is None:
                goals = store.goals.list(thread_id)
                return _error(
                    "update_goal",
                    (
                        "the active run is bound to another task"
                        if goals
                        else "this thread has no goal"
                    ),
                    "GOAL_STATE_CONFLICT" if goals else "GOAL_NOT_FOUND",
                    effect_outcome="not_started",
                )
            if task_id and goal.task_id != task_id:
                return _error(
                    "update_goal", "the active run is bound to another task", "GOAL_STATE_CONFLICT",
                    effect_outcome="not_started",
                )
            expected_revision = params.get("expected_revision", (attrs or {}).get("thread_goal_revision", goal.revision))
            if params.get("target_run_id") and params.get("expected_revision") is None:
                return _error("update_goal", "read the child get_goal and provide its expected_revision", "TOOL_INVALID_ARGUMENTS", effect_outcome="not_started")
            updated = store.goals.update(
                {
                    "thread_id": thread_id,
                    "goal_id": goal.goal_id,
                    "status": status,
                    "objective": objective,
                    "expected_status": goal.status,
                    "expected_revision": expected_revision,
                    "transition_source": "model_tool",
                    "transition_context": _goal_transition_context(self.agent, params, goal),
                }
            )
            if updated is None:
                return _error(
                    "update_goal", "the goal changed concurrently", "GOAL_STATE_CONFLICT",
                    effect_outcome="not_started",
                )
            if objective:
                from .goal_prompting import objective_updated_prompt

                if not params.get("target_run_id") and not current_subagent_run_id(self.agent):
                    store.tasks.update_goal({"task_id": updated.task_id, "goal": updated.objective})
                    self.agent.local_store.task_registry.update_task_description(updated.task_id, updated.objective)
                # Goal 版本 CAS 已防重；这是持久要求变更，不预绑正在运行的用户插话轮次。
                store.guidance.append({
                    "target_type": "agent_run" if params.get("target_run_id") or current_subagent_run_id(self.agent) else "task",
                    "target_id": updated.task_id, "message": objective_updated_prompt(updated),
                    "sender": "goal", "metadata": {"goal_id": updated.goal_id, "revision": updated.revision},
                })
            # blocked 是明确的可恢复停止；complete 只是目标已达成，仍有当前回复和子树需要安全收尾。
            if status == "blocked" and not params.get("target_run_id") and not current_subagent_run_id(self.agent):
                store.tasks.update_status({"task_id": goal.task_id, "status": "interrupted"})
                self.agent.local_store.task_registry.register_task(
                    goal.task_id, status="blocked", goal=updated.objective
                )
            from .goal_prompting import goal_execution_scope

            execution = goal_execution_scope(updated, tuple(store.goals.list(thread_id)))
        return ToolHandlerOutcome(
            "update_goal",
            True,
            _goal_response(updated, completion_report=status == "complete", execution=execution),
        )


__all__ = ["CreateGoalTool", "GetGoalTool", "UpdateGoalTool"]


# LLM: 身份取当前 runner，目标归属已由 goal_tool_target 授权；验证沿原 owner 账本只读投影，失败不修改目标语义。
# 函数用途: 把一次模型目标变更关联到真实调用和已有验证编号，不采纳模型自述的成功证据。
def _goal_transition_context(agent: object, params: dict, goal: object) -> dict:
    from ..task_progress import goal_progress_metadata
    from ..verification.runtime import verification_task_metadata

    current = getattr(agent, "_current_run_params", None)
    facts = {key: str(getattr(current, key, "") or "") for key in ("request_id", "run_id", "attempt_id")}
    facts["tool_call_id"] = str(params.get("__tool_call_id") or "")
    try:
        facts["verification_refs"] = verification_task_metadata(agent, thread_id=goal.thread_id, task_id=goal.task_id)
    except Exception:  # noqa: BLE001 - 验证为辅助证据，读失败不能冒充已验证或打断合法目标变更
        facts["verification_refs"] = []
    try:
        facts["progress"] = goal_progress_metadata(agent, goal.task_id)
    except Exception:  # noqa: BLE001 - 无法读进度只表示未知，不升级为验收成功
        facts["progress"] = {"state": "unavailable"}
    return facts
