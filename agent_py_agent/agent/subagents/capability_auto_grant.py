"""子代理常规能力只在当前直属权限内自动结算，具体工具调用仍走原审批。"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..common.owner_memory import CHILD_MEMORY_REFUSAL, CHILD_MEMORY_WRITE_DENIED
from ..concurrency.exceptions import ConcurrencyConflictError
from ..tooling.write_boundary import WRITE_TOOL_NAMES
from .capability_scope import (
    CapabilityOwnerScopeViolation,
    _delete_only_request,
    capability_request_declares_target,
    child_memory_denied,
    child_memory_request_denied,
    grant_command_allowlist,
    request_scope_snapshot,
    scoped_constraints,
)
from .model_capabilities import capability_request_counts_as_open
from .services.lifecycle import CapabilityTargetChanged, RecordCapabilityGrantParams

# 常规内置工具:读/写/跑命令,全部只作用于文件系统围栏内,由 owner 墙 + 沙箱兜底。
ROUTINE_GRANT_TOOLS = frozenset(
    {"run_command", *WRITE_TOOL_NAMES, "read_file", "list_files", "search_text", "search"}
)
_SHELL_HINTS = frozenset({"shell", "controlled_exec"})
_NON_ROUTINE_CAPABILITY_TYPES = frozenset({"mcp", "network", "skill"})


@dataclass(frozen=True)
class RoutineGrantAssessment:
    """一条能力申请是否可机制层自动批,以及批下去的生效范围。"""

    eligible: bool
    blockers: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    path_scope: list[str] = field(default_factory=list)
    command_allowlist: list[str] = field(default_factory=list)


# LLM: 判据函数(纯逻辑,无副作用):全部客观事实,绝不解析自然语言。不批的每条原因
#   都进 blockers(可审计/可测);任一 blocker 即整单不批——不做"部分收窄后批"(收窄
#   会让子代理误以为拿到了它要的,还不如留给父级明确裁决)。
# 函数用途: 判定一条申请是不是"常规能力 + 范围全在任务沙箱内",能否机制层直接批。
def assess_routine_capability_request(
    task: Any,
    request: Any,
    *,
    extra_safe_roots: tuple[str, ...] = (),
) -> RoutineGrantAssessment:
    blockers = _routine_request_blockers(task, request, extra_safe_roots)
    if blockers:
        return RoutineGrantAssessment(eligible=False, blockers=blockers)
    requested_paths = _requested_paths(request)
    requested_tools = _clean_list(getattr(request, "requested_tools", []))
    commands = grant_command_allowlist(request)
    tools = list(requested_tools)
    if commands or _shell_capability_requested(request):
        tools = _merge_unique(tools, ["run_command"])
    # path_scope 同时可用于 shell cwd、命令目标或只读范围，不能反向推导出文件写
    # 能力。grant 只保留申请中明确列出的工具；runner_context_service 会在 grant
    # 真正包含任一 WRITE_TOOL_NAMES 成员时才把 path_scope 投影成写根。这样申请
    # run_command 不会旁生 write_file/edit_file/apply_patch，具体工具审批也无法被
    # 未申请的编辑器绕过。
    return RoutineGrantAssessment(
        eligible=True,
        tools=tools,
        # fallback 用 task 上的原始文本(而非 resolve 后的),与 write boundary 里其他根一致。
        path_scope=requested_paths or [_task_root_text(task)],
        command_allowlist=commands,
    )


# 函数用途: 收集一条申请不能自动批的全部客观原因(空列表=常规且在沙箱内)。
def _routine_request_blockers(task: Any, request: Any, extra_safe_roots: tuple[str, ...]) -> list[str]:
    blockers: list[str] = []
    if not capability_request_declares_target(request):
        blockers.append("no_structured_capability_target")
    if list(getattr(request, "requested_mcp_tools", []) or []):
        blockers.append("mcp_tools_requested")
    if list(getattr(request, "network_scope", []) or []):
        blockers.append("network_scope_requested")
    if list(getattr(request, "requested_skills", []) or []):
        blockers.append("skills_requested")
    capability_type = str(getattr(request, "capability_type", "") or "").strip().lower()
    if capability_type in _NON_ROUTINE_CAPABILITY_TYPES:
        blockers.append(f"capability_type_not_routine:{capability_type}")
    if str(getattr(request, "risk_level", "") or "").strip().lower() == "high":
        blockers.append("high_risk")
    non_routine = [tool for tool in _clean_list(getattr(request, "requested_tools", [])) if tool not in ROUTINE_GRANT_TOOLS]
    if non_routine:
        blockers.append("non_routine_tools:" + ",".join(non_routine))
    if _delete_only_request(request):
        # 纯删除申请走既有 task_trash/父级裁决通道,自动批出一张空 allowlist 毫无意义。
        blockers.append("delete_only_request")
    if (
        not _clean_list(getattr(request, "requested_tools", []))
        and not grant_command_allowlist(request)
        and not _shell_capability_requested(request)
    ):
        # path_scope 只是授权范围，不代表具体能力；自动批一张 tools=[] 的 grant
        # 不会改变运行时，却会触发无意义 context_refresh 并误导模型。
        blockers.append("no_effective_routine_grant")
    if not _task_root_text(task):
        blockers.append("no_task_workspace")
    safe_roots = _task_safe_roots(task, extra_safe_roots)
    out_of_sandbox = [raw for raw in _requested_paths(request) if not _within_any(raw, safe_roots)]
    if out_of_sandbox:
        blockers.append("path_out_of_sandbox:" + ",".join(out_of_sandbox))
    return blockers


# 函数用途: task 自己的工作区根(原始文本,fallback path_scope 与围栏判定共用)。
def _task_root_text(task: Any) -> str:
    if getattr(task, "parent_id", ""):
        return str(getattr(task, "agent_run_workspace_dir", "") or "").strip()
    return str(getattr(task, "task_workspace_dir", "") or getattr(task, "task_dir", "") or "").strip()


def _assigned_work_roots(task):
    """共享任务根和代理状态目录不能因宽泛的委派上限变成孩子的输出根。"""
    own = Path(task.agent_run_workspace_dir or "")
    if not own.is_absolute() or own.resolve() != own or own == Path(task.task_workspace_dir or ""):
        return []
    roots = [own]
    shared = Path(task.task_workspace_dir)
    constraints = task.attributes.get("delegation_constraints") or {}
    outputs = constraints.get("allowed_output_dirs") if isinstance(constraints, dict) else None
    for raw in outputs if isinstance(outputs, (tuple, list)) else ():
        root = Path(raw)
        if (root.is_absolute() and root.resolve() == root and not shared.is_relative_to(root)
                and not own.is_relative_to(root) and not root.is_relative_to(own.parent)):
            roots.append(root)
    return roots


# 函数用途: 申请里显式给出的路径范围(path_scope+cwd_scope,去空去重)。
def _requested_paths(request: Any) -> list[str]:
    return _clean_list(
        [*(getattr(request, "path_scope", None) or []), *(getattr(request, "cwd_scope", None) or [])]
    )


# 函数用途: 申请是否要 shell(带命令 / capability_type 或 needed_capability 声明 shell)。
def _shell_capability_requested(request: Any) -> bool:
    capability_type = str(getattr(request, "capability_type", "") or "").strip().lower()
    needed = str(getattr(request, "needed_capability", "") or "").strip().lower()
    return capability_type in _SHELL_HINTS or needed in _SHELL_HINTS


@dataclass(frozen=True)
class CapabilitySettlement:
    grant: Any = None
    reason_code: str = ""
    message: str = ""
    escalation_target: str = "parent"


def _scope_denial(task, tools, paths):
    permissions = task.effective_permissions
    if set(tools).intersection(permissions.get("disabled_tools", ())):
        return "PARENT_TOOL_UNAVAILABLE"
    if permissions.get("shell_access_mode") == "restricted" and (
        "run_command" in tools or WRITE_TOOL_NAMES.intersection(tools)
    ):
        return "RESTRICTED_PARENT"
    constraints = task.attributes.get("delegation_constraints")
    if constraints is None:
        return ""
    if not isinstance(constraints, dict) or constraints.get("actor_runtime", "native") != "native":
        return "DELEGATION_SCOPE_UNPROVEN"
    permitted = constraints.get("permitted_tools")
    if permitted and not set(tools).issubset(permitted):
        return "DELEGATION_TOOL_LIMIT"
    if "run_command" in tools and constraints.get("prohibited_actions"):
        return "DELEGATION_COMMAND_LIMIT"
    # 精确文件清单不能作为整棵目录的授权依据。
    writes = bool(WRITE_TOOL_NAMES.intersection(tools) or "run_command" in tools)
    roots = constraints.get("allowed_output_dirs", ())
    if writes and (roots or constraints.get("exact_write_set")):
        if any(not _within_any(p, [Path(r) for r in roots]) for p in paths):
            return "DELEGATION_WRITE_LIMIT"
    inputs = constraints.get("allowed_read_inputs", ())
    if inputs and any(not _within_any(p, [Path(r) for r in (*inputs, *roots)]) for p in paths):
        return "DELEGATION_READ_LIMIT"
    return ""


def _work_roots(task, owner):
    from ..path_access_policy import active_delegable_roots, recorded_delegable_scope

    scope = recorded_delegable_scope(task.delegable_scope_record)
    if scope is None or scope.owner_id != task.owner or scope.owner_root != owner:
        return ()
    return active_delegable_roots(scope, purpose="grant")


def _task_write_denial(path, owner, assigned_roots, *, explicit):
    from ..path_access_policy import TASK_ROOT_LAYOUT, task_root_containing

    if not path.is_relative_to(owner):
        return None
    namespace = path.relative_to(owner).parts[0].casefold()
    if not any(namespace == name for name, _ in TASK_ROOT_LAYOUT):
        return None
    root = task_root_containing(path, owner)
    if root is None:
        return _defer("PARENT_WRITE_LIMIT", "不能授予整个任务命名空间，请指定业务任务的输出目录。")
    parts = tuple(part.casefold() for part in path.relative_to(root).parts)
    # 自身工作目录始终是已分配根的首项。输出目录声明不能把其他代理状态变成业务目录。
    if parts[:2] == ("work", "agents") and not (assigned_roots and path.is_relative_to(assigned_roots[0])):
        return _defer("PARENT_WRITE_LIMIT", "目标属于其他代理运行状态目录，请改用业务任务的输出目录。")
    if any(root in assigned.parents and path.is_relative_to(assigned) for assigned in assigned_roots):
        return None
    if namespace == "runs":
        return _defer("PARENT_WRITE_LIMIT", "目标属于未分配的运行目录，请改用本代理工作目录或已分配的输出目录。")
    if not explicit:
        return _defer("PARENT_WRITE_LIMIT", "目标不在已分配的任务写入目录内，请改用分配目录或请直属父级明确裁决。")
    return None


def _check_inheritance(manager, task, tools, paths, *, outside_task, source, explicit, ancestors, audit):
    from ..contracts.protocol_status import SUBAGENT_TERMINAL_STATUSES
    from ..path_access_policy import PathAccessPolicy
    from ..settings.owner_permission_config import read_owner_tool_policy
    from ..user_space.approval_mode import deployment_approval_config
    from .capability_scope import partition_capability_paths_by_owner
    from .direct_parent_lifecycle import direct_child_scope_matches
    from .models import task_has_ended_status, task_status_in

    home = getattr(manager, "home_paths", None)
    if (home is None or not task.owner or task.owner != manager.owner_id or task.owner != home.owner_id
            or str(home.owner_home_dir) != manager.owner_scope_root or task_status_in(task.status, SUBAGENT_TERMINAL_STATUSES)):
        return _defer("OWNER_OR_RUN_MISMATCH")
    policy = read_owner_tool_policy(home)
    disabled = policy.get("disabled_tools", [])
    if not isinstance(disabled, list) or set(tools).intersection(disabled):
        return _defer("PARENT_TOOL_UNAVAILABLE")
    if outside_task or audit is not None:
        mode = policy.get("permission_mode") or deployment_approval_config(home).owner_default_permission_mode
        if outside_task and mode not in {"auto", "full-access"}:
            return _defer("OWNER_CONFIRMATION_REQUIRED")
        if audit is not None:
            audit["permission_mode"] = mode
    if partition_capability_paths_by_owner(manager, task, paths).rejected_paths:
        return _defer("PATH_OUTSIDE_OWNER_SCOPE")
    gate = PathAccessPolicy.from_values(owner_scope_root=home.owner_home_dir, agent_home_root=home.root)
    writes = WRITE_TOOL_NAMES.intersection(tools) or "run_command" in tools
    external = _work_roots(task, home.owner_home_dir)
    outside_owner = []
    if writes:
        own = _assigned_work_roots(task)
        forbidden = [Path(r).resolve() for r in (*task.forbidden_write_roots, *task.locked_files)]
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute() or path.resolve() != path:
            return _defer("CAPABILITY_PATH_CHANGED")
        if writes:
            # 子代理执行门允许更具体的根覆盖祖先禁写项，故在生成根之前先核对全部任务命名空间。
            if (path == home.owner_home_dir or _within_any(raw, forbidden)
                    or any(root.is_relative_to(path) for root in forbidden)):
                return _defer("PARENT_WRITE_LIMIT", "目标是用户根目录或与禁写范围重叠，请改用未受保护的输出子目录。")
            if denial := _task_write_denial(path, home.owner_home_dir, own, explicit=explicit):
                return denial
        if not path.is_relative_to(home.owner_home_dir):
            outside_owner.append(path)
            if not any(path.is_relative_to(root) for root in external):
                return _defer("PATH_OUTSIDE_OWNER_SCOPE")
        decision = gate.check_with_external_roots(path, external)
        if writes and decision.allowed:
            decision = gate.host_write_decision(path)
        if not decision.allowed:
            return _defer(decision.code, decision.message)
    if audit is not None:
        audit["matched_rule"] = ("delegated_external_root" if outside_owner else
                                 "owner_workspace" if outside_task else "assigned_workspace")
    if denial := _scope_denial(task, tools, paths):
        return _defer(denial)
    if source == "parent_creation_runtime_snapshot":
        from ..tooling.registry_auth import creation_snapshot_tool_grants
        from .capability_scope import task_creation_tool_authority

        if task.parent_id != task.root_id:
            return _defer("PARENT_RUN_MISSING")
        snapshot = task_creation_tool_authority(task)
        if audit is not None:
            audit["parent_snapshot_hash"] = snapshot.get("snapshot_hash", "")
        held = creation_snapshot_tool_grants(snapshot)
        return None if set(tools).issubset(held) else _defer("PARENT_AUTHORITY_UNPROVEN")
    if source != "parent_run_execution_context":
        return _defer("PARENT_AUTHORITY_UNPROVEN")
    if task.parent_id in ancestors or task.parent_id == task.id:
        return _defer("PARENT_RUN_MISMATCH")
    parent = manager.load(task.parent_id)
    if not direct_child_scope_matches(parent, task) or task_has_ended_status(parent):
        return _defer("PARENT_RUN_MISMATCH")
    if audit is not None:
        audit["parent_state_revision"] = parent.state_revision
    if outside_owner:
        parent_roots = _work_roots(parent, home.owner_home_dir)
        if any(not any(p.is_relative_to(root) for root in parent_roots) for p in outside_owner):
            return _defer("PATH_OUTSIDE_OWNER_SCOPE")
    if denial := _scope_denial(parent, tools, paths):
        return _defer(denial)
    from .capability_authority import task_tool_authority
    from .services.runner_context_service import _runner_allowed_tools

    # 仅由临时授权提供的工具必须仍然有效，且整份路径范围都在原授权内。
    parent_denials = {}
    valid = [g for g in current_context_grants(manager, parent, ancestors=ancestors | {task.id}, denials=parent_denials)
             if g.path_scope and all(Path(r).resolve() == Path(r) for r in g.path_scope)
             and all(_within_any(path, [Path(r) for r in g.path_scope]) for path in paths)
             and not g.command_allowlist and not g.network_scope]
    # 祖先暂时不可核实时，临时缺少的父工具或写根也不能被当作已撤销。
    uncertain = next((d for d in parent_denials.values() if not definitive_denial(d)), None)
    if writes:
        roots = _task_safe_roots(parent, parent.allowed_write_roots)
        roots.extend(Path(r) for g in valid if WRITE_TOOL_NAMES.intersection(g.tools) for r in g.path_scope)
        denied = [Path(r).resolve() for r in (*parent.forbidden_write_roots, *parent.locked_files)]
        if any(not _within_any(p, roots) or _within_any(p, denied)
               or any(r.is_relative_to(p) for r in denied) for p in paths):
            return uncertain or replace(_defer("PARENT_WRITE_LIMIT"), escalation_target="parent_of_parent")
    held = _runner_allowed_tools(parent, task_tool_authority(parent, grants=valid)[0])
    return None if set(tools).issubset(held) else uncertain or _defer("PARENT_TOOL_UNAVAILABLE")


def _authority_denial(manager, task, tools, paths, *, outside_task, source, explicit=False, ancestors=frozenset(), audit=None):
    try:
        return _check_inheritance(manager, task, tools, paths, outside_task=outside_task, source=source,
                                  explicit=explicit, ancestors=ancestors, audit=audit)
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return _defer("PARENT_AUTHORITY_UNPROVEN")


def _defer(code, message=""):
    if not message:
        message = {
            "no_structured_capability_target": "请明确申请的工具、命令或路径。",
            "no_effective_routine_grant": "只给路径无法确定要授权的操作。请补充精确工具名或命令。",
            "no_task_workspace": "没有可核实的任务目录，请由父级确认工作区。",
            "mcp_tools_requested": "申请包含 MCP 工具，请父级核对接入和授权范围。",
            "network_scope_requested": "申请包含网络目标，请父级核对允许访问的目标和网络策略。",
            "skills_requested": "申请包含技能，请父级核对可用技能及其准确标识。",
            "capability_type_not_routine": "外部能力需核对接入范围，请父级确认所需服务或技能。",
            "non_routine_tools": "申请包含非常规工具，请父级核对工具和允许的动作。",
            "high_risk": "申请标记为高风险，请父级核对具体操作，需用户确认时保留原审批。",
            "delete_only_request": "删除命令不能自动授权，请父级核对目标并改用任务回收站。",
            "path_out_of_sandbox": "路径超出可继承目录，请改写任务输出目录，由父级核对最终位置。",
            "PATH_OUTSIDE_OWNER_SCOPE": "目录不属于当前用户或已授权的工作根，请改用任务输出目录。",
            "OWNER_CONFIRMATION_REQUIRED": "用户当前使用确认模式，请父级先核对任务目录外的操作。",
            "OWNER_OR_RUN_MISMATCH": "任务已结束或归属不一致，请核对当前用户和运行编号。",
            "PARENT_WRITE_LIMIT": "直属父级没有目标目录写权，请改用现有写入范围。",
            "PARENT_RUN_MISSING": "无法读取直属父任务，请核对派发关系。",
            "PARENT_RUN_MISMATCH": "父任务已结束或谱系不匹配，请由当前直属父级重新核对派发关系。",
            "PARENT_AUTHORITY_UNPROVEN": "无法核实父级权限，请父级核对当前任务和用户策略。",
            "PARENT_TOOL_UNAVAILABLE": "当前策略或父级授权不含所需工具，请改用已有工具。",
            "RESTRICTED_PARENT": "当前执行模式受限，请改用只读工具或由父级申请授权。",
            "DELEGATION_SCOPE_UNPROVEN": "无法核实委派约束，请父级确认本次任务范围。",
            "DELEGATION_TOOL_LIMIT": "工具超出委派清单，请父级核对允许使用的工具。",
            "DELEGATION_COMMAND_LIMIT": "委派限制了命令操作，请父级核对禁止动作。",
            "DELEGATION_WRITE_LIMIT": "路径超出委派写入目录，请改用已分配的输出目录。",
            "DELEGATION_READ_LIMIT": "路径超出委派读取范围，请由父级提供已授权输入。",
            "CAPABILITY_PATH_CHANGED": "路径指向已变化，请重新核对实际目录。",
        }[code]
    return CapabilitySettlement(reason_code=code, message=message)


def settle_capability_request(manager, run_id, request_id, *, registry=None, extra_safe_roots=()):
    from .capability_scope import direct_parent_tool_authority
    from .role_templates import active_model_subagent_tools

    task = manager.load(run_id)
    request = next((item for item in task.capability_requests if item.id == request_id), None)
    if request is None or request.from_run_id != task.id or request.status not in {"OPEN", "GRANTED"}:
        return _defer("CAPABILITY_REQUEST_CHANGED", "申请已变化，请查看当前申请状态，勿重复提交。")
    roots = _assigned_work_roots(task) if task.parent_id else _task_safe_roots(task, ())
    outside = any(not _within_any(p, roots) for p in _requested_paths(request))
    # 只有真实委派边可以继承。额外候选根还须逐项通过原路径门、父权限和用户当前策略。
    home = getattr(manager, "home_paths", None)
    if task.parent_id and home is not None:
        extra_safe_roots = (*extra_safe_roots, str(home.owner_home_dir), *_work_roots(task, home.owner_home_dir))
    assessment = assess_routine_capability_request(task, request, extra_safe_roots=extra_safe_roots)
    if (task.parent_id and request.path_scope and not request.requested_commands and not request.cwd_scope
            and assessment.blockers == ["no_effective_routine_grant"]):
        # 仅申请目录时只能沿用已有文件工具，不能凭目录推导新增工具或命令。
        held = manager.runner_context.build_execution_context(task.id).allowed_tools
        existing = [name for name in held if name in ROUTINE_GRANT_TOOLS and name != "run_command"]
        if existing:
            assessment = assess_routine_capability_request(
                task, replace(request, requested_tools=existing), extra_safe_roots=extra_safe_roots)
    if child_memory_request_denied(manager, task, request) or (
        assessment.eligible and child_memory_denied(manager, task, assessment.tools, assessment.path_scope,
                                                    commands=request.requested_commands)
    ):
        if request.status == "OPEN":
            from .capability_route_service import settle_child_memory_denial

            settle_child_memory_denial(manager, task, request)
        return CapabilitySettlement(reason_code=CHILD_MEMORY_WRITE_DENIED, message=CHILD_MEMORY_REFUSAL,
                                    escalation_target="")
    if not assessment.eligible:
        code = assessment.blockers[0].partition(":")[0]
        return _defer(code)
    proof = {}
    if task.parent_id:
        tools = active_model_subagent_tools(assessment.tools)
        authority = direct_parent_tool_authority(manager, task, tools)
        if authority.snapshot_error_code or authority.unavailable_tools or not set(assessment.tools) <= set(tools):
            return _defer(authority.snapshot_error_code or "PARENT_TOOL_UNAVAILABLE",
                          "无法核实直属父级当前拥有所需工具，未授权。请父级核对工具权限。")
        if registry is None:
            return _defer("PARENT_AUTHORITY_UNPROVEN", "缺少当前工具目录，未授权。请由直属父级核对工具权限。")
        try:
            current = registry.runtime_snapshot(allowed_tools=tools, run_id=task.parent_id, wait_for_mcp=False)
        except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
            return _defer("PARENT_AUTHORITY_UNPROVEN", "无法核实当前工具目录，未授权。请由直属父级核对工具权限。")
        if not set(tools).issubset(current.available_tool_names):
            return _defer("PARENT_TOOL_UNAVAILABLE", "当前工具目录已收窄，未授权。请由父级核对可用工具后调整方案。")
        denial = _authority_denial(manager, task, tools, assessment.path_scope,
                                   outside_task=outside, source=authority.authority_source, audit=proof)
        if denial:
            return denial
        proof.update(parent_tool_authority=authority.to_dict(), outside_task=outside)
    if request.status == "GRANTED":
        for grant in current_context_grants(manager, task):
            if grant.request_id == request_id and grant.request_scope.get("resolved_by") == "capability_auto_grant":
                return CapabilitySettlement(grant)
        return _defer("CAPABILITY_GRANT_CHANGED", "授权已变更，请核对当前授权记录。")
    params = RecordCapabilityGrantParams(
        request_id=request_id, expected_revision=task.state_revision,
        grant_type=str(request.capability_type or "generic"),
        tools=assessment.tools,
        command_allowlist=assessment.command_allowlist,
        reason="宿主已核对常规能力与授权范围，具体调用仍须通过工具执行门。",
        constraints=scoped_constraints(request),
        path_scope=assessment.path_scope,
        output_budget=dict(request.output_budget or {}),
        risk_level=str(request.risk_level or ""),
        request_scope={**request_scope_snapshot(request), "resolved_by": "capability_auto_grant", **proof},
    )
    try:
        grant = manager.lifecycle.record_capability_grant(run_id, params)
    except (CapabilityTargetChanged, CapabilityOwnerScopeViolation):
        return _defer("CAPABILITY_PATH_CHANGED")
    except ConcurrencyConflictError:
        return _defer("CAPABILITY_REQUEST_CHANGED", "任务版本已变化，未按旧权限授权。请查看当前申请，勿重复提交。")
    _append_auto_grant_work_log(manager, run_id, request_id, assessment)
    return CapabilitySettlement(grant)


def explicit_inheritance_denial(manager, task, tools, paths, authority):
    """父级显式授予文件工具同样受当前目录权限约束，用户确认仍由具体调用处理。"""
    from .role_templates import active_model_subagent_tools

    required = active_model_subagent_tools(tools)
    if not set(required).issubset(authority.grantable_tools):
        return _defer("PARENT_TOOL_UNAVAILABLE")
    return _authority_denial(manager, task, required, paths,
                             outside_task=False, source=authority.authority_source, explicit=True)


def auto_grant_routine_request(manager, run_id, request_id, *, extra_safe_roots=()):
    return settle_capability_request(manager, run_id, request_id, extra_safe_roots=extra_safe_roots).grant


def inherited_grant_denial(manager, task, grant, *, ancestors=frozenset()):
    from .role_templates import active_model_subagent_tools

    if child_memory_denied(manager, task, [*grant.tools, *grant.mcp_tools], grant.path_scope,
                           commands=grant.command_allowlist):
        return _defer(CHILD_MEMORY_WRITE_DENIED, CHILD_MEMORY_REFUSAL)
    scope = grant.request_scope
    if not isinstance(scope, dict) or "outside_task" not in scope:
        return None
    proof = scope.get("parent_tool_authority")
    if (not isinstance(proof, dict) or task.parent_id != proof.get("parent_run_id")
            or not set(grant.tools).issubset(proof.get("grantable_tools", ()))):
        return _defer("PARENT_AUTHORITY_UNPROVEN")
    return _authority_denial(manager, task, active_model_subagent_tools(grant.tools),
        grant.path_scope, outside_task=scope.get("outside_task") is not False,
        source=proof.get("authority_source"), ancestors=ancestors,
        explicit=scope.get("resolved_by") in {"resolve_capability_requests", "parent_capability_review"})


def current_context_grants(manager, task, *, ancestors=frozenset(), now=None, denials=None, registry=None):
    """只读投影。只有当前执行轮可将自己的失效授权重新交给父级。"""
    from .capability_authority import valid_task_grants

    for grant in valid_task_grants(task, now=now):
        denial = inherited_grant_denial(manager, task, grant, ancestors=ancestors)
        if (denial is None and registry is not None and "outside_task" in (grant.request_scope or {})
                and set(grant.tools).intersection(getattr(registry, "disabled_tool_names", ()))):
            denial = _defer("PARENT_TOOL_UNAVAILABLE")
        if denial is None:
            yield grant
        elif denials is not None:
            denials[grant.request_id] = denial


def definitive_denial(denial):
    """只有已证实的拒绝才能截止授权。读取失败、缺证和未识别的码仅收窄本次调用。"""
    return denial.reason_code in {
        CHILD_MEMORY_WRITE_DENIED,
        "OWNER_CONFIRMATION_REQUIRED", "PARENT_TOOL_UNAVAILABLE", "PARENT_WRITE_LIMIT",
        "RESTRICTED_PARENT", "PARENT_RUN_MISMATCH", "CAPABILITY_PATH_CHANGED",
        "DELEGATION_TOOL_LIMIT", "DELEGATION_COMMAND_LIMIT", "DELEGATION_WRITE_LIMIT", "DELEGATION_READ_LIMIT",
        "PATH_OUTSIDE_OWNER_SCOPE", "PATH_OWNER_SCOPE_BLOCKED", "PATH_CROSS_OWNER_BLOCKED",
        "PATH_ADMIN_GRANTS_BLOCKED", "PATH_DANGEROUS_ROOT_BLOCKED", "PATH_CREDENTIAL_FILE_BLOCKED",
        "PATH_HOST_MANAGED_STORE_BLOCKED", "PATH_HOST_CREDENTIAL_BLOCKED", "PATH_HOST_STATE_WRITE_BLOCKED",
        "PATH_HOST_CONFIG_WRITE_BLOCKED", "PERSONA_WRITE_REQUIRES_TOOL",
    }


def requeue_revoked_grants(manager, task, denials):
    """保留原终态和授权证据。用同一次 CAS 截止失效授权并登记新的申请号。"""
    import time

    from .capability_request_identity import find_equivalent_capability_request
    from .models import task_has_ended_status
    from .utils import _new_id

    if (task_has_ended_status(task) or not task.parent_id or task.owner != manager.owner_id
            or task.owner != manager.home_paths.owner_id):
        return []
    originals = {r.id: r for r in task.capability_requests
                 if r.status == "GRANTED" and r.from_run_id == task.id and r.id in denials
                 and definitive_denial(denials[r.id])}
    if not originals:
        return []
    renewed = []

    def renew(current):
        now = time.time()
        for grant in current.capability_grants:
            original = originals.get(grant.request_id)
            proof = (grant.request_scope or {}).get("parent_tool_authority")
            if (not original or grant.grant_to_run_id != current.id or not isinstance(proof, dict)
                    or proof.get("parent_run_id") != current.parent_id or grant.request_scope.get("revoked_reason_code")):
                continue
            denial = denials[original.id]
            grant.expires_at = now
            grant.request_scope = {**grant.request_scope, "revoked_reason_code": denial.reason_code,
                                   "revoked_message": denial.message}
            current.updated_at = now
            if denial.reason_code == CHILD_MEMORY_WRITE_DENIED:
                continue
            pending = find_equivalent_capability_request(current.capability_requests, original)
            if pending is None:
                pending = replace(original, id=_new_id("capreq"), status="OPEN", created_at=now)
                current.capability_requests.append(pending)
                renewed.append((pending, denial))
            grant.request_scope["replacement_request_id"] = pending.id

    committed = manager.mutate(task.id, renew, expected_revision=task.state_revision)
    return [(committed, request, denial) for request, denial in renewed]


# 函数用途: 该 run 所有 OPEN 申请逐条尝试自动批,返回批成的 grant 列表(wake 端兜底用)。
def auto_grant_open_requests(manager: Any, run_id: str, *, registry=None, extra_safe_roots: tuple[str, ...] = ()) -> list[Any]:
    try:
        task = manager.load(run_id)
    except FileNotFoundError:
        return []
    open_ids = [
        str(getattr(item, "id", "") or "")
        for item in (getattr(task, "capability_requests", None) or [])
        if capability_request_counts_as_open(getattr(item, "status", "OPEN"))
    ]
    grants = []
    for request_id in open_ids:
        if not request_id:
            continue
        grant = settle_capability_request(manager, run_id, request_id, registry=registry, extra_safe_roots=extra_safe_roots).grant
        if grant is not None:
            grants.append(grant)
    return grants


# 函数用途: 围栏基准=任务自己的工作区目录 + 子代理体系 workspace(调用方可补充);
#   刻意不含主代理更宽的 workspace_roots——自动批宁窄勿宽,越界留给父级裁决。
def _task_safe_roots(task: Any, extra_safe_roots: tuple[str, ...]) -> list[Path]:
    roots: list[Path] = []
    for raw in (
        getattr(task, "task_workspace_dir", ""),
        getattr(task, "task_dir", ""),
        *extra_safe_roots,
    ):
        text = str(raw or "").strip()
        if text:
            roots.append(Path(text).expanduser().resolve(strict=False))
    return roots


def _within_any(raw: str, roots: list[Path]) -> bool:
    target = Path(raw).expanduser().resolve(strict=False)
    for root in roots:
        if target == root:
            return True
        try:
            target.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _clean_list(value: Any) -> list[str]:
    items = [str(item or "").strip() for item in (value or [])]
    return list(dict.fromkeys([item for item in items if item]))


def _merge_unique(base: list[str], extra: list[str]) -> list[str]:
    return list(dict.fromkeys([*base, *extra]))


def _append_auto_grant_work_log(manager: Any, run_id: str, request_id: str, assessment: RoutineGrantAssessment) -> None:
    try:
        task = manager.load(run_id)
        manager.actions._append_task_work_log(
            task,
            f"capability_auto_grant: request {request_id} 常规能力机制层自动批,"
            f"tools={','.join(assessment.tools) or 'none'} path_scope={','.join(assessment.path_scope) or 'none'}。",
        )
    except Exception:
        # work log 只是给人看的痕迹,批账(grant)已落盘;记不上不能推翻授权本身。
        import logging

        logging.getLogger(__name__).warning("capability_auto_grant work log failed (run_id=%s)", run_id, exc_info=True)


__all__ = [
    "ROUTINE_GRANT_TOOLS",
    "RoutineGrantAssessment",
    "settle_capability_request",
    "current_context_grants",
    "assess_routine_capability_request",
    "auto_grant_open_requests",
    "auto_grant_routine_request",
]
