
# LLM: 能力路由只收窄既有工作根和直属父快照；工具名与动作令牌一并传承，显式/语义/生命周期不得按自然语言扩权。
# 模块用途: 汇总能力申请范围，仅消费当前用户或既有声明工作根，并保持直属父级工具上限。
from __future__ import annotations

import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts.gates.command_policy import command_source_too_large
from ..tooling.registry_auth import (
    CATALOG_ONLY_TOOL_GRANT,
    action_ceilings,
    creation_snapshot_tool_grants,
    intersect_tool_grants,
    normalize_tool_grants,
    snapshot_tool_grants,
)
from ..tooling.versioned_input_decoder import business_domain_actions, retired_tool_aliases
from .model_capabilities import DIRECT_PARENT_TOOL_AUTHORITY_ATTR, CapabilityRequest
from .model_task import SubAgentTask
from .utils import _merge_list

if TYPE_CHECKING:
    from .services.lifecycle import RecordCapabilityGrantParams

_DELETE_COMMAND_REQUESTS = frozenset({"rm", "rmdir", "unlink"})
_SHELL_CAPABILITY_HINTS = frozenset({"shell", "controlled_exec"})
_CREATION_TOOL_AUTHORITY: ContextVar[dict[str, object] | None] = ContextVar(
    "subagent_creation_tool_authority",
    default=None,
)


# LLM: This immutable decision is the only transport shape for owner-bound path checks; callers
# must not reconstruct allowed/rejected sets from prose.
# 类用途: 保存能力目录经过用户边界校验后的允许项、拒绝项和权威用户根目录。
@dataclass(frozen=True)
class CapabilityPathScopeDecision:
    """Structured owner-bound decision for requested capability paths."""

    allowed_paths: tuple[str, ...]
    rejected_paths: tuple[str, ...]
    owner_scope_root: str = ""


# LLM: This immutable snapshot is the only authority fact a parent-resolution model and the
# hard grant gate may share. It is derived from the exact parent run or root ToolRuntimeSnapshot,
# never from goal/problem/evidence prose or the child's claimed allowed_tools list.
# 类用途: 保存一条工具申请在直属父级当前权限内可授予和不可授予的精确工具集合。
@dataclass(frozen=True)
class CapabilityToolAuthorityDecision:
    """Structured direct-parent tool authority for one capability request."""

    parent_run_id: str
    authority_source: str
    requested_tools: tuple[str, ...]
    grantable_tools: tuple[str, ...]
    unavailable_tools: tuple[str, ...]
    snapshot_error_code: str = ""

    # LLM: Keep the model-visible shape versioned and machine-authored; callers must not add
    # inferred approval or completion claims around this payload.
    # 函数用途: 输出 capability wake、工具结果和审计共用的结构化父级权限快照。
    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": "capability_parent_tool_authority.v1",
            "parent_run_id": self.parent_run_id,
            "authority_source": self.authority_source,
            "requested_tools": list(self.requested_tools),
            "grantable_tools": list(self.grantable_tools),
            "unavailable_tools": list(self.unavailable_tools),
            "has_tool_request": bool(self.requested_tools),
            "all_requested_tools_grantable": bool(self.requested_tools) and not self.unavailable_tools,
            "snapshot_error_code": self.snapshot_error_code,
            "capability_resolution_requires_user_approval": False,
            "dangerous_tool_call_approval_is_separate": True,
        }


# LLM: This exception is the defense-in-depth boundary at canonical grant persistence. Routers
# should normally convert the same decision into a typed GAP before reaching this exception.
# 类用途: 表示某张能力授权试图越过用户目录硬墙，并携带可审计的拒绝路径。
class CapabilityOwnerScopeViolation(ValueError):
    # LLM: Preserve the typed decision on the exception for audits and tests; the message is only
    # diagnostic and must never be parsed to make an authorization decision.
    # 函数用途: 构造越界授权异常，并保留完整结构化路径裁决。
    def __init__(self, decision: CapabilityPathScopeDecision):
        self.decision = decision
        rejected = ",".join(decision.rejected_paths)
        super().__init__(f"CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE:{rejected}")


# LLM: Only the path set that would be copied into a grant is authoritative here. cwd_scope is a
# fallback, matching scoped_grant_params; combining both would reject an unused descriptive field.
# 函数用途: 取得能力申请真正会进入授权账本的目录范围。
def effective_request_path_scope(request: CapabilityRequest) -> list[str]:
    values = request.path_scope or request.cwd_scope
    return list(dict.fromkeys(str(item or "").strip() for item in values if str(item or "").strip()))


# LLM: problem/expected_output/needed_capability prose never identifies grant authority. A
# request is actionable only when an exact structured target exists, except the existing typed
# shell aliases whose runtime meaning is exactly run_command. Keep this shared by the tool input
# gate and auto-grant defense so malformed legacy/imported records cannot produce empty grants.
# 函数用途: 判断能力申请是否明确写出了要授权的工具、命令、目录、网络或 Skill；空申请直接拒绝。
def capability_request_declares_target(request: Any) -> bool:
    list_fields = (
        "requested_tools",
        "requested_mcp_tools",
        "requested_skills",
        "requested_commands",
        "path_scope",
        "cwd_scope",
        "network_scope",
    )
    if any(
        any(str(item or "").strip() for item in (getattr(request, field, None) or []))
        for field in list_fields
    ):
        return True
    capability_type = str(getattr(request, "capability_type", "") or "").strip().lower()
    needed = str(getattr(request, "needed_capability", "") or "").strip().lower()
    return capability_type in _SHELL_CAPABILITY_HINTS or needed in _SHELL_CAPABILITY_HINTS


# LLM: requested_tools and requested_mcp_tools are exact model-facing registry names. Do not
# fuzzy-match prefixes, capability prose, server labels, or tool descriptions into authority.
# 函数用途: 合并普通工具和 MCP 工具申请，得到父级授权硬门使用的唯一精确名称列表。
def requested_capability_tool_names(request: CapabilityRequest) -> list[str]:
    return _merge_list(
        list(getattr(request, "requested_tools", []) or []),
        list(getattr(request, "requested_mcp_tools", []) or []),
    )


# LLM: MCP aliases in either request field resolve only by an exact, unique leaf-name match inside
# the direct parent's authoritative snapshot. Move proven MCP names into the MCP audit field;
# ambiguous or absent names remain in their original field and therefore fail closed later.
# 函数用途: 规范普通/MCP 申请字段，把唯一命中的 MCP 短名归到完整 MCP 名，重名或未知时不猜。
def canonical_capability_tool_request_fields(
    agent_or_manager: Any,
    task: SubAgentTask,
    requested_tools: list[str] | tuple[str, ...],
    requested_mcp_tools: list[str] | tuple[str, ...],
) -> tuple[list[str], list[str]]:
    available, _source, _error_code = _direct_parent_available_tools(
        agent_or_manager,
        task,
    )
    ordinary: list[str] = []
    mcp: list[str] = []

    # LLM: A short MCP alias is safe only when one exact leaf exists inside this parent's
    # authoritative snapshot. Full but unavailable MCP names stay unresolved for the hard gate.
    # 函数用途: 在父级工具快照中解析唯一 MCP 短名；完整、重名或未知名称不做模糊猜测。
    def _unique_mcp_name(name: str) -> str:
        if name in available and name.startswith("mcp__"):
            return name
        if name.startswith("mcp__"):
            return ""
        candidates = sorted(
            item
            for item in available
            if item.startswith("mcp__") and item.rsplit("__", 1)[-1] == name
        )
        return candidates[0] if len(candidates) == 1 else ""

    for raw_name in requested_tools:
        name = str(raw_name or "").strip()
        if not name:
            continue
        resolved_mcp = _unique_mcp_name(name) if name not in available else ""
        if name.startswith("mcp__"):
            resolved_mcp = name
        target = mcp if resolved_mcp else ordinary
        resolved = resolved_mcp or name
        if resolved not in target:
            target.append(resolved)
    for raw_name in requested_mcp_tools:
        name = str(raw_name or "").strip()
        if not name:
            continue
        resolved = _unique_mcp_name(name) or name
        if resolved not in mcp:
            mcp.append(resolved)
    ordinary = [item for item in ordinary if item not in mcp]
    return ordinary, mcp


# LLM: 从Tool Gateway不可变执行快照复制名字和动作令牌，不接受child同名字段伪造；与create_policy和恢复测试同步。
# 函数用途: 把父代理创建 child 当轮的真实工具上限压成可持久化快照，供跨进程能力裁决复用。
def creation_tool_authority_snapshot(runtime_snapshot: Any) -> dict[str, object]:
    authority = {
        "schema_version": "direct_parent_tool_authority.v1",
        "parent_run_id": str(getattr(runtime_snapshot, "run_id", "") or ""),
        "available_tool_names": sorted(
            str(item or "").strip()
            for item in (getattr(runtime_snapshot, "available_tool_names", ()) or ())
            if str(item or "").strip()
        ),
        "snapshot_hash": str(getattr(runtime_snapshot, "snapshot_hash", "") or ""),
        "tool_grants": snapshot_tool_grants(runtime_snapshot),
        "owner_type": str(getattr(runtime_snapshot, "owner_type", "") or ""),
    }
    ceiling = getattr(runtime_snapshot, "owner_network_ceiling", None)
    if ceiling is not None:
        enabled, egress = ceiling
        if not enabled or (egress is not None and egress.restricts):
            authority["network_ceiling"] = {"enabled": enabled, "egress": egress.to_record() if egress is not None else None}
    # 父回合冻结的接入面随创建上限一起交给子代理；通用接入面不写此键，旧快照字节不变。
    surface = getattr(runtime_snapshot, "surface", "")
    if isinstance(surface, str) and surface:
        authority["tool_surface"] = surface
    return authority


# LLM: The scoped Tool Gateway handler binds creation authority through a ContextVar so concurrent
# tool calls cannot leak snapshots and internal host facts never pollute public/idempotency params.
# 函数用途: 在一次 create_subagents handler 内临时绑定父回合工具快照，退出时可靠恢复旧上下文。
@contextmanager
def bind_creation_tool_authority(runtime_snapshot: Any) -> Iterator[None]:
    token = _CREATION_TOOL_AUTHORITY.set(
        creation_tool_authority_snapshot(runtime_snapshot)
    )
    try:
        yield
    finally:
        _CREATION_TOOL_AUTHORITY.reset(token)


# LLM: Creation policy reads a defensive copy of the current host binding. No caller may mutate
# the ContextVar value after one child has persisted it.
# 函数用途: 读取当前派工工具调用绑定的父级权限快照；普通内部创建没有绑定时返回空对象。
def current_creation_tool_authority() -> dict[str, object]:
    return dict(_CREATION_TOOL_AUTHORITY.get() or {})


# LLM: Only a versioned creation snapshot whose parent id matches the canonical child edge is
# authoritative. Invalid or model-authored lookalikes fail closed and never become grant input.
# 函数用途: 从 child 状态读取创建它的父回合工具快照，并核对父子编号没有漂移。
def task_creation_tool_authority(task: SubAgentTask) -> dict[str, object]:
    attrs = getattr(task, "attributes", {})
    raw = attrs.get(DIRECT_PARENT_TOOL_AUTHORITY_ATTR) if isinstance(attrs, dict) else None
    snapshot = dict(raw) if isinstance(raw, dict) else {}
    if snapshot.get("schema_version") != "direct_parent_tool_authority.v1":
        return {}
    parent_run_id = str(snapshot.get("parent_run_id") or "").strip()
    expected_parent = str(getattr(task, "parent_id", "") or "").strip()
    if not parent_run_id or parent_run_id != expected_parent:
        return {}
    names = snapshot.get("available_tool_names")
    if not isinstance(names, list):
        return {}
    snapshot["available_tool_names"] = list(
        dict.fromkeys(str(item or "").strip() for item in names if str(item or "").strip())
    )
    return snapshot


# LLM: A nested parent can grant only its rebuilt effective execution-context tools, including
# prior ordinary/MCP grants and disabled-tool policy; a root parent uses its immutable runtime
# snapshot. Snapshot failure is fail-closed.
# 函数用途: 判断直属父级当前是否真的持有申请中的工具，供模型裁决事实和落账硬门共同使用。
def direct_parent_tool_authority(
    agent_or_manager: Any,
    task: SubAgentTask,
    requested_tools: list[str] | tuple[str, ...],
) -> CapabilityToolAuthorityDecision:
    requested = tuple(
        dict.fromkeys(
            str(item or "").strip()
            for item in requested_tools
            if str(item or "").strip()
        )
    )
    parent_run_id = str(getattr(task, "parent_id", "") or "").strip()
    parent_grants, source, error_code = _direct_parent_tool_grants(
        agent_or_manager,
        task,
    )
    req_norm = normalize_tool_grants(list(requested))
    req_ceilings = action_ceilings(req_norm)
    req_bare = {entry for entry in req_norm if ":" not in entry}
    inter = intersect_tool_grants(req_norm, parent_grants)
    inter_ceilings = action_ceilings(inter)
    inter_bare = {entry for entry in inter if ":" not in entry}
    domain_actions = business_domain_actions()
    aliases = retired_tool_aliases()
    grantable_items: list[str] = []
    unavailable_items: list[str] = []
    for item in requested:
        if item in {CATALOG_ONLY_TOOL_GRANT, "list_tools"} or item in aliases:
            single = normalize_tool_grants([item])
            ok = bool(single) and intersect_tool_grants(single, parent_grants) == single
        elif ":" in item:
            tool_part, sep, act_part = item.partition(":")
            valid_domain_act = (
                act_part in domain_actions[tool_part]
                if tool_part in domain_actions
                else (act_part in {"search", "catalog"} if tool_part == "tool_search" else True)
            )
            ok = (
                bool(sep and tool_part and act_part and ":" not in act_part)
                and valid_domain_act
                and tool_part in req_bare
                and tool_part in inter_bare
                and (inter_ceilings.get(tool_part) is None or act_part in inter_ceilings[tool_part])
            )
        elif item in req_ceilings:
            requested_acts = req_ceilings[item]
            valid_acts = (
                requested_acts <= frozenset(domain_actions[item])
                if item in domain_actions
                else (requested_acts <= frozenset({"search", "catalog"}) if item == "tool_search" else True)
            )
            ok = (
                valid_acts
                and item in inter_bare
                and (inter_ceilings.get(item) is None or inter_ceilings[item] == requested_acts)
            )
        else:
            ok = item in inter_bare and item not in inter_ceilings
        if ok:
            grantable_items.append(item)
        else:
            unavailable_items.append(item)
    return CapabilityToolAuthorityDecision(
        parent_run_id=parent_run_id,
        authority_source=source,
        requested_tools=requested,
        grantable_tools=tuple(grantable_items),
        unavailable_tools=tuple(unavailable_items),
        snapshot_error_code=error_code,
    )


def _direct_parent_available_tools(
    agent_or_manager: Any,
    task: SubAgentTask,
) -> tuple[set[str], str, str]:
    parent_grants, source, error_code = _direct_parent_tool_grants(
        agent_or_manager,
        task,
    )
    available = {item for item in parent_grants if ":" not in item}
    if CATALOG_ONLY_TOOL_GRANT in parent_grants:
        available.discard("tool_search")
        available.add("list_tools")
    return available, source, error_code


# LLM: 真实父记录优先，可信创建快照回退与角色归一共用动作证据转换；保留精确动作上界，旧v1缺失动作证据时拒绝完整发现且给结构化原因。
# 函数用途: 读取直属父级真实工具与精确动作上界，防止能力申请放宽父级上界。
def _direct_parent_tool_grants(
    agent_or_manager: Any,
    task: SubAgentTask,
) -> tuple[list[str], str, str]:
    manager = getattr(agent_or_manager, "subagents", None)
    if manager is None and callable(getattr(agent_or_manager, "load", None)):
        manager = agent_or_manager
    parent_run_id = str(getattr(task, "parent_id", "") or "").strip()
    parent_task = None
    if parent_run_id and manager is not None and callable(getattr(manager, "load", None)):
        try:
            parent_task = manager.load(parent_run_id)
        except (FileNotFoundError, TypeError, ValueError):
            parent_task = None
        except OSError:
            return [], "parent_run_execution_context", "PARENT_TOOL_SNAPSHOT_UNAVAILABLE"
    if parent_task is not None:
        try:
            parent_context = manager.runner_context.build_execution_context(parent_run_id)
            grants_list = normalize_tool_grants([
                str(item or "").strip()
                for item in (parent_context.allowed_tools or [])
                if str(item or "").strip()
            ])
            source = "parent_run_execution_context"
            error_code = ""
        except Exception:
            grants_list = []
            source = "parent_run_execution_context"
            error_code = "PARENT_TOOL_SNAPSHOT_UNAVAILABLE"
    else:
        creation_snapshot = task_creation_tool_authority(task)
        if creation_snapshot:
            grants_list = creation_snapshot_tool_grants(creation_snapshot)
            grants = creation_snapshot.get("tool_grants")
            source = "parent_creation_runtime_snapshot"
            error_code = ""
            if ("tool_search" in creation_snapshot["available_tool_names"]
                    and (not isinstance(grants, list) or not {"tool_search", CATALOG_ONLY_TOOL_GRANT}.intersection(grants))):
                error_code = "PARENT_TOOL_ACTION_EVIDENCE_MISSING"
        elif parent_run_id:
            # 有委派边却缺失可信父证据时拒绝新增授权，不能把owner全权冒充父级上界。
            grants_list = []
            source = "parent_creation_runtime_snapshot"
            error_code = "PARENT_CREATION_SNAPSHOT_MISSING"
        else:
            # 仅无委派父边的历史根任务保留同owner兼容来源，失败仍拒绝。
            try:
                registry = agent_or_manager.tools
                snapshot = registry.runtime_snapshot(run_id=parent_run_id)
                grants_list = normalize_tool_grants(snapshot_tool_grants(snapshot))
                source = "legacy_process_runtime_snapshot"
                error_code = "PARENT_CREATION_SNAPSHOT_MISSING"
            except Exception:
                grants_list = []
                source = "legacy_process_runtime_snapshot"
                error_code = "PARENT_TOOL_SNAPSHOT_UNAVAILABLE"
    return grants_list, source, error_code


# LLM: 墙外只消费本task既有工作根；根和每个墙外target都过原继承过滤，宽祖先根不得穿透foreign/宿主。owner内原语义不变，manager宽workspace不是授权，路径沿准确child cwd。
# 函数用途: 区分用户自有目录、既有声明工作根与越界目标，防止宽祖先根带入foreign或宿主路径。
def partition_capability_paths_by_owner(
    manager: Any,
    task: SubAgentTask,
    paths: list[str] | tuple[str, ...],
) -> CapabilityPathScopeDecision:
    cleaned = tuple(
        dict.fromkeys(str(item or "").strip() for item in paths if str(item or "").strip())
    )
    from ..path_access_policy import (
        delegable_path_decision,
        in_delegation_owner_root,
        recorded_delegable_scope,
    )

    owner_text = str(getattr(manager, "owner_scope_root", "") or "").strip()
    scope = recorded_delegable_scope(getattr(task, "delegable_scope_record", None), owner_scope=owner_text)
    if scope is not None:
        allowed, rejected = [], []
        for raw in cleaned:
            target = resolve_capability_scope_path(manager, task, raw)
            bucket = allowed if target is not None and (
                in_delegation_owner_root(scope, target)
                or delegable_path_decision(scope, target, purpose="grant").allowed
            ) else rejected
            bucket.append(raw)
        return CapabilityPathScopeDecision(tuple(allowed), tuple(rejected), str(scope.owner_root or owner_text))
    if not owner_text:
        return CapabilityPathScopeDecision(cleaned, (), "")
    try:
        owner_root = Path(owner_text).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return CapabilityPathScopeDecision((), cleaned, owner_text)
    from ..path_access_policy import inheritable_declared_work_roots

    declared = tuple(Path(root) for root in inheritable_declared_work_roots(
        getattr(task, "allowed_write_roots", ()), owner_home=owner_root))
    allowed: list[str] = []
    rejected: list[str] = []
    for raw in cleaned:
        target = resolve_capability_scope_path(manager, task, raw)
        own = target is not None and _path_is_within(target, owner_root)
        external = (target is not None
            and bool(inheritable_declared_work_roots([str(target)], owner_home=owner_root))
            and any(_path_is_within(target, root) for root in declared))
        bucket = allowed if own or external else rejected
        bucket.append(raw)
    return CapabilityPathScopeDecision(tuple(allowed), tuple(rejected), str(owner_root))


# LLM: Canonical grant writers call this even if a router already checked the request. This keeps
# future or legacy callers from persisting an impossible grant that would create wake/retry loops.
# 函数用途: 在授权最终落账前复核目录上界，越界时拒绝整张授权。
def ensure_grant_path_scope_within_owner(
    manager: Any,
    task: SubAgentTask,
    paths: list[str] | tuple[str, ...],
) -> CapabilityPathScopeDecision:
    decision = partition_capability_paths_by_owner(manager, task, paths)
    if decision.rejected_paths:
        raise CapabilityOwnerScopeViolation(decision)
    return decision


# LLM: 新申请和授权必须沿真实工具使用的可信 execution_cwd 解析并冻结绝对路径；运行存储目录不是业务 cwd。
# 旧无 cwd 的本地任务保留原 task-local 解释；owner 硬墙和父级工具权限随后独立裁决。
# 函数用途: 将能力申请路径解析到与工具相同的工作目录，不写文件、不依据用户文字扩大授权。
def resolve_capability_scope_path(
    manager: Any,
    task: SubAgentTask,
    raw: str,
) -> Path | None:
    try:
        target = Path(raw).expanduser()
        if not target.is_absolute():
            from .context_bundle_refs import execution_cwd

            base_text = str(
                execution_cwd(task)
                or getattr(task, "task_workspace_dir", "")
                or getattr(task, "task_dir", "")
                or getattr(manager, "workspace_root", "")
                or ""
            ).strip()
            if not base_text:
                return None
            target = Path(base_text).expanduser() / target
        return target.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def child_memory_request_denied(manager, task, request) -> bool:
    # 授权时目录有优先级，但两组显式声明均不能包含用户记忆写入目标。
    return child_memory_denied(manager, task, requested_capability_tool_names(request),
        [*(request.path_scope or ()), *(request.cwd_scope or ())], commands=request.requested_commands)


def child_memory_denied(manager, task, tools, paths, *, commands=()) -> bool:
    """写权限和命令工作区不含用户记忆，仅读取的工具保留原范围。"""
    from ..common.owner_memory import MEMORY_WRITE_TOOLS, owner_memory_target
    from ..contracts.file_write_policy import WRITE_TOOL_NAMES

    names = {str(tool).strip().partition(":")[0] for tool in tools}
    if names & MEMORY_WRITE_TOOLS:
        return True
    if names and not commands and not names.intersection(WRITE_TOOL_NAMES) and not names.intersection(
        {"run_command", "terminal_session", "process_session", "controlled_exec"}
    ):
        return False
    owner = (getattr(getattr(manager, "home_paths", None), "owner_home_dir", None)
             or getattr(manager, "owner_home_dir", "") or getattr(manager, "owner_scope_root", ""))
    if not owner:
        return False
    return any((target := resolve_capability_scope_path(manager, task, raw)) is not None
               and owner_memory_target(Path(owner), target) for raw in paths or ())


# LLM: 路径解析在 canonical request/grant 的写入锁内调用，只有绝对路径进入新记录；失败不得静默漏掉请求范围。
# 函数用途: 冻结一组能力范围，使授权续跑不受 Gateway 进程 cwd 或后续界面工作目录影响。
def normalized_capability_paths(manager, task, paths):
    result = []
    for raw in paths or []:
        path = resolve_capability_scope_path(manager, task, raw)
        if path is None:
            raise ValueError("能力范围路径无法解析")
        if str(path) not in result:
            result.append(str(path))
    return result


# LLM: This helper compares already normalized paths and has no filesystem mutation side effect.
# 函数用途: 判断绝对路径是否等于或位于给定根目录下。
def _path_is_within(path: Path, root: Path) -> bool:
    if path == root:
        return True
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def request_scope_snapshot(request: CapabilityRequest) -> dict[str, object]:
    return {
        "capability_type": request.capability_type,
        "requested_tools": list(request.requested_tools),
        "requested_skills": list(request.requested_skills),
        "requested_mcp_tools": list(request.requested_mcp_tools),
        "requested_commands": list(request.requested_commands),
        "cwd_scope": list(request.cwd_scope),
        "path_scope": list(request.path_scope),
        "network_scope": list(request.network_scope),
        "output_budget": dict(request.output_budget),
        "risk_level": request.risk_level,
        "alternatives_attempted": list(request.alternatives_attempted),
        "escalation_target": request.escalation_target,
    }


def scoped_constraints(request: CapabilityRequest) -> dict[str, str]:
    constraints = dict(request.constraints)
    if request.capability_type and request.capability_type != "generic":
        constraints.setdefault("capability_type", request.capability_type)
    if request.risk_level:
        constraints.setdefault("risk_level", request.risk_level)
    _set_csv_constraint(constraints, "requested_commands", request.requested_commands)
    _set_csv_constraint(constraints, "path_scope", request.path_scope)
    _set_csv_constraint(constraints, "network_scope", request.network_scope)
    return constraints


def grant_command_allowlist(request: CapabilityRequest) -> list[str]:
    return [
        item for item in dict.fromkeys(_requested_command_name(item) for item in request.requested_commands)
        if item and item.lower() not in _DELETE_COMMAND_REQUESTS
    ]


def existing_delete_trash_grant(task: SubAgentTask, request: CapabilityRequest):
    if not _delete_only_request(request):
        return None
    for grant in getattr(task, "capability_grants", []) or []:
        if _grant_supports_delete_trash(grant, request):
            return grant
    return None


def grant_tools(request: CapabilityRequest, routed_tools: list[str]) -> list[str]:
    return _merge_list(routed_tools, request.requested_tools)


def scoped_grant_params(
    request: CapabilityRequest,
    *,
    routed_skills: list[str],
    routed_tools: list[str],
    selected_cards: list[dict[str, str]],
    hit_count: int,
) -> RecordCapabilityGrantParams:
    from .services.lifecycle import RecordCapabilityGrantParams

    return RecordCapabilityGrantParams(
        request_id=request.id,
        skills=routed_skills,
        tools=grant_tools(request, routed_tools),
        mcp_tools=request.requested_mcp_tools,
        command_allowlist=grant_command_allowlist(request),
        grant_type=request.capability_type,
        capability_cards=selected_cards,
        reason=f"CapabilityRouter 命中 {hit_count} 张能力卡。",
        constraints=scoped_constraints(request),
        path_scope=request.path_scope or request.cwd_scope,
        network_scope=request.network_scope,
        output_budget=request.output_budget,
        risk_level=request.risk_level,
        request_scope=request_scope_snapshot(request),
        expires_after_task=True,
    )


def gap_attempted_tools(request: CapabilityRequest) -> list[str]:
    attempted = _merge_list(request.tried, request.requested_tools)
    return _merge_list(attempted, request.requested_commands)


def escalation_chain(task: SubAgentTask, request: CapabilityRequest) -> list[str]:
    chain = [
        request.escalation_target,
        task.supervisor,
        task.owner,
        task.parent_id,
        task.root_id,
    ]
    return [item for item in dict.fromkeys(chain) if item]


def _set_csv_constraint(target: dict[str, str], key: str, values: list[str]) -> None:
    cleaned = [value for value in values if value]
    if cleaned:
        target.setdefault(key, ",".join(cleaned))


# LLM: 申请里的 requested_commands 是模型文本、可能超长；超长时不做 shlex（慢解析会卡线程），
#   按"无命令名"处理——fail-closed：不会判成删除类申请，授权判定保持保守。
# 函数用途: 从一条命令文本里提取可比较的命令名；解析失败或超长时返回空串。
def _requested_command_name(value: object) -> str:
    text = str(value or "").strip()
    if not text or command_source_too_large(text):
        return ""
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    return str(parts[0]).strip() if parts else ""


def _delete_only_request(request: CapabilityRequest) -> bool:
    commands = [_requested_command_name(item).lower() for item in request.requested_commands]
    commands = [item for item in commands if item]
    return bool(commands) and all(item in _DELETE_COMMAND_REQUESTS for item in commands)


def _grant_supports_delete_trash(grant, request: CapabilityRequest) -> bool:
    tools = {str(item).strip() for item in getattr(grant, "tools", []) or []}
    if "controlled_exec" not in tools and str(getattr(grant, "grant_type", "") or "") != "shell":
        return False
    if not getattr(grant, "path_scope", None):
        return False
    return _path_scope_covers(getattr(grant, "path_scope", []), request.path_scope)


def _path_scope_covers(grant_scope: list[str], request_scope: list[str]) -> bool:
    requested = {str(item).strip() for item in request_scope if str(item).strip()}
    if not requested:
        return True
    granted = {str(item).strip() for item in grant_scope if str(item).strip()}
    return requested.issubset(granted)
