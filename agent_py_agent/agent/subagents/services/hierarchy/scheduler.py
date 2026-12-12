# LLM: 递归调度保留原父快照、限制和持久幂等；可选准备对象只沿原 resolver 提交，不重建身份或绕过取消安全点。
# 模块用途: 根据父级授权规划和创建孩子，把锁外建议所用的同一 task 交给原保存链。
from __future__ import annotations

from dataclasses import replace
from typing import Any

from ....conversation.host_actor import HostChannelActor
from ...debug_trace import trace_hierarchy_schedule
from ...models import SubAgentTask
from ..base import CreateRunParams, PreparedSubagentRun
from . import context as hctx
from .qa_scheduler import qa_orchestration_advice
from .schedule_idempotency import (
    ScheduledChildResolution,
    resolve_scheduled_child,
)
from .scheduled_role import (
    child_context_manifest,
    child_context_packs,
    scheduled_child_agent_name,
    scheduled_child_role,
)
from .scheduler_models import (
    HierarchyChildSpec,
    HierarchyCreateChildRequest,
    HierarchyResultBuildRequest,
    HierarchyScheduleRequest,
    HierarchyScheduleResult,
)
from .scheduler_results import (
    applied_schedule_result,
    dry_schedule_result,
    limit_schedule_result,
)
from .tool_policy import (
    LeafWriteIntentRequest,
    ToolPolicyRequest,
    scheduled_child_tools,
    should_infer_leaf_coding_tools,
    stripped_retired_explicit_tools,
)
from .write_policy import (
    ChildWriteRootRequest,
    ScheduledWriteRootRequest,
    requested_child_write_roots,
    scheduled_child_extra_write_roots,
)


class SubAgentHierarchyScheduler:
    """Create child or grandchild task records under an existing parent task."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    # LLM: Recursive creation uses the parent's canonical child history for the
    # next sibling ordinal; dry-run, blocked, and apply must see one snapshot.
    # 函数用途: 为指定父代理规划或创建下一层直属子代理，并返回结构化结果。
    def schedule_children(self, request: HierarchyScheduleRequest) -> HierarchyScheduleResult:
        parent = self.manager.load(request.parent_run_id)
        quality_advice = qa_orchestration_advice(manager=self.manager, parent=parent, specs=request.child_specs)
        result_build = HierarchyResultBuildRequest(
            parent=parent,
            request=request,
            quality_advice=quality_advice,
            sibling_start_index=max(1, len(parent.child_ids) + 1),
        )
        if reason := _explicit_limit_reason(parent, request):
            return trace_hierarchy_schedule(
                self.manager,
                parent,
                limit_schedule_result(result_build, reason),
            )
        if not request.apply:
            return trace_hierarchy_schedule(
                self.manager,
                parent,
                dry_schedule_result(result_build),
            )
        return trace_hierarchy_schedule(
            self.manager,
            parent,
            _apply_result(self.manager, result_build),
        )


def _explicit_limit_reason(parent: SubAgentTask, request: HierarchyScheduleRequest) -> str:
    max_depth = max(0, int(request.max_depth or 0))
    if max_depth and parent.depth + 1 > max_depth:
        return f"max_depth_exceeded:{max_depth}"
    max_children = max(0, int(request.max_children or 0))
    if max_children and len(parent.child_ids) + len(request.child_specs) > max_children:
        return f"max_children_exceeded:{max_children}"
    parent_skills = set(parent.allowed_skills)
    for spec in request.child_specs:
        requested = set(spec.allowed_skills)
        if requested and not requested.issubset(parent_skills):
            denied = sorted(requested - parent_skills)
            return "skill_scope_expansion_denied:" + ",".join(denied)
    return ""


# LLM: 原批次名字/序号和逐项取消安全点不变，可选准备列表只透传同一 task；部分创建仍由 canonical 父链供停止协调发现。
# 函数用途: 逐项创建或复用递归下级，提交原准备身份并在安全点响应停止。
def _apply_result(
    manager: Any,
    build: HierarchyResultBuildRequest,
) -> HierarchyScheduleResult:
    parent = build.parent
    request = build.request
    resolutions: list[ScheduledChildResolution] = []
    for index, spec in enumerate(
        request.child_specs,
        start=build.sibling_start_index,
    ):
        if request.interrupt_check is not None:
            request.interrupt_check()
        resolutions.append(
            _resolve_child(manager, parent, spec, sibling_index=index,
                prepared=request.prepared_runs[index - build.sibling_start_index]
                if request.prepared_runs else None)
        )
    if request.interrupt_check is not None:
        request.interrupt_check()
    return applied_schedule_result(build, resolutions)


# LLM: 最终参数仍由原 scheduler 从当前批次父快照装配；准备对象只传给原持久幂等解析器，不绕过它直接创建。
# 函数用途: 将一项当前规范参数及可选准备对象交给原复用/保存边界。
def _resolve_child(
    manager: Any,
    parent: SubAgentTask,
    spec: HierarchyChildSpec,
    *,
    sibling_index: int,
    prepared: PreparedSubagentRun | None = None,
) -> ScheduledChildResolution:
    return resolve_scheduled_child(
        manager,
        scheduled_child_create_params(manager, parent, spec, sibling_index=sibling_index),
        prepared=prepared,
    )


# 函数用途: 准备与提交共用的递归孩子规范参数（含 canonical 父执行来源），让 refreeze 比较同一份事实。
def scheduled_child_create_params(
    manager: Any,
    parent: SubAgentTask,
    spec: HierarchyChildSpec,
    *,
    sibling_index: int,
) -> CreateRunParams:
    from ...capability_auto_grant import current_context_grants

    if parent.capability_grants:
        parent = replace(parent, capability_grants=list(current_context_grants(manager, parent)))
    params = _child_create_params(parent, spec, sibling_index=sibling_index)
    repo = getattr(manager, "runtime_db", None)
    resolver = getattr(repo, "parent_execution_ref", None)
    if callable(resolver):
        # scheduler已从canonical父节点和原调度准入取得来源；pending父不必伪造running attempt。
        ref = resolver(owner_id=parent.owner, run_id=parent.id)
        params = replace(params, host_parent_execution=ref)
    return params


# LLM: 后代身份只从 canonical parent 的专有 actor 字段继承；spec attributes 不能覆盖归属。
# 函数用途: 构造递归孩子原创建参数，保留父权限和准确身份。
def _child_create_params(
    parent: SubAgentTask,
    spec: HierarchyChildSpec,
    *,
    sibling_index: int,
) -> CreateRunParams:
    requested_write_roots = requested_child_write_roots(
        ChildWriteRootRequest(
            parent=parent,
            spec_goal=spec.goal,
            explicit_roots=list(spec.extra_write_roots),
        )
    )
    role_probe_goal = hctx.scheduled_child_goal(parent, spec, write_roots=requested_write_roots)
    role = scheduled_child_role(parent, spec, requested_write_roots, goal=role_probe_goal)
    extra_write_roots = scheduled_child_extra_write_roots(
        ScheduledWriteRootRequest(
            role=role,
            spec_role=spec.role,
            requested_roots=requested_write_roots,
            leaf_write_intent=should_infer_leaf_coding_tools(
                LeafWriteIntentRequest(
                    spec=spec,
                    extra_write_roots=requested_write_roots,
                    goal=role_probe_goal,
                )
            ),
        )
    )
    goal = hctx.scheduled_child_goal(parent, spec, write_roots=extra_write_roots)
    return _create_child_params(
        HierarchyCreateChildRequest(
            parent=parent,
            spec=spec,
            role=role,
            goal=goal,
            extra_write_roots=extra_write_roots,
            sibling_index=sibling_index,
        )
    )


# LLM: Recursive creation maps one already-authorized child spec into the same
# CreateRunParams used at the root. Description remains display-only while all
# capability and write bounds continue to come from structured parent facts.
# 函数用途: 将递归规格和父专有 actor 转成创建参数，保留职责与权限，不读模型身份别名。
def _scheduled_child_attributes(parent: SubAgentTask, spec: HierarchyChildSpec) -> dict[str, object]:
    """继承父子属性并在显式 allowed_tools 命中已退役控制工具时附带诊断信息。"""
    attributes = hctx.inherited_hierarchy_attributes(parent, spec)
    attributes.pop("retired_explicit_tools_stripped", None)
    attributes.pop("retired_explicit_tools_guidance", None)
    stripped = stripped_retired_explicit_tools(spec)
    if stripped:
        attributes["retired_explicit_tools_stripped"] = list(stripped)
        attributes["retired_explicit_tools_guidance"] = {
            "replacement_tools": [
                "create_subagents",
                "list_agents",
                "inspect_agent_run",
                "cancel_agent",
            ],
            "active_control_tools": [
                "create_subagents",
                "list_agents",
                "send_guidance",
                "cancel_subagents",
            ],
            "message": (
                "显式 allowed_tools 包含已退役旧控制工具，已按 fail-closed 规则移除；"
                "请改用新版编排控制工具（create_subagents、list_agents、inspect_agent_run、cancel_agent；"
                "当前运行时对应控制工具为 create_subagents、list_agents、send_guidance、cancel_subagents）。"
            ),
        }
    return attributes


def _create_child_params(request: HierarchyCreateChildRequest) -> CreateRunParams:
    parent = request.parent
    spec = request.spec
    agent_name = scheduled_child_agent_name(parent, spec, sibling_index=request.sibling_index)
    return CreateRunParams(
        goal=request.goal,
        thought=spec.thought or hctx.inherited_hierarchy_thought(parent, child_goal=request.goal),
        plan=spec.plan or ["读取父级 refs", "执行当前任务", "向直接父级返回结果"],
        description=str(spec.description or "").strip()[:240],
        agent_name=agent_name,
        role=request.role,
        parent_id=parent.id,
        root_id=parent.root_id or parent.id,
        depth=parent.depth + 1,
        allowed_skills=spec.allowed_skills or list(parent.allowed_skills),
        # Role only selects which inherited capabilities survive; the shared
        # policy still intersects every candidate with the parent's run scope.
        allowed_tools=scheduled_child_tools(
            ToolPolicyRequest(
                parent_tools=_current_parent_tools(parent),
                spec=spec,
                extra_write_roots=request.extra_write_roots,
                goal=request.goal,
                role=request.role,
            )
        ),
        # owner 是任务归属的 owner 域 ID（base.py 默认取 manager.owner_id），
        # 不是 agent_name；5 月起的错填被统一授权查询门（B.4 owner 一致性）首次
        # 真实拦截——agent_name 进 owner 会让授权门把本 owner 域的任务当越权
        # 拒绝派工，且污染 local_store 归属、权限快照与 runtime 身份。
        owner=parent.owner,
        supervisor=parent.id,
        final_owner=parent.final_owner or parent.owner,
        # 历史字段只为旧账本反序列化保留；新建后代不再生成第二套机器验收清单。
        acceptance_checks=[],
        quality_contract=parent.quality_contract,
        context_manifest=child_context_manifest(parent, spec),
        context_packs=child_context_packs(parent, spec),
        extra_write_roots=request.extra_write_roots,
        attributes=_scheduled_child_attributes(parent, spec),
        host_channel_actor=HostChannelActor.from_record(parent.host_channel_actor) if parent.host_channel_actor else None,
    )


def _current_parent_tools(parent):
    from ...capability_authority import task_tool_authority
    from ..runner_context_service import _runner_allowed_tools
    return _runner_allowed_tools(parent, task_tool_authority(parent)[0])
