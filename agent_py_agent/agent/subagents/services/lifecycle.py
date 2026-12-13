# LLM: 请求去重消费本事务最新canonical grants，已授权同权限范围不因描述变化重复排队；无grant或过期仍OPEN。
# LLM: 生命周期修改复用原状态协议；启动标记在本服务按 launch/attempt 条件写入，CLI 不反向导入领域实现。
# 模块用途: 组织子代理授权、状态与执行轮操作，集中保存准确启动记录，保留各写入口的原事务顺序。
from __future__ import annotations

"""Lifecycle mutation service for subagent task records.

Manual status mutations pass through the current TaskStatus protocol instead
of accepting old success/failure aliases.
"""

import time
from dataclasses import dataclass
from typing import Any

from ...contracts.protocol_status import SUBAGENT_HANDLED_TERMINAL_STATUSES
from ...memory_routing import load_routes, match_routes, resolve_required_paths
from ...runtime_db.operations import RuntimeConflictError
from ...runtime_errors import runtime_error_report
from ..capability_request_identity import find_equivalent_capability_request
from ..capability_scope import ensure_grant_path_scope_within_owner, normalized_capability_paths
from ..model_capabilities import capability_request_requires_parent_resolution
from ..models import (
    SUBAGENT_WAKE_STATUSES,
    CapabilityGap,
    CapabilityGrant,
    CapabilityRequest,
    FailureType,
    SubAgentTask,
    TaskStatus,
    known_failure_type,
    normalize_task_status,
    task_status_in,
)
from ..process_control import BackgroundStartUpdate, build_background_start_record
from ..utils import _merge_list
from .lifecycle_capability_records import (
    BuildCapabilityGapInput,
    build_capability_gap,
    build_capability_grant,
    build_capability_request,
)
from .lifecycle_runner_attempts import (
    abandon_runner_attempt as abandon_runner_attempt_for_manager,
)
from .lifecycle_runner_attempts import (
    prepare_runner_attempt as prepare_runner_attempt_for_manager,
)
from .lifecycle_runner_attempts import (
    reconcile_dead_runner_attempt as reconcile_dead_runner_attempt_for_manager,
)
from .lifecycle_runner_attempts import (
    settle_orphaned_running_page as settle_orphaned_running_page_for_manager,
)


class CapabilityTargetChanged(ValueError):
    """落账时申请的绝对路径已改指其他位置。"""


def _ensure_grant_scope(manager, task, grant):
    from ...common.owner_memory import CHILD_MEMORY_REFUSAL
    from ..capability_scope import child_memory_denied

    if child_memory_denied(manager, task, [*grant.tools, *grant.mcp_tools], grant.path_scope,
                           commands=grant.command_allowlist):
        raise CapabilityTargetChanged(CHILD_MEMORY_REFUSAL)
    ensure_grant_path_scope_within_owner(manager, task, grant.path_scope)


@dataclass(frozen=True)
class RecordCapabilityGrantParams:
    """Params bundle for record_capability_grant."""

    request_id: str
    grant_type: str = "generic"
    skills: list[str] | None = None
    tools: list[str] | None = None
    mcp_tools: list[str] | None = None
    command_allowlist: list[str] | None = None
    capability_cards: list[dict[str, str]] | None = None
    reason: str = ""
    constraints: dict[str, str] | None = None
    path_scope: list[str] | None = None
    network_scope: list[str] | None = None
    output_budget: dict[str, object] | None = None
    risk_level: str = ""
    request_scope: dict[str, object] | None = None
    expires_after_task: bool = True
    expires_at: float = 0.0
    expected_revision: int | None = None


@dataclass(frozen=True)
class RecordCapabilityGapParams:
    """Params bundle for record_capability_gap."""

    missing_capability: str
    why_failed: str
    request_id: str = ""
    gap_type: str = "generic"
    attempted_skills: list[str] | None = None
    attempted_tools: list[str] | None = None
    needed_outputs: list[str] | None = None
    suggested_skill: str = ""
    suggested_tool: str = ""
    requested_scope: dict[str, object] | None = None
    constraints: dict[str, str] | None = None
    escalation_chain: list[str] | None = None
    next_record_refs: list[str] | None = None
    # 非空时缺口以 CLOSED 落账并写 constraints["resolution_kind"]（例如 owner 结构边界），
    # 审计记录照留，但不再作为阻塞派发的 OPEN 缺口。
    resolution_kind: str = ""


# LLM: 结构性拒绝的重定向事实只含字符串审计字段；staging 来自 DelegationDecision.refusal 等
#   既有裁决，不携带任何授权目录、工具或技能。
# 类用途: record_capability_redirect 的参数包（申请号、结清类型、登记错误码与暂存位置）。
@dataclass(frozen=True)
class RecordCapabilityRedirectParams:
    """Params bundle for record_capability_redirect."""

    request_id: str
    resolution_kind: str
    code: str
    reason: str = ""
    staging: dict[str, object] | None = None


@dataclass(frozen=True)
class RecordCapabilityRequestParams:
    """Params bundle for record_capability_request."""

    problem: str
    needed_capability: str
    expected_output: str = ""
    capability_type: str = "generic"
    tried: list[str] | None = None
    evidence: list[str] | None = None
    constraints: dict[str, str] | None = None
    requested_tools: list[str] | None = None
    requested_skills: list[str] | None = None
    requested_mcp_tools: list[str] | None = None
    requested_commands: list[str] | None = None
    cwd_scope: list[str] | None = None
    path_scope: list[str] | None = None
    network_scope: list[str] | None = None
    output_budget: dict[str, object] | None = None
    risk_level: str = ""
    alternatives_attempted: list[str] | None = None
    escalation_target: str = ""


@dataclass(frozen=True)
class SetStatusParams:
    """Params bundle for set_status."""

    run_id: str
    status: str
    result: str = ""
    failure_type: str = ""


# LLM: 公开生命周期服务供宿主调用；启动条件写在原 creation/canonical 锁下完成，不能另选身份或在锁里启动进程。
# 类用途: 管理子代理授权、状态和准确执行轮，让 CLI 与调度器共用正式状态写入口。
class SubAgentLifecycleService:
    """Mutate lifecycle fields on subagent tasks through SubAgentManager."""

    def __init__(self, manager: Any):
        self.manager = manager

    # LLM: CLI 经配置宿主的正式生命周期入口调用原控制服务；宿主提供原会话、撤权与清理上下文，这里不另做判断或写入。
    # 函数用途: 对同一 run 执行 pause/abandon/resume，返回 control_task 的结构化回执。
    def control_task(self, host: Any, run_id: str, *, action: str) -> dict[str, object]:
        from ..task_control import control_task

        return control_task(host, run_id, action=action)

    # LLM: Equivalent capability requests are deduplicated against the latest canonical state in
    # one mutate transaction; GRANTED only reuses the actual canonical grant in full scope, never prose.
    # 相对范围先沿工具可信 cwd 冻结为绝对路径，再比较幂等身份；不按 Gateway 进程目录猜授权目标。
    # 函数用途: 原子登记准确路径的能力申请，复用已经存在的等价申请避免重复排队。
    def record_capability_request(
        self,
        run_id: str,
        params: RecordCapabilityRequestParams,
    ) -> CapabilityRequest:
        committed_request: list[CapabilityRequest] = []

        # LLM: Equivalence and append must observe the latest canonical request list under one
        # guard; otherwise two simultaneous tool calls can create duplicate OPEN requests.
        # 函数用途: 在权威锁内复用等价OPEN或同task真实grant完整覆盖的GRANTED申请，确实没有时才新增一条。
        def _request_reducer(task: SubAgentTask) -> None:
            from dataclasses import replace

            frozen = replace(params,
                path_scope=normalized_capability_paths(self.manager, task, params.path_scope),
                cwd_scope=normalized_capability_paths(self.manager, task, params.cwd_scope))
            request = find_equivalent_capability_request(task.capability_requests, frozen, task=task)
            if request is None:
                request = build_capability_request(run_id, frozen)
                task.capability_requests.append(request)
                task.updated_at = time.time()
            committed_request.append(request)

        self.manager.mutate(run_id, _request_reducer)
        return committed_request[0]

    # LLM: A grant and its exact request resolution are one lifecycle mutation. Ordinary and MCP
    # tool names must both enter persisted effective permissions while retaining typed audit fields.
    # 新授权冻结绝对路径；旧记录不改绑或静默迁移，owner 复核仍在同一事务内执行。
    # 函数用途: 给子代理准确目录授权，同步结清申请、合并工具，并让阻塞轮次重进待执行队列。
    def record_capability_grant(
        self,
        run_id: str,
        params: RecordCapabilityGrantParams,
    ) -> CapabilityGrant:
        committed_grant: list[CapabilityGrant] = []

        # LLM: This reducer executes only inside persistence.mutate and may touch capability fields
        # plus the grant timestamp; it must not perform network calls or nested canonical saves.
        # 函数用途: 在权威锁内幂等写入一条授权、结清对应申请并合并允许的工具和技能。
        def _grant_reducer(task: SubAgentTask) -> None:
            # 第一次grant前还能精确证明独立权限；旧混合账不可倒推或用展示manifest补权。
            if task.base_allowed_tools is None and not task.capability_grants:
                task.base_allowed_tools = list(task.allowed_tools)
            grant = next(
                (
                    item
                    for item in task.capability_grants
                    if str(item.request_id or "").strip()
                    == str(params.request_id or "").strip()
                ),
                None,
            )
            if grant is None:
                from dataclasses import replace

                paths = normalized_capability_paths(self.manager, task, params.path_scope)
                if params.expected_revision is not None and paths != params.path_scope:
                    raise CapabilityTargetChanged("授权路径已变化，请重新核对目标目录。")
                grant = build_capability_grant(run_id, replace(params, path_scope=paths))
            _ensure_grant_scope(self.manager, task, grant)
            if grant not in task.capability_grants:
                task.capability_grants.append(grant)
            for request in task.capability_requests:
                if str(request.id or "").strip() == str(params.request_id or "").strip():
                    current_status = str(request.status or "").strip()
                    if current_status not in {"OPEN", "GRANTED"}:
                        raise ValueError(
                            f"capability_request_already_resolved:{current_status}"
                        )
                    request.status = "GRANTED"
            task.allowed_skills = _merge_list(task.allowed_skills, grant.skills)
            # MCP 名称和普通工具名称最终都进入模型的同一工具快照；保留 grant.mcp_tools
            # 独立账本字段的同时，也必须把它并入 task 的持久有效权限，供孙代理继承上限。
            task.allowed_tools = _merge_list(
                task.allowed_tools,
                [*grant.tools, *grant.mcp_tools],
            )
            task.updated_at = time.time()
            committed_grant.append(grant)

        # 继承只消费检查时的同一子任务版本，不能跨过撤权、换父或并发裁决。
        task = self.manager.mutate(run_id, _grant_reducer, expected_revision=params.expected_revision)
        _reopen_capability_blocked_conversation_link(self.manager, task)
        return committed_grant[0]

    # LLM: An existing grant may resolve another request only after structural coverage. Reapply
    # both ordinary/MCP effective tools under the canonical guard without duplicating the grant.
    # 函数用途: 用已有授权原子结清另一条申请，并恢复其普通/MCP 权限和来源关联。
    def resolve_request_with_existing_grant(
        self,
        run_id: str,
        request_id: str,
        grant_id: str,
    ) -> CapabilityGrant:
        committed_grant: list[CapabilityGrant] = []

        # LLM: This reducer trusts only exact ids supplied by the structured router and confirms
        # both records still exist in the latest canonical state before changing request status.
        # 函数用途: 在权威锁内核对申请和已有授权，写入覆盖关系并合并实际允许能力。
        def _existing_grant_reducer(task: SubAgentTask) -> None:
            grant = next(
                (item for item in task.capability_grants if item.id == grant_id),
                None,
            )
            request = next(
                (item for item in task.capability_requests if item.id == request_id),
                None,
            )
            if grant is None or request is None:
                raise ValueError("capability_existing_grant_resolution_missing_record")
            _ensure_grant_scope(self.manager, task, grant)
            current_status = str(request.status or "").strip()
            if current_status not in {"OPEN", "GRANTED"}:
                raise ValueError(
                    f"capability_request_already_resolved:{current_status}"
                )
            request.status = "GRANTED"
            constraints = dict(request.constraints or {})
            constraints["covered_by_grant_id"] = grant.id
            request.constraints = constraints
            task.allowed_skills = _merge_list(task.allowed_skills, grant.skills)
            task.allowed_tools = _merge_list(
                task.allowed_tools,
                [*grant.tools, *grant.mcp_tools],
            )
            task.updated_at = time.time()
            committed_grant.append(grant)

        task = self.manager.mutate(run_id, _existing_grant_reducer)
        _reopen_capability_blocked_conversation_link(self.manager, task)
        return committed_grant[0]

    # LLM: A gap and its exact request terminal status are one mutation. Memory-route discovery is
    # computed before the lock, while only typed records and paths are committed inside it.
    # 函数用途: 原子登记能力缺口并结清对应申请，同时挂入后续需要读取的记忆规则路径。
    def record_capability_gap(
        self,
        run_id: str,
        params: RecordCapabilityGapParams,
    ) -> CapabilityGap:
        task = self.manager.load(run_id)
        injected_rule_paths, memory_routes = self._match_memory_routes(params.missing_capability, params.why_failed, task)
        gap = build_capability_gap(
            BuildCapabilityGapInput(run_id, task.goal, params, memory_routes, injected_rule_paths)
        )
        committed_gap: list[CapabilityGap] = []

        # LLM: Gap append and exact request resolution share one canonical reducer. A request that
        # already reached another terminal decision rejects this late conflicting resolution.
        # 函数用途: 原子记录能力缺口、结清对应申请并合并需要继续读取的规则路径。
        def _gap_reducer(current: SubAgentTask) -> None:
            existing = next(
                (
                    item
                    for item in current.capability_gaps
                    if params.request_id
                    and str(item.request_id or "").strip()
                    == str(params.request_id or "").strip()
                ),
                None,
            )
            selected = existing or gap
            if existing is None:
                current.capability_gaps.append(gap)
            for request in current.capability_requests:
                if str(request.id or "").strip() != str(params.request_id or "").strip():
                    continue
                current_status = str(request.status or "").strip()
                if current_status not in {"OPEN", "GAP"}:
                    raise ValueError(
                        f"capability_request_already_resolved:{current_status}"
                    )
                request.status = "GAP"
            if injected_rule_paths:
                current.context_manifest.required_read_paths = _merge_list(
                    current.context_manifest.required_read_paths,
                    injected_rule_paths,
                )
            current.updated_at = time.time()
            committed_gap.append(selected)

        if params.resolution_kind:
            gap.status = "CLOSED"
            gap.constraints = {**dict(gap.constraints or {}), "resolution_kind": params.resolution_kind}
        self.manager.mutate(run_id, _gap_reducer)
        return committed_gap[0]

    # LLM: 结构性拒绝（申请自身目录越过工作区、owner 或委托上界）与申请终态是同一次 canonical mutation：
    #   只把 OPEN（或须 fail-closed 的非法状态）推进到既有终态 CLOSED，并写 resolution_* 字符串审计字段；
    #   绝不改 allowed_tools、capability_grants、base_allowed_tools 或任何写目录。同申请同 resolution_kind
    #   的重放幂等；已被其它裁决结清的申请拒绝晚到的冲突结果。
    # 函数用途: 原子结清一条无法授权的能力申请，留下暂存重定向事实供子代理续跑与父级应用。
    def record_capability_redirect(
        self,
        run_id: str,
        params: RecordCapabilityRedirectParams,
    ) -> CapabilityRequest:
        request_id = str(params.request_id or "").strip()
        kind = str(params.resolution_kind or "").strip()
        if not request_id or not kind:
            raise ValueError("capability_redirect_requires_request_id_and_kind")
        facts = _redirect_resolution_facts(params)
        committed: list[CapabilityRequest] = []

        # LLM: 只在 persistence.mutate 锁内修改这一条申请的状态与 constraints，不做外部 IO。
        # 函数用途: 在最新 canonical 上幂等写入 CLOSED 与重定向审计字段。
        def _redirect_reducer(task: SubAgentTask) -> None:
            request = next(
                (item for item in task.capability_requests if str(item.id or "").strip() == request_id),
                None,
            )
            if request is None:
                raise ValueError("capability_redirect_missing_request")
            current_status = str(request.status or "").strip()
            constraints = dict(request.constraints or {})
            if current_status == "CLOSED" and constraints.get("resolution_kind") == kind:
                committed.append(request)
                return
            if not capability_request_requires_parent_resolution(current_status):
                raise ValueError(f"capability_request_already_resolved:{current_status}")
            request.status = "CLOSED"
            request.constraints = {**constraints, **facts, "resolution_resolved_at": f"{time.time():.3f}"}
            task.updated_at = time.time()
            committed.append(request)

        self.manager.mutate(run_id, _redirect_reducer)
        return committed[0]

    def set_status(
        self,
        params: str | SetStatusParams,
        status: str = "",
        *,
        result: str = "",
        failure_type: str = "",
    ) -> SubAgentTask:
        if isinstance(params, SetStatusParams):
            status_params = params
        else:
            status_params = SetStatusParams(
                run_id=params,
                status=status,
                result=result,
                failure_type=failure_type,
            )

        task = self.manager.load(status_params.run_id)
        normalized = normalize_task_status(status_params.status)
        task.status = normalized
        if status_params.result:
            task.result = status_params.result
        known_failure = known_failure_type(status_params.failure_type)
        if known_failure:
            task.failure_type = known_failure
        if task_status_in(normalized, SUBAGENT_WAKE_STATUSES):
            task.ended_at = time.time()
        task.updated_at = time.time()
        self.manager.save(task)
        return task

    # LLM: 条件比较与窄 mutation 同在 creation guard；launch/attempt/status 三者匹配才写，停止后的回执不得重新标 running。
    # 函数用途: 两种后台执行方式共用一个启动记录写入口，保留新任务字段和新进程身份。
    def update_background_start(
        self, run_id: str, update: BackgroundStartUpdate, *, channel_failure: bool = False, root_id: str = "",
    ) -> None:
        from ..runner_start import (
            assert_expected_runner_attempt,
            assert_runner_launch_root,
            runner_launch_creation_guard,
        )
        from ..task_control import task_control_blocks_execution

        manager = self.manager
        with runner_launch_creation_guard(manager, root_id):
            assert_expected_runner_attempt(manager, run_id, update.attempt_id, pending_only=update.replace_launch)

            # LLM: reducer 只读锁内最新 canonical 任务；抛错时不写文件，不能恢复旧 task 整体快照。
            # 函数用途: 原子校验这份回执的归属，并合并它负责的启动字段。
            def apply(task):
                assert_runner_launch_root(task, root_id)
                previous = (task.attributes or {}).get("background_start") or {}
                if task_status_in(task.status, SUBAGENT_HANDLED_TERMINAL_STATUSES):
                    raise RuntimeConflictError("任务已关闭，拒绝旧启动回执")
                if task_control_blocks_execution(task):
                    raise RuntimeConflictError("任务已暂停或控制待生效，拒绝迟到启动回执")
                if update.replace_launch:
                    if previous.get("status") in {"launching", "running"}:
                        raise RuntimeConflictError("已有启动尚未回收，拒绝重复接纳")
                    if manager.runtime_db is None and previous.get("launch_id") != update.launch_id:
                        raise RuntimeConflictError("文件启动不能更换原预留的宿主")
                elif (
                    previous.get("launch_id") != update.launch_id
                    or previous.get("attempt_id", "") != update.attempt_id
                    or previous.get("status") == "reclaimed"
                    or previous.get("status") in {"finished", "failed"} and update.status == "running"
                ):
                    raise RuntimeConflictError("后台启动回执已失效")
                task.attributes = dict(task.attributes or {})
                task.attributes["background_start"] = build_background_start_record(previous, update)
                if channel_failure:
                    task.status = TaskStatus.CHANNEL_ERROR.value
                    task.channel_status = "BROKEN"
                    task.failure_type = FailureType.BACKGROUND_DISPATCH_STARTUP.value
                    task.result = update.error

            manager.mutate(run_id, apply)

    # LLM: 派工调用方须传排队时的 expected_attempt_id；委托原生命周期实现，不在此重新查询 current。
    # 函数用途: 为子代理取得准确执行轮，直接调用与后台启动共用同一激活规则。
    def prepare_runner_attempt(
        self, run_id: str, *, retry_reason: str = "", expected_attempt_id: str | None = None,
    ) -> SubAgentTask:
        return prepare_runner_attempt_for_manager(
            self.manager, run_id, retry_reason=retry_reason, expected_attempt_id=expected_attempt_id,
        )

    def abandon_runner_attempt(self, run_id: str, attempt_id: str, *, reason: str = "") -> SubAgentTask:
        return abandon_runner_attempt_for_manager(self.manager, run_id, attempt_id, reason=reason)

    # LLM: This is the only task-lifecycle bridge from a dead runner-session
    # projection to runtime.db attempt authority; ready=False forbids requeue.
    # 函数用途: 在孤儿监督重新排队前，确认旧 runner attempt 已经安全结算。
    def checkpoint_stopped_runner(self, run_id: str, attempt: str, sid: str, *, now: float) -> str:
        """只补写原停止代次的退出物证，不重新停止。"""
        from ..cancellation import checkpoint_stopped_runner

        return checkpoint_stopped_runner(self.manager, run_id, attempt, sid, now=now)

    def advance_stale_eligibility(self, agent, *, deadline: float) -> bool:
        """只在原 owner 的监督车道推进一页。"""
        from .lifecycle_runner_attempts import advance_stale_eligibility

        if agent.subagents is not self.manager:
            raise ValueError("orphan supervision manager changed")
        return advance_stale_eligibility(agent, deadline=deadline)

    def reconcile_dead_runner_attempt(
        self,
        run_id: str,
        attempt_id: str,
        *,
        reason: str = "",
    ) -> dict[str, object]:
        return reconcile_dead_runner_attempt_for_manager(
            self.manager,
            run_id,
            attempt_id,
            reason=reason,
        )

    # LLM: Gateway 孤儿回收段专用；证明与收口规则见 lifecycle_runner_attempts.settle_orphaned_running_run。
    # 函数用途: 推进一页“执行者已退出却仍挂 RUNNING”的子代理结清，返回下一页游标（None 表示本轮走完）。
    def settle_orphaned_running_page(
        self,
        *,
        owner_home: object,
        after: str,
        deadline: float,
        limit: int,
        stale_after_seconds: object = None,
    ) -> str | None:
        return settle_orphaned_running_page_for_manager(
            self.manager,
            owner_home=owner_home,
            after=after,
            deadline=deadline,
            limit=limit,
            stale_after_seconds=stale_after_seconds,
        )

    def _match_memory_routes(
        self,
        missing_capability: str,
        why_failed: str,
        task: SubAgentTask,
    ) -> tuple[list[str], list[dict[str, str]]]:
        route_query = " ".join([missing_capability, why_failed, task.goal]).strip()
        if not route_query:
            return [], []
        try:
            index_path = (self.manager.workspace_root / "memory" / "routing" / "INDEX.md").resolve()
            if not index_path.exists():
                return [], []
            routes = load_routes(index_path)
            matches = match_routes(route_query, routes, limit=5)
            resolution = resolve_required_paths(matches, mode="strict", auto_read_limit=3)
            injected_rule_paths = list(dict.fromkeys([*resolution.required_read_paths, *resolution.candidate_paths]))
            memory_routes = [
                {
                    "route_id": match.route.route_id,
                    "source_file": match.route.authority_file(),
                    "inject_mode": match.route.inject_mode,
                }
                for match in matches
            ]
            return injected_rule_paths, memory_routes
        except Exception as exc:
            report = runtime_error_report(exc, context="capability_gap.memory_routes")
            return [], [_memory_route_load_error(report)]


# LLM: This projection update follows only the exact grant path. Canonical persistence may already
# have reduced BLOCKED to PENDING; both states are accepted here, while expected_status=blocked
# prevents a concurrent cancel/stop from being resurrected.
# 函数用途: 能力授权落盘后，仅把对应子代理被阻塞的会话链接恢复为可继续调度状态。
def _reopen_capability_blocked_conversation_link(manager: Any, task: SubAgentTask) -> None:
    """Reactivate only the exact blocked child link unlocked by a grant.

    Runner completion mirrors ``BLOCKED`` into the conversation task link.  A
    capability grant makes that same run eligible for its follow-up attempt,
    so the link must move back to ``active`` before the conversation lifecycle
    gate evaluates it.  The expected-status compare prevents a concurrent
    ``/stop`` or terminal transition from being resurrected.
    """

    task_status = str(getattr(task, "status", "") or "").strip().upper()
    if task_status not in {"BLOCKED", "PENDING"}:
        return
    if task_status == "BLOCKED" and (
        str(getattr(task, "failure_type", "") or "").strip().lower()
        != "capability_request"
    ):
        return
    store = getattr(manager, "conversation_store", None)
    update = getattr(getattr(store, 'tasks', None), 'update_status', None)
    if not callable(update):
        return
    try:
        update(
            {
                "task_id": str(getattr(task, "id", "") or ""),
                "status": "active",
                "expected_status": "blocked",
            }
        )
    except Exception as exc:
        attrs = dict(getattr(task, "attributes", {}) or {})
        attrs["capability_grant_conversation_reopen_error"] = runtime_error_report(
            exc,
            context="record_capability_grant.conversation.update_task_status",
        )
        task.attributes = attrs
        manager.save(task)


# LLM: constraints 合同是 dict[str, str]；这里只投影白名单里的暂存字段并统一加 resolution_ 前缀，
#   覆盖子代理自填的同名键，避免申请方伪造结清事实。
# 函数用途: 把重定向参数转换成写入申请 constraints 的字符串审计字段。
def _redirect_resolution_facts(params: RecordCapabilityRedirectParams) -> dict[str, str]:
    facts = {
        "resolution_kind": str(params.resolution_kind or "").strip(),
        "resolution_code": str(params.code or "").strip(),
    }
    if str(params.reason or "").strip():
        facts["resolution_reason"] = str(params.reason).strip()[:500]
    staging = params.staging if isinstance(params.staging, dict) else {}
    for key in ("target_path", "staging_location", "staging_ref", "expected_relative_location", "parent_apply_tool"):
        value = str(staging.get(key) or "").strip()
        if value:
            facts[f"resolution_{key}"] = value
    return facts


def _memory_route_load_error(report: dict[str, object]) -> dict[str, str]:
    return {
        "route_id": "_memory_route_load_error",
        "source_file": "",
        "inject_mode": "diagnostic",
        "context": str(report.get("context") or "capability_gap.memory_routes"),
        "category": str(report.get("category") or ""),
        "error_type": str(report.get("error_type") or ""),
        "message": str(report.get("message") or ""),
    }
