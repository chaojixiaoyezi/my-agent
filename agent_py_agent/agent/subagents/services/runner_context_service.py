"""Runner execution-context construction and persistence service."""

# LLM: 上下文组装只消费原任务和冻结事实；准备对象与 live runner 共用原 canonical 路径和纯投影，路径存在性仍不能当成保存或完整容量证明。
# 模块用途: 只读准备并构造 runner 的工具权限与路径上下文，路径计算与原持久化共用一份算法。
from __future__ import annotations

import json
import logging
import time
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path

from ...common.nofollow_fs import NoFollowPathError
from ...common.value_parsing import text_or_sequence_strings
from ...memory_archive.agent_run_workspace import write_agent_run_text_nofollow
from ...model_visible_refs import clean_path_contract_refs, is_non_model_visible_locator_root
from ...tooling.mcp_surface import note_child_run_tool_surface
from ...tooling.write_boundary import WRITE_TOOL_NAMES
from ..context_bundle_refs import workspace_refs
from ..controlled_exec_gateway import controlled_exec_grant_refs
from ..manager_collaboration_context import collaboration_context_payload
from ..model_capabilities import capability_request_counts_as_open
from ..models import SubAgentExecutionContext, SubAgentTask
from ..policies import (
    _dedupe_granted_cards,
    _execution_context_instructions,
)
from ..role_templates import (
    active_model_subagent_tools,
    is_self_authorized_root_task,
    role_template_snapshot_for_task,
)
from ..runner_context_bundle_files import execution_context_bundle, write_context_bundle_files
from ..runner_rendering import render_execution_context_markdown
from ..utils import (
    _apply_missing_paths,
    _merge_list,
)
from .task_workspace_adapter import project_task_workspace_fields


# LLM: 本请求是一次纯上下文投影的只读输入，不是新任务或权限仓库；unresolved_fields 只反映缺失路径字段，空值不证明已物化或首请求完整。
# 类用途: 冻结模型上下文所需事实，使组装不再读取 manager 或改写调用方任务。
@dataclass(frozen=True)
class ExecutionContextBuildRequest:
    task: SubAgentTask
    allowed_skills: list[str]
    allowed_tools: list[str]
    grants: list[dict[str, object]]
    max_cards: int
    context_bundle: dict[str, object]
    write_boundary: dict[str, object]
    role_template: dict[str, object]
    generated_at: float
    unresolved_fields: tuple[str, ...]


# LLM: 原 runner 与未物化 task 都先收集事实再走同一纯投影；本服务不得为创建前估算启动工具、网络或保存临时任务。
# 类用途: 准备只读执行上下文，并在真实 runner 请求时沿原方法写出文件和索引。
class SubAgentRunnerContextService:
    """Build and persist the execution context for one subagent runner."""

    def __init__(self, manager):
        self.manager = manager

    # LLM: Ordinary and MCP grant names share the immutable model tool snapshot, while the
    # original typed grant fields remain separate in audit payloads. Never drop mcp_tools here.
    # 函数用途: 汇总子代理已获批的 Skill、普通工具和 MCP 工具，供下一工作片重建可执行快照。
    def _extract_granted_caps(self, task: SubAgentTask) -> tuple[list[str], list[str], list[dict[str, object]]]:
        """Extract skills, tools, and grants from capability grants."""
        granted_skills: list[str] = []
        granted_tools: list[str] = []
        grants: list[dict[str, object]] = []
        for grant in task.capability_grants:
            granted_skills = _merge_list(granted_skills, grant.skills)
            # MCP grant 里的名称已经是 provider 可调用的精确 mcp__server__tool 名；
            # 它与普通 tool grant 进入同一个 immutable runtime snapshot，但仍保留
            # 独立 mcp_tools 账本字段供审计，不能只落账不生效。
            granted_tools = _merge_list(
                granted_tools,
                [*grant.tools, *grant.mcp_tools],
            )
            grants.append(
                {
                    "id": grant.id,
                    "request_id": grant.request_id,
                    "grant_type": grant.grant_type,
                    "skills": grant.skills,
                    "tools": grant.tools,
                    "mcp_tools": grant.mcp_tools,
                    "command_allowlist": grant.command_allowlist,
                    "reason": grant.reason,
                    "constraints": grant.constraints,
                    "path_scope": grant.path_scope,
                    "network_scope": grant.network_scope,
                    "output_budget": grant.output_budget,
                    "risk_level": grant.risk_level,
                    "expires_after_task": grant.expires_after_task,
                    "expires_at": grant.expires_at,
                    "created_at": grant.created_at,
                }
            )
        return granted_skills, granted_tools, grants

    # LLM: Write authority and cwd are separate structured facts. Preserve all
    # existing path fences while publishing exactly one execution_cwd inherited
    # from the parent workspace for every relative-path tool.
    # 函数用途: 组装子代理读写围栏，并明确它执行普通相对路径时所在的项目目录。
    def _build_write_boundary(self, task: SubAgentTask) -> dict[str, object]:
        """Build write boundary configuration dict."""
        task_workspace_refs = workspace_refs(task)
        execution_cwd = str(
            task_workspace_refs.get("owner_workspace_dir")
            or getattr(self.manager, "workspace_root", "")
            or ""
        ).strip()
        report_roots = _task_report_write_roots(task)
        product_roots = task_product_write_roots(task, report_roots)
        controlled_exec_grants = controlled_exec_grant_refs(list(task.capability_grants or []))
        grant_write_roots = _granted_filesystem_write_roots(task)
        forbidden = list(task.forbidden_write_roots)
        owner = getattr(getattr(self.manager, "home_paths", None), "owner_home_dir", None)
        if owner and task.parent_id and grant_write_roots:
            from ...path_access_policy import task_root_containing

            # 业务任务根可显式委派，其下代理状态仍由更具体的禁写根保护。
            for raw in grant_write_roots:
                path = Path(raw)
                root = task_root_containing(path, owner)
                if root is not None and (root / "work" / "agents").is_relative_to(path):
                    forbidden.append(str(root / "work" / "agents"))
        # P3-2:grant 的 path_scope 同时开放读取(中途求读权限的 capreq 闭环)。
        read_roots = _merge_list(
            _task_required_read_roots(task),
            _granted_filesystem_read_roots(task),
        )

        attrs = getattr(task, "attributes", None)
        c_raw = attrs.get("delegation_constraints") if isinstance(attrs, dict) else None
        has_exact_constraint_read = False
        prohibited_actions: list[str] = []
        if c_raw is not None:
            runtime_raw = (
                c_raw.get("actor_runtime", "native")
                if isinstance(c_raw, dict)
                else getattr(c_raw, "actor_runtime", "native")
            )
            if runtime_raw == "native":
                allowed_inputs = (
                    c_raw.get("allowed_read_inputs")
                    if isinstance(c_raw, dict)
                    else getattr(c_raw, "allowed_read_inputs", None)
                ) or ()
                exact_writes = (
                    c_raw.get("exact_write_set")
                    if isinstance(c_raw, dict)
                    else getattr(c_raw, "exact_write_set", None)
                ) or ()
                out_dirs = (
                    c_raw.get("allowed_output_dirs")
                    if isinstance(c_raw, dict)
                    else getattr(c_raw, "allowed_output_dirs", None)
                ) or ()
                prohibited_raw = (
                    c_raw.get("prohibited_actions")
                    if isinstance(c_raw, dict)
                    else getattr(c_raw, "prohibited_actions", None)
                ) or ()
                if allowed_inputs:
                    read_roots = _merge_list(
                        read_roots,
                        [
                            *allowed_inputs,
                            *exact_writes,
                            *out_dirs,
                            _model_task_dir(task),
                        ],
                    )
                    has_exact_constraint_read = True
                if prohibited_raw:
                    prohibited_actions = list(prohibited_raw)

        # 输出声明不是授权；继承的 owner 范围、明确写根和正式 grant 是唯一权限来源。
        allowed_write_roots = _model_allowed_write_roots(task, grant_write_roots, report_roots)
        boundary: dict[str, object] = {
            "task_dir": _model_task_dir(task),
            # LLM: 会话运行时 keeps cwd separate from rollout/task storage. This is
            # the one host-authored cwd consumed by every relative-path tool;
            # task_dir and allowed roots remain state/permission facts only.
            # 字段用途: 明确子代理普通相对路径的真实起点，避免把内部任务目录当项目目录。
            "execution_cwd": execution_cwd,
            # 结构化 cwd 事实，不是授权：只读工具可把 workspace/... 稳定解析到
            # 当前 owner 的长期工作区；写权限仍完全由 allowed_write_roots 决定。
            "owner_workspace_dir": task_workspace_refs.get("owner_workspace_dir", ""),
            "role": task.role,
            "allowed_write_roots": allowed_write_roots,
            # LLM: Keep capability roots distinct from ordinary task/product roots so the
            # runtime scope reducer can preserve only host-authored grants without treating
            # every allowed root as an authority source.
            # 字段用途: 标出父代理正式批准的写目录，避免运行时二次收口时误删已授权路径。
            "capability_write_roots": grant_write_roots,
            "allowed_read_roots": read_roots,
            # LLM: Exact modes are generic Tool Gateway controls activated only
            # by a fully typed source-worker identity, never by role/name text.
            # 函数用途: 来源工作者只读显式文件根和自己 run 的工具输出，普通子代理语义不变。
            "read_scope_mode": "exact" if has_exact_constraint_read else "owner",
            "artifact_read_scope_mode": (
                "current_run" if has_exact_constraint_read else "task"
            ),
            # Large tool results are archived under the stable per-agent run
            # workspace, not under the shared task work directory.  Keep the
            # recovery handle anchored to that same typed workspace so a later
            # runner attempt of this agent can read its own earlier output
            # without exposing sibling-agent artifacts.
            "artifact_read_root": task_workspace_refs.get("agent_work_dir", ""),
            "product_write_roots": product_roots,
            "product_write_policy": task_product_write_policy(task, product_roots),
            "forbidden_write_roots": forbidden,
            "locked_files": task.locked_files,
            "status_file": task.status_file,
            "work_log_file": task.work_log_file,
            "action_receipts_file": task.action_receipts_file,
            "acceptance_file": task.acceptance_file,
            "test_checklist_file": task.test_checklist_file,
            "bugs_file": task.bugs_file,
            "skill_usage_file": task.skill_usage_file,
            "controlled_exec_grants": controlled_exec_grants,
            "effective_permissions": dict(getattr(task, "effective_permissions", {}) or {}),
            "shell_access_mode": str(
                (getattr(task, "effective_permissions", {}) or {}).get("shell_access_mode")
                or "workspace-write"
            ),
            "skill_sparks_file": task.skill_sparks_file,
            "handoff_file": task.handoff_file,
            "debrief_file": task.debrief_file,
            "output_json": task.output_json,
            "dependencies_json": task.dependencies_json,
        }
        from ...common.owner_memory import protect_child_memory

        protect_child_memory(boundary, owner or getattr(self.manager, "owner_home_dir", ""))
        if prohibited_actions:
            boundary["prohibited_actions"] = prohibited_actions
        if task.delegable_scope_record is not None:
            boundary["delegable_scope"] = task.delegable_scope_record
        if task.workspace_ref_record is not None:
            boundary["workspace_ref"] = task.workspace_ref_record
        if task.initiating_request_id:
            boundary["delegation_lineage"] = {
                "initiating_request_id": task.initiating_request_id,
                "root_run_id": task.root_id or task.id,
                "parent_run_id": task.parent_id,
            }
        return boundary

    # LLM: 只读加载 canonical task 后共用 prepare/project，不改变原 ID、权限或持久状态；完整落盘仍由 write_execution_context 负责。
    # 函数用途: 为已存在的子代理构造当前执行上下文，沿同一投影保留 live 直属孩子与协作事实。
    def build_execution_context(
        self,
        run_id: str,
        *,
        max_cards: int = 0,
    ) -> SubAgentExecutionContext:
        """生成单个子代理执行器可读取的最小上下文。"""

        return project_execution_context(self.prepare_execution_context(self.manager.load(run_id), max_cards=max_cards))

    # LLM: 本入口接受原准备对象或 canonical task，但不把它保存；先在副本投影原 canonical 路径，再读取直属孩子/协作，不触发 ensure 或把路径计算当容量完整。
    # 函数用途: 收集一次执行上下文的只读材料，调用结果可多次纯投影，调用方任务和已有文件保持不变。
    def prepare_execution_context(self, task: SubAgentTask, *, max_cards: int = 0) -> ExecutionContextBuildRequest:
        from ..capability_authority import task_tool_authority
        from ..capability_auto_grant import current_context_grants
        task = project_task_workspace_fields(self.manager.workspace, task)
        grants = list(current_context_grants(self.manager, task))
        authority_tools, _ = task_tool_authority(task, grants=grants)
        task.capability_grants = grants
        _apply_missing_paths(task, self.manager._build_work_order_paths(task.id, task.task_dir or None))
        granted_skills, granted_tools, grants = self._extract_granted_caps(task)
        allowed_skills = _merge_list(task.allowed_skills, granted_skills)
        allowed_tools = _runner_allowed_tools(task, authority_tools)
        context_bundle = execution_context_bundle(task)
        from ..direct_parent_lifecycle import direct_children_context_payload

        direct_children = direct_children_context_payload(self.manager, task.id)
        if direct_children:
            context_bundle["direct_children"] = direct_children
        collaboration = collaboration_context_payload(self.manager, task)
        if collaboration:
            context_bundle["collaboration"] = collaboration
        return ExecutionContextBuildRequest(
            task=task,
            allowed_skills=allowed_skills,
            allowed_tools=allowed_tools,
            grants=grants,
            max_cards=max_cards,
            context_bundle=context_bundle,
            role_template=role_template_snapshot_for_task(task),
            write_boundary=self._build_write_boundary(task),
            generated_at=time.time(),
            unresolved_fields=tuple(
                name for name in ("task_workspace_dir", "agent_run_workspace_dir")
                if not getattr(task, name, "")
            ),
        )

    def write_execution_context(
        self,
        run_id: str,
        *,
        max_cards: int = 0,
    ) -> SubAgentExecutionContext:
        """写出子代理执行上下文 JSON 和 Markdown。"""

        task = self.manager.load(run_id)
        _apply_missing_paths(task, self.manager._build_work_order_paths(task.id, task.task_dir or None))
        self.manager.save(task)
        # 本运行的工具快照按 canonical 记录里的接入面冻结；恢复或重启后的运行同样从落盘记录补绑。
        note_child_run_tool_surface(task.id, task.parent_id, task.tool_surface)
        context = self.build_execution_context(run_id, max_cards=max_cards)
        home = self.manager.owner_scope_root or self.manager.owner_home_dir
        for target, body in ((context.execution_context_json, json.dumps(asdict(context), ensure_ascii=False, indent=2)),
                             (context.execution_context_file, render_execution_context_markdown(context))):
            try:
                write_agent_run_text_nofollow(target, body, task_root=task.task_workspace_dir, owner_home=home)
            except NoFollowPathError as exc:  # keep: 上下文展示副本属辅助文件，遇链接拒写不阻断子代理启动
                logging.getLogger(__name__).warning("%s", exc)
        try:
            write_context_bundle_files(context)
        except NoFollowPathError as exc:  # keep: 上下文包副本属辅助文件，遇链接拒写不阻断子代理启动
            logging.getLogger(__name__).warning("%s", exc)
        task = self.manager.load(run_id)
        try:
            self.manager.actions._append_task_work_log(task, f"execution_context: 已生成执行上下文，cards={len(context.granted_cards)}。")
        except NoFollowPathError as exc:  # keep: 工作日志属辅助文件，遇链接拒写不阻断子代理启动
            logging.getLogger(__name__).warning("%s", exc)
        self.manager.indexing.index_execution_context(context)
        return context


# LLM: 纯投影只用已冻结 task/facts/time，不查询 manager、系统时间或网络；返回完整数据副本，预览消费方不能经引用修改原准备对象。
# 函数用途: 为 live runner 和创建前检查组装同一执行上下文；缺路径信息仍由 request.unresolved_fields 表达。
def project_execution_context(request: ExecutionContextBuildRequest) -> SubAgentExecutionContext:
    task = request.task
    return deepcopy(SubAgentExecutionContext(
        **_execution_context_task_fields(task, generated_at=request.generated_at),
        allowed_skills=request.allowed_skills,
        allowed_tools=request.allowed_tools,
        effective_permissions=dict(getattr(task, "effective_permissions", {}) or {}),
        granted_cards=_dedupe_granted_cards(task.capability_grants, max_cards=request.max_cards),
        grants=request.grants,
        controlled_exec_grants=controlled_exec_grant_refs(list(task.capability_grants or [])),
        acceptance_checks=task.acceptance_checks,
        evidence=[asdict(item) for item in task.evidence],
        quality_contract=task.quality_contract,
        context_manifest=task.context_manifest,
        context_packs=task.context_packs,
        context_bundle=request.context_bundle,
        context_bundle_file=str(Path(_model_task_dir(task)) / "CONTEXT_BUNDLE.md"),
        context_bundle_json=str(Path(_model_task_dir(task)) / "context_bundle.json"),
        role_template=request.role_template,
        write_boundary=request.write_boundary,
        pending_requests=[asdict(item) for item in task.capability_requests
            if capability_request_counts_as_open(getattr(item, "status", "OPEN"))],
        open_gaps=[asdict(item) for item in task.capability_gaps if item.status == "OPEN"],
        instructions=_execution_context_instructions(),
    ))


# LLM: task 字段与生成时间均由 prepare 冻结；纯投影不得隐式读取时间或补出另一份身份。
# 函数用途: 复制上下文的身份、任务和路径基础字段，不改变原任务或文件。
def _execution_context_task_fields(task: SubAgentTask, *, generated_at: float) -> dict[str, object]:
    task_dir = _model_task_dir(task)
    return {
        "run_id": task.id,
        "generated_at": generated_at,
        "goal": task.goal,
        "thought": task.thought,
        "plan": task.plan,
        "agent_name": task.agent_name,
        "role": task.role,
        "status": task.status,
        "turn_end_reason": str(getattr(task, "turn_end_reason", "") or ""),
        "verification_status": task.verification_status,
        "channel_status": task.channel_status,
        "runner_attempts": task.runner_attempts,
        "runner_last_error": task.runner_last_error,
        "owner": task.owner,
        "supervisor": task.supervisor,
        "final_owner": task.final_owner,
        "parent_id": task.parent_id,
        "root_id": task.root_id,
        "depth": task.depth,
        "subagent_session_id": _task_text_field(task, "subagent_session_id"),
        "agent_thread_id": _task_text_field(task, "agent_thread_id"),
        "parent_subagent_session_id": _task_text_field(task, "parent_subagent_session_id"),
        "root_subagent_session_id": _task_text_field(task, "root_subagent_session_id"),
        "task_dir": task_dir,
        "execution_context_file": task.execution_context_file,
        "execution_context_json": task.execution_context_json,
    }


def _model_task_dir(task: SubAgentTask) -> str:
    return str(getattr(task, "agent_run_workspace_dir", "") or getattr(task, "task_dir", "") or "").strip()


def _model_allowed_write_roots(
    task: SubAgentTask,
    grant_write_roots: list[str],
    report_roots: list[str],
) -> list[str]:
    canonical_roots = [
        getattr(task, "task_workspace_dir", ""),
        getattr(task, "agent_run_workspace_dir", ""),
    ]
    raw_roots = [*canonical_roots, *list(task.allowed_write_roots or []), *grant_write_roots, *report_roots]
    roots: list[str] = []
    for root in clean_path_contract_refs(raw_roots):
        if is_non_model_visible_locator_root(task, root):
            continue
        if root not in roots:
            roots.append(root)
    return roots


def _task_text_field(task: object, name: str) -> str:
    value = getattr(task, name, "")
    return value if isinstance(value, str) else ""


# LLM: Execution context write roots are exposed whenever any canonical file
# mutation tool is granted; new grants carry absolute paths, legacy relative grants retain their original task-local contract.
# 常量用途: 判断当前子代理是否拥有文件写能力，从而生成对应的结构化写入边界。
_FILESYSTEM_WRITE_GRANT_TOOLS = WRITE_TOOL_NAMES


def _granted_filesystem_write_roots(task: object) -> list[str]:
    roots: list[str] = []
    for grant in getattr(task, "capability_grants", []) or []:
        tools = {str(item or "").strip() for item in getattr(grant, "tools", []) or []}
        if not tools & _FILESYSTEM_WRITE_GRANT_TOOLS:
            continue
        roots = _merge_list(roots, _granted_scope_paths(task, grant))
    return roots


# LLM: 任务完成力底座 P3-2(R5a 实锤:子代理读不到分析材料、grant 后读边界也不扩,
#   "扩展 allowed_read_roots"走投无路)。规则:capability grant 的 path_scope 一律
#   并入读根——grant 是父代理显式授权的路径,读取是其中的最低权限(能写必能读),
#   不按工具类型过滤。目录条目天然授权整个子树(执行端 workspace_roots 子树语义)。
# 存量相对授权沿旧 task-local 合同读取，新授权已冻结绝对地址，不能让进程 cwd 静默改变目标。
# 函数用途: 把父代理准确 grant 路径开放给子代理读取，中途求读权限立即生效。
def _granted_filesystem_read_roots(task: object) -> list[str]:
    roots: list[str] = []
    for grant in getattr(task, "capability_grants", []) or []:
        roots = _merge_list(roots, _granted_scope_paths(task, grant))
    return roots


# LLM: 新授权绝对路径逐字保留；旧相对授权按已声明的 task-local 规则投影，不写迁移记录或改绑存量授权。
# 函数用途: 消除 runner 对授权范围的进程 cwd 依赖，使文件与命令消费同一准确写根。
def _granted_scope_paths(task, grant):
    base = Path(task.task_workspace_dir or task.task_dir)
    return [str((path if path.is_absolute() else base / path).resolve(strict=False))
            for raw in text_or_sequence_strings(getattr(grant, "path_scope", []) or [])
            for path in [Path(raw).expanduser()]]


# LLM: This is the last model-execution seam for persisted task/grant tools; apply the canonical
# retirement and shell-session dependency closure before owner disabled-tool policy, which remains final.
# 函数用途: 生成子代理本轮真正可见的工具清单，并为旧任务补齐后台命令续接工具。
def _runner_allowed_tools(task: SubAgentTask, tools: list[str]) -> list[str]:
    disabled = {
        str(item or "").strip()
        for item in (getattr(task, "effective_permissions", {}) or {}).get("disabled_tools", [])
        if str(item or "").strip()
    }
    normalized = active_model_subagent_tools(tools)
    filtered = [item for item in normalized if str(item or "").strip() not in disabled]
    if not is_self_authorized_root_task(task):
        return filtered
    return [item for item in filtered if item != "capability_request"]


# 只有已预检的结构化必需输入授予读权；goal提取和模型hint仅作上下文，不能进入授权根。
def _task_required_read_roots(task: object) -> list[str]:
    manifest = getattr(task, "context_manifest", None)
    if isinstance(manifest, dict):
        raw = manifest.get("required_read_paths")
    else:
        raw = getattr(manifest, "required_read_paths", None)
    roots: list[str] = []
    for item in text_or_sequence_strings(raw):
        text = str(item or "").strip()
        if not text or "://" in text:
            continue
        path = Path(text).expanduser()
        roots.append(str(path if path.is_absolute() else path))
    return _merge_list([], roots)


def _task_report_write_roots(task: SubAgentTask) -> list[str]:
    roots: list[str] = []
    run_workspace = str(getattr(task, "agent_run_workspace_dir", "") or "").strip()
    if run_workspace:
        roots.append(run_workspace)
    final_report = str(getattr(task, "agent_run_final_report_md", "") or "").strip()
    if final_report:
        roots.append(str(Path(final_report).parent))
    return roots


# LLM: 产品写根是继承权限的投影，空集合不能由内部 work/output 兜底填满。
# 函数用途: 提取子代理真实可写的业务目录，缺少授权时保持显式空范围。
def task_product_write_roots(task: SubAgentTask, report_roots: list[str]) -> list[str]:
    task_dir = _resolved_path_text(task.task_dir)
    report_root_set = {_resolved_path_text(item) for item in report_roots}
    roots: list[str] = []
    for raw in task.allowed_write_roots:
        text = str(raw or "").strip()
        if not text:
            continue
        resolved = _resolved_path_text(text)
        if resolved == task_dir or resolved in report_root_set:
            continue
        if text not in roots:
            roots.append(text)
    return roots


def task_product_write_policy(task: SubAgentTask, product_roots: list[str]) -> str:
    policy = str((getattr(task, "attributes", None) or {}).get("product_write_policy") or "").strip().lower()
    return policy if policy in {"direct", "delegate"} else "direct"


def _resolved_path_text(path: str | Path) -> str:
    return str(Path(str(path)).expanduser().resolve(strict=False))
