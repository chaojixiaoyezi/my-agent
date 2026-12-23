# 模块用途: 维护原子代理写入与收口，原执行撤权后拒绝迟到副作用。

# LLM: 准备沿同一 canonical task；init-only 模型建议只写新 thread，不是权限/采用证明，正式创建仍走原 owner 锁和持久入口。
# 模块用途: 复用原身份准备和创建子代理，将可选待验证建议交给其独立线程，不建立预览任务。
"""base task creation and lifecycle service.

这里承接子代理任务创建、分割、注册卡等基础能力。
SubAgentManager 通过当前服务组合调用这里。
运行身份会写 memory scope 和 runtime config scope，供 worker 装载 task overlay。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_py_agent.agent.subagents.model_task import TakeoverRecord

    from ...conversation.agent_thread_store import StagedAgentThread
    from .persistence.service import InitialRunFiles

import os
import time
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from ...capability.subagent_entry_authority import SubagentEntryInitialization
from ...common.id_generator import new_id as _framework_new_id
from ...conversation.business_contracts import BusinessExecutionContext, HostParentExecutionRef
from ...conversation.host_actor import HostActorError, HostChannelActor, validate_actor_ancestor
from ...path_access_policy import (
    DelegableScope,
    active_delegable_roots,
    child_delegable_scope,
    recorded_delegable_scope,
)
from ...settings.thread_model_selection import PendingSubagentModelAdvice
from ...tooling.mcp_surface import recorded_surface
from ...tooling.registry_workspace import WorkspaceRef, read_workspace_ref
from ..authorization_gate import (
    OperationRequest,
    authorize_operation,
)
from ..capability_scope import DIRECT_PARENT_TOOL_AUTHORITY_ATTR
from ..effective_permissions import effective_permission_snapshot
from ..models import SubAgentTask, TaskStatus
from .inheritance_manifest import build_inheritance_manifest
from .persistence.model_normalizers import (
    _normalize_context_manifest,
    _normalize_context_packs,
    _normalize_quality_contract,
)
from .run_authority import _persist_runtime_authority_attrs, write_create_run_authority


# LLM: CreateRunParams is the sole normalized creation contract shared by root
# and recursive subagent paths. Description is display-only and must never be
# read as authorization, identity, lifecycle, or acceptance input.
# 类用途: 汇总子代理创建参数；专有 actor 只接宿主冻结对象，职责短标题与 attributes 不作认证。
@dataclass(frozen=True)
class CreateRunParams:
    """Bundle of create_run parameters."""

    goal: str
    thought: str
    plan: list[str]
    description: str = ""
    agent_name: str = "general"
    role: str = "general"
    parent_id: str = ""
    root_id: str = ""
    depth: int = 0
    allowed_skills: list[str] | None = None
    allowed_tools: list[str] | None = None
    owner: str = ""
    supervisor: str = ""
    final_owner: str = ""
    acceptance_checks: list[str] | None = None
    quality_contract: Any = None
    context_manifest: Any = None
    context_packs: Any = None
    extra_write_roots: list[str] | None = None
    normalize_role: bool = True
    attributes: dict[str, object] | None = None
    host_channel_actor: HostChannelActor | None = None
    parent_access_mode: str = ""
    host_parent_execution: HostParentExecutionRef | None = field(default=None, kw_only=True)
    business_context: BusinessExecutionContext | None = field(default=None, kw_only=True)
    parent_delegable_scope: DelegableScope | None = field(default=None, kw_only=True, repr=False)
    initiating_request_id: str = field(default="", kw_only=True)
    workspace_ref: WorkspaceRef | None = field(default=None, kw_only=True, repr=False)


# LLM: task 是同一待提交对象；模型建议和包入口初始化均为宿主 typed 材料，只供新 thread 使用，不进 attrs，不赋予权限。
# 类用途: 保存原创建身份、参数和可选待验证建议，让只读投影与正式创建复用同一子代理。
@dataclass(frozen=True)
class PreparedSubagentRun:
    params: CreateRunParams
    task: SubAgentTask
    run_id: str
    created_at: float
    parent_revision: int | None
    model_advice: PendingSubagentModelAdvice | None = None
    package_entry_initialization: SubagentEntryInitialization | None = None
    initial: InitialRunFiles | None = field(default=None, repr=False, compare=False)
    thread: StagedAgentThread | None = field(default=None, repr=False, compare=False)


@contextmanager
def staged_creations(manager, runs):
    """每次锁外重备独占一组临时目录，失去代次或命中复用时随栈释放。"""
    with ExitStack() as stack:
        yield [manager.base_service.stage_run(run, stack) if run else None for run in runs]


@dataclass(frozen=True)
class OutputRefRebinding:
    field: str
    from_ref: str
    to_ref: str

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "from": self.from_ref, "to": self.to_ref}


# LLM: 专有 actor 只接宿主对象，原 parent/root 记录必须同 owner；模型 attributes 与顶层 raw 参数不参与。
# 函数用途: 在原子代理落盘前固定可信发起人，拒绝父级身份漂移。
def _creation_actor_record(manager, params, parent):
    actor = params.host_channel_actor
    if actor is not None and not isinstance(actor, HostChannelActor):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    owner = str(params.owner or getattr(manager, "owner_id", "") or "")
    if actor is not None and actor.owner_id != owner:
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    if parent is not None:
        inherited = HostChannelActor.from_record(parent.host_channel_actor) if parent.host_channel_actor else None
        if actor != inherited or (actor is not None and parent.owner != owner):
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
        if actor is not None and params.root_id != (parent.root_id or parent.id):
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    if actor is not None:
        for identifier in {params.parent_id, params.root_id} - {""}:
            validate_actor_ancestor(manager, identifier, actor)
    return actor.to_record() if actor else None


def _load_parent_task(manager: Any, parent_id: str):
    if not parent_id:
        return None
    try:
        return manager.load(parent_id)
    except FileNotFoundError:
        return None


# LLM: 只读取原 canonical state_revision；缺父与零代父必须区分，不从时间或状态文案推断版本。
# 函数用途: 为一次准备记录父任务代次，供锁外等待后的原提交入口检测停止或其他更新。
def _creation_parent_revision(parent: SubAgentTask | None) -> int | None:
    return None if parent is None else int(parent.state_revision or 0)


# LLM: 路径比对只用于结构化 workspace/allow/deny 的精确同路径调和，不解析 goal。
# 函数用途: 把工作区路径归一化成可安全比较的绝对路径文本。
def _scope_path_key(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve(strict=False))
    except OSError:
        return ""


# LLM: 会话运行时 child 继承当前 turn 的 cwd 和完整 permission profile。本项目仅在
# local/main 或无owner的旧任务下移除与已允许且已结构化继承的 workspace root 完全同路径的默认 deny；
# 普通local用户及远程owner的home围栏不受影响，`.ssh` 等更窄deny也始终保留。
# 函数用途: 消除“父级明确允许工作区，子代理又被同路径默认禁止”的矛盾。
def _reconciled_forbidden_write_roots(task: SubAgentTask) -> list[str]:
    owner_id = str(task.owner or "").strip()
    if owner_id and owner_id != "local/main":
        return list(task.forbidden_write_roots)
    attrs = task.attributes if isinstance(task.attributes, dict) else {}
    workspace_values: list[object] = [attrs.get("workspace_root")]
    raw_workspace_roots = attrs.get("workspace_roots")
    if isinstance(raw_workspace_roots, (list, tuple)):
        workspace_values.extend(raw_workspace_roots)
    workspace_roots = {_scope_path_key(item) for item in workspace_values}
    allowed_roots = {_scope_path_key(item) for item in task.allowed_write_roots}
    inherited_allowed = (workspace_roots & allowed_roots) - {""}
    return [
        item
        for item in task.forbidden_write_roots
        if _scope_path_key(item) not in inherited_allowed
    ]


def _session_identity_fields(run_id: str, parent_task: Any | None) -> dict[str, str]:
    session_id = f"session-{run_id}"
    parent_session = str(getattr(parent_task, "subagent_session_id", "") or "")
    root_session = str(getattr(parent_task, "root_subagent_session_id", "") or parent_session or session_id)
    return {
        "subagent_session_id": session_id,
        "agent_thread_id": f"thread-{run_id}",
        "parent_subagent_session_id": parent_session,
        "root_subagent_session_id": root_session,
    }


def register_collaboration_agent_capability(manager: Any, task: Any) -> None:
    store = getattr(manager, "collaboration_store", None)
    if store is None or not hasattr(store, "register_agent"):
        return
    try:
        from ...collaboration import AgentCapability

        store.register_agent(
            AgentCapability(
                agent_id=str(getattr(task, "id", "") or ""),
                role=str(getattr(task, "role", "") or ""),
                capabilities=tuple(collaboration_capabilities_for_task(task)),
                sources=tuple(collaboration_sources_for_task(task)),
                status="available",
                load=0.0,
                updated_at=time.time(),
                metadata={
                    "agent_name": str(getattr(task, "agent_name", "") or ""),
                    "run_id": str(getattr(task, "id", "") or ""),
                    "depth": int(getattr(task, "depth", 0) or 0),
                },
            )
        )
    except (AttributeError, OSError, TypeError, ValueError):
        return


def collaboration_capabilities_for_task(task: Any) -> list[str]:
    capabilities: list[str] = []
    attrs = getattr(task, "attributes", {}) if isinstance(getattr(task, "attributes", {}), dict) else {}
    for value in _capability_sources(task, attrs):
        _extend_capabilities(capabilities, value)
    for tool in _string_items(getattr(task, "allowed_tools", [])):
        _add_capability(capabilities, tool)
    return capabilities


def _capability_sources(task: Any, attrs: dict[str, object]) -> tuple[object, ...]:
    return (
        getattr(task, "role", ""),
        getattr(task, "agent_name", ""),
        attrs.get("capabilities"),
        attrs.get("collaboration_capabilities"),
        attrs.get("provided_capabilities"),
        attrs.get("required_capabilities"),
    )


def collaboration_sources_for_task(task: Any) -> list[str]:
    attrs = getattr(task, "attributes", {}) if isinstance(getattr(task, "attributes", {}), dict) else {}
    sources: list[str] = []
    for key in ("sources", "source_ids", "source_refs"):
        _extend_capabilities(sources, attrs.get(key))
    return sources


def _extend_capabilities(target: list[str], value: object) -> None:
    for item in _string_items(value):
        _add_capability(target, item)


def _add_capability(target: list[str], value: object) -> None:
    text = str(value or "").strip()
    if not text:
        return
    for candidate in (text, text.lower()):
        if candidate and candidate not in target:
            target.append(candidate)


def _string_items(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item or "").strip()]
    text = str(value or "").strip()
    return [text] if text else []


# LLM: 身份与记忆范围只由系统生成；memory_scope 记录见 _memory_scope，不承载任何模型或配置传入的策略。
# 函数用途: 创建时给任务写 runtime_identity、config overlay 和 memory_scope/runtime_config_scope 属性。
def _apply_runtime_identity_and_memory_scope(task: Any, params: CreateRunParams, *, parent_task: Any | None) -> None:
    owner_id = str(task.owner or params.owner or "").strip()
    task.runtime_identity.root_run_id = task.root_id or task.id
    task.runtime_identity.service_owner_id = owner_id
    task.runtime_identity.effective_principal_id = owner_id
    task.runtime_identity.conversation_id = task.root_subagent_session_id or task.subagent_session_id
    task.runtime_identity.memory_namespace = f"subagent:{task.root_id or task.id}:{task.id}"
    task.runtime_identity.conversation_memory_policy = "task_scoped"
    task.runtime_identity.promotion_policy = "explicit_parent_review"
    apply_config_overlay_ref(task, params, parent_task=parent_task)
    task.attributes = {
        **dict(task.attributes or {}),
        "memory_scope": _memory_scope(task),
        "runtime_config_scope": runtime_config_scope(task),
    }


# LLM: 记录只写 namespace 与 auto_promote 两个真实读取方会看的事实。v1 里的 retention_policy /
#   delete_after_days / destroy_summary_required 没有任何读取方（配置项已于参数减量第 1 批删除），
#   旧任务记录里残留的这三个键不影响 recall / 进度展示；没有摘要、哈希或签名覆盖此记录。
# 函数用途: 生成子代理任务的 memory_scope 属性。
def _memory_scope(task: Any) -> dict[str, object]:
    return {
        "schema_version": "subagent_memory_scope.v2",
        "namespace": task.runtime_identity.memory_namespace,
        "auto_promote_to_parent_memory": False,
    }


def apply_config_overlay_ref(task: Any, params: CreateRunParams, *, parent_task: Any | None) -> None:
    attrs = params.attributes if isinstance(params.attributes, dict) else {}
    explicit = str(attrs.get("config_overlay_ref") or attrs.get("runtime_config_overlay_ref") or "").strip()
    inherited = inherited_config_overlay_ref(params, parent_task=parent_task)
    overlay_ref = explicit or inherited
    if overlay_ref:
        task.runtime_identity.config_overlay_ref = overlay_ref
    scope = str(attrs.get("config_scope") or attrs.get("runtime_config_scope") or "").strip()
    if scope:
        task.runtime_identity.config_scope = scope
    elif overlay_ref:
        task.runtime_identity.config_scope = "run"


def inherited_config_overlay_ref(params: CreateRunParams, *, parent_task: Any | None) -> str:
    parent_id = str(params.parent_id or "").strip()
    if not parent_id or parent_task is None:
        return ""
    attrs = params.attributes if isinstance(params.attributes, dict) else {}
    if attrs.get("inherit_config_overlay_ref") is False:
        return ""
    identity = getattr(parent_task, "runtime_identity", None)
    return str(attrs.get("parent_config_overlay_ref") or getattr(identity, "config_overlay_ref", "") or "").strip()


def runtime_config_scope(task: Any) -> dict[str, object]:
    identity = task.runtime_identity
    return {
        "schema_version": "runtime_config_scope.v1",
        "scope": identity.config_scope or "run_override",
        "overlay_ref": identity.config_overlay_ref,
        "promotion_policy": identity.config_promotion_policy,
        "loaded_as": "run_layer" if identity.config_overlay_ref else "base_config",
    }


def rebind_task_output_refs_to_run(task: SubAgentTask) -> list[OutputRefRebinding]:
    rewrites: list[OutputRefRebinding] = []
    task.attributes = _rewrite_attribute_output_refs(task.attributes, task.id, rewrites)
    if rewrites:
        _store_rebindings(task, rewrites)
    return rewrites


def _rewrite_attribute_output_refs(
    attributes: dict[str, object],
    run_id: str,
    rewrites: list[OutputRefRebinding],
) -> dict[str, object]:
    attrs = dict(attributes or {})
    system_default = attrs.get("system_default_output_ref") is True
    for field in ("output_refs", "output_files", "artifact_refs"):
        if field in attrs:
            attrs[field] = _rewrite_attribute_value(
                field,
                attrs.get(field),
                run_id,
                rewrites,
                system_default=system_default,
            )
    return attrs


def _rewrite_attribute_value(
    field: str,
    value: object,
    run_id: str,
    rewrites: list[OutputRefRebinding],
    *,
    system_default: bool = False,
) -> object:
    if isinstance(value, list):
        return [
            _rewrite_attribute_value(
                field,
                item,
                run_id,
                rewrites,
                system_default=system_default,
            )
            for item in value
        ]
    if not isinstance(value, str):
        return value
    rebound = (
        _rebound_system_default_ref(value, run_id)
        if system_default
        else _rebound_subagent_ref(value, run_id)
    )
    if rebound and rebound != value:
        rewrites.append(OutputRefRebinding(field, value, rebound))
        return rebound
    return value


def _rebound_system_default_ref(ref: str, run_id: str) -> str:
    """Place runtime-created collaboration slots under the concrete child run."""
    path = Path(str(ref or ""))
    parts = list(path.parts)
    try:
        index = parts.index("child_outputs")
    except ValueError:
        return ""
    if index + 1 < len(parts) and parts[index + 1] == run_id:
        return ""
    parts.insert(index + 1, run_id)
    return str(Path(*parts))


def _rebound_subagent_ref(ref: str, run_id: str) -> str:
    parts = str(ref or "").split("/")
    for index, part in enumerate(parts[:-1]):
        if part != "subagents":
            continue
        next_index = index + 1
        if next_index >= len(parts) or not parts[next_index].startswith("subagent-"):
            continue
        if parts[next_index] == run_id:
            return ""
        parts[next_index] = run_id
        return "/".join(parts)
    return ""


def _store_rebindings(task: SubAgentTask, rewrites: list[OutputRefRebinding]) -> None:
    attrs = dict(getattr(task, "attributes", {}) or {})
    existing = attrs.get("output_ref_rebindings")
    records = list(existing) if isinstance(existing, list) else []
    records.extend(item.to_dict() for item in rewrites)
    attrs["output_ref_rebindings"] = records
    task.attributes = attrs


# LLM: 本服务仍是原创建与物化的唯一入口；准备结果不持锁、不落盘，跨等待后的提交必须重新校验，不得跳过上层原授权、幂等或取消门。
# 类用途: 管理子代理准备、创建和接管，保持同一任务身份及原持久发布顺序。
class SubAgentBaseService:
    """Base task creation and lifecycle service."""

    def __init__(self, manager: Any):
        self.manager = manager

    def split(
        self,
        goal: str,
        count: int,
        *,
        allowed_tools: list[str] | None = None,
    ) -> list[SubAgentTask]:
        """Split a goal into multiple subagent task records.

        Currently uses template-based splitting for simplicity.
        """
        count = max(1, count)
        tasks: list[SubAgentTask] = []
        for i in range(1, count + 1):
            task = self.create_run(
                params=CreateRunParams(
                    goal=f"{goal} / 子任务{i}",
                    thought="先缩小任务边界，明确输入、输出和验证证据，再执行。",
                    plan=["理解目标", "列出交付物", "执行最小验证", "汇报结果和证据"],
                    role="worker",
                    allowed_tools=list(allowed_tools) if allowed_tools else None,
                    extra_write_roots=[],
                ),
            )
            tasks.append(task)
        return tasks

    def stage_run(self, prepared: PreparedSubagentRun, stack: ExitStack) -> PreparedSubagentRun:
        from .persistence.service import note_subagent_created, stage_initial_run

        manager = self.manager
        manager.persistence.open_subagent_stores()
        note_subagent_created(manager.workspace)
        task = deepcopy(prepared.task)
        self._set_scheduled_deadline(task)
        thread = None
        if (store := manager.conversation_store) is not None:
            from ...conversation.agent_thread import subagent_thread_request
            from ...conversation.agent_thread_store import stage_agent_thread

            request = subagent_thread_request(manager, task, prepared.model_advice, prepared.package_entry_initialization)
            thread = stage_agent_thread(store.threads, request, stack)
            task.attributes.pop("host_model_inheritance_diagnostic.v1", None)
        identity = None
        if manager.runtime_db is not None:
            parent = prepared.params.host_parent_execution
            identity = manager.runtime_db.prepare_run_identity(
                parent.run_id if parent is not None else task.parent_id,
                str((prepared.params.attributes or {}).get("conversation_task_id") or "").strip(),
            )
            _persist_runtime_authority_attrs(task, {
                "task_id": identity.task_id, "task_run_id": identity.task_run_id,
                "agent_run_id": identity.agent_run_id, "attempt_id": identity.attempt_id,
            })
        initial = stage_initial_run(manager.persistence, task, stack, identity)
        return replace(prepared, initial=initial, thread=thread)

    def _set_scheduled_deadline(self, task: SubAgentTask) -> None:
        task.attributes.pop("scheduled_run_deadline_at", None)
        lookup = self.manager.scheduled_child_deadline
        if lookup is not None and (task.root_id or "").startswith("srun_"):
            deadline = lookup(task.root_id)
            if deadline is not None:
                if time.time() >= deadline:
                    from ...runtime_db.operations import RuntimeConflictError

                    raise RuntimeConflictError("定时轮次已到时限，不能再创建子代理")
                task.attributes["scheduled_run_deadline_at"] = deadline

    # LLM: 原创建锁串行线程/DB/canonical 发布，权威未提交失败时回滚本次新建的孤立子线程与目标，绝不删复用旧线程。
    # 函数用途: 创建孩子及独立会话，传递宿主首次准备材料；复用准备时拒绝输入、父代次、权限或对象漂移。
    def create_run(
        self,
        *,
        params: CreateRunParams,
        prepared: PreparedSubagentRun | None = None,
    ) -> SubAgentTask:
        """Create one explicit subagent task record."""
        from ..coordination import bind_creation_root_creator, holds_any_creation_guard
        from .persistence.service import note_subagent_created

        self.manager.persistence.open_subagent_stores()
        note_subagent_created(self.manager.workspace)
        with ExitStack() as stack:
            if not holds_any_creation_guard():
                prepared = self.stage_run(prepared or self.prepare_run(params=params), stack)
            stack.enter_context(self._creation_guard_for(params))
            prepared = (
                self.prepare_run(params=params)
                if prepared is None
                else self._validated_prepared_run(params, prepared)
            )
            task = prepared.task
            self._set_scheduled_deadline(task)
            initial = prepared.initial
            if initial is not None:
                ready = initial.publication.task
                if task.attributes.get("scheduled_run_deadline_at") != ready.attributes.get("scheduled_run_deadline_at"):
                    raise ValueError("准备期间定时运行期限已变更，请重新派工")

            host_parent = prepared.params.host_parent_execution
            creating_parent = host_parent.run_id if host_parent is not None else task.parent_id
            bind_creation_root_creator(self.manager.workspace, task.root_id, task.id, creating_parent)
            had_existing_thread, had_existing_goal = self._existing_thread_and_goal_flags(task)
            materialized = False
            if initial is not None:
                self.manager.persistence.run_index.mark_pending(task.id, task=ready)
            try:
                self._materialize_agent_thread(
                    task,
                    model_advice=prepared.model_advice,
                    package_entry_initialization=prepared.package_entry_initialization,
                    staged=prepared.thread, initializing=not had_existing_thread,
                )
                materialized = self.manager.runtime_db is not None
                write_create_run_authority(self.manager, task, prepared.params, initial)
            except BaseException as exc:
                if (not materialized) or getattr(exc, "_run_authority_not_committed", False) is True:
                    try:
                        if initial is not None:
                            self.manager.persistence.run_index.discard_unpublished(task.id)
                    finally:
                        self._rollback_uncommitted_thread_and_goal(
                            task,
                            exc=exc,
                            had_existing_thread=had_existing_thread,
                            had_existing_goal=had_existing_goal,
                        )
                raise
            if initial is not None:
                for item in fields(ready):
                    setattr(task, item.name, getattr(ready, item.name))
                task._extra_fields = ready._extra_fields
            _finalize_created_task(self.manager, task, prepared.params.parent_id, initial)
            bind_creation_root_creator(self.manager.workspace, task.root_id, task.id, creating_parent, confirmed=True)
            return task

    # LLM: 只读原角色、父任务和 owner 事实并分配正式待提交身份，不写 task/thread/DB；调用方在原创建锁内取得一致快照，锁外等待后仍由 create_run 复核。
    # 函数用途: 准备之后会原样提交的子代理对象；复制嵌套输入，避免预览或调用方修改意外污染原规格。
    def prepare_run(self, *, params: CreateRunParams) -> PreparedSubagentRun:
        normalized = self._normalized_create_params(params)
        seed = self._prepare_run(normalized)
        return PreparedSubagentRun(
            params=normalized,
            task=self._build_task(deepcopy(normalized), seed),
            run_id=str(seed["run_id"]),
            created_at=float(seed["now"]),
            parent_revision=_creation_parent_revision(seed["parent_task"]),
        )

    # LLM: 沿原算法重算但保留未发布 task 身份；参数/有效权限变化丢弃 init-only 建议，单纯父 revision 变化可保留，不重新授权。
    # 函数用途: 重新冻结原对象，拒绝已发布或身份漂移，让建议始终关联同一份创建事实。
    def refreeze_run(self, *, params: CreateRunParams, prepared: PreparedSubagentRun) -> PreparedSubagentRun:
        if prepared.initial is not None:
            # 同批的前一个孩子可能推进了父版本。权限和完整任务仍由 create_run 复核一次。
            if prepared.parent_revision is None:
                return prepared
            parent = _load_parent_task(self.manager, params.parent_id)
            return replace(prepared, parent_revision=_creation_parent_revision(parent))
        with self._creation_guard_for(params):
            self._require_unpublished_preparation(prepared)
            normalized = self._normalized_create_params(params)
            seed = self._prepare_run(normalized, run_id=prepared.run_id, created_at=prepared.created_at)
            current = self._build_task(deepcopy(normalized), seed)
            identity = ("id", "created_at", "parent_id", "root_id", "depth", "agent_thread_id",
                        "subagent_session_id", "parent_subagent_session_id", "root_subagent_session_id")
            if any(getattr(current, name) != getattr(prepared.task, name) for name in identity):
                raise ValueError("子代理准备身份已变化，不能重新冻结。")
            advice = prepared.model_advice
            if normalized != prepared.params or any(
                getattr(current, name) != getattr(prepared.task, name)
                for name in ("effective_permissions", "allowed_write_roots", "forbidden_write_roots")
            ):
                advice = None
            for item in fields(current):
                setattr(prepared.task, item.name, getattr(current, item.name))
            return replace(prepared, params=normalized, parent_revision=_creation_parent_revision(seed["parent_task"]), model_advice=advice)

    # LLM: 角色归一和权限收缩只复用原合同，返回独立数据副本；没有保存、网络或新授权。
    # 函数用途: 在准备和提交复核时使用相同的角色规则，保留外部传入参数不被改动。
    def _creation_guard_for(self, params: CreateRunParams):
        from ..coordination import active_creation_root

        root = active_creation_root(self.manager.workspace)
        if not root:
            return self.manager.creation_guard()
        if params.root_id != root:
            raise ValueError("子代理物化范围与当前根级执行许可不一致")
        return self.manager.root_creation_guard(root)

    def _normalized_create_params(self, params: CreateRunParams) -> CreateRunParams:
        from ..role_contracts import apply_role_contract_to_create_params

        return deepcopy(apply_role_contract_to_create_params(
            params, role_template_dirs=getattr(self.manager, "role_template_dirs", None),
        ))

    # LLM: 仅由持原 creation_guard 的 create_run 调用；重新构造只是同一身份的比较投影，不提交第二对象，已发布或任何漂移均在首个写入前拒绝。
    # 函数用途: 防止旧准备对象、被修改的预览或重复提交覆盖最新任务与权限；失败时原准备对象仍不落盘。
    def _validated_prepared_run(self, params: CreateRunParams, prepared: PreparedSubagentRun) -> PreparedSubagentRun:
        normalized = self._normalized_create_params(params)
        if normalized != prepared.params:
            raise ValueError("子代理创建输入已变化，请重新准备。")
        seed = self._prepare_run(normalized, run_id=prepared.run_id, created_at=prepared.created_at)
        if _creation_parent_revision(seed["parent_task"]) != prepared.parent_revision:
            raise ValueError("子代理父任务已变化，请重新准备。")
        if self._build_task(deepcopy(normalized), seed) != prepared.task:
            raise ValueError("子代理准备对象或权限已变化，请重新准备。")
        self._require_unpublished_preparation(prepared)
        return prepared

    # LLM: 只查原 canonical 发布事实；不能因 task 路径预览存在就视为已创建，已发布准备对象不得重冻或覆盖。
    # 函数用途: 在任何准备对象更新或正式写入前拒绝重复发布与被篡改的主身份。
    def _require_unpublished_preparation(self, prepared: PreparedSubagentRun) -> None:
        if prepared.task.id != prepared.run_id or prepared.task.created_at != prepared.created_at:
            raise ValueError("子代理准备身份已变化，请重新准备。")
        try:
            self.manager.load(prepared.run_id)
        except FileNotFoundError:
            return
        raise ValueError("子代理准备对象已经发布，不能重复创建。")

    # LLM: 生命周期发布前沿原入口物化准确线程和 Goal；建议及包资格只来自宿主 typed 准备，已有 thread 不重植 pending/首请求标记。
    # 函数用途: 建立孩子会话并只在新线程初始化待验证建议，实际模型保持原继承或用户显式选择。
    def _materialize_agent_thread(self, task: SubAgentTask, *, model_advice: PendingSubagentModelAdvice | None = None,
                                  package_entry_initialization: SubagentEntryInitialization | None = None,
                                  staged: StagedAgentThread | None = None, initializing: bool) -> None:
        from ...conversation.agent_thread import ensure_subagent_thread

        ensure_subagent_thread(self.manager, task, model_advice=model_advice,
                               package_entry_initialization=package_entry_initialization,
                               staged=staged, initializing=initializing)
        from ...conversation.goal_delegation import seed_delegated_goal

        seed_delegated_goal(self.manager, task)

    def _existing_thread_and_goal_flags(self, task: SubAgentTask) -> tuple[bool, bool]:
        """Inspect whether the target thread or goal file already existed before materialization."""
        store = getattr(self.manager, "conversation_store", None)
        thread_id = str(getattr(task, "agent_thread_id", "") or "").strip()
        if store is None or not thread_id:
            return False, False
        threads = getattr(store, "threads", None)
        thread_storage = getattr(threads, "storage", None)
        thread_path = (
            thread_storage.thread_path(thread_id)
            if callable(getattr(thread_storage, "thread_path", None))
            else None
        )
        from ...user_space import kept_files

        if isinstance(thread_path, Path):
            had_thread = (
                kept_files.exists(thread_path)
                if kept_files.active_ref(thread_path) is not None
                else os.path.lexists(thread_path)
            )
        elif callable(getattr(threads, "load", None)):
            had_thread = threads.load(thread_id) is not None
        else:
            had_thread = False
        goals = getattr(store, "goals", None)
        goal_storage = getattr(goals, "storage", None)
        goal_path = (
            goal_storage.goal_path(thread_id)
            if callable(getattr(goal_storage, "goal_path", None))
            else None
        )
        had_goal = isinstance(goal_path, Path) and os.path.lexists(goal_path)
        return had_thread, had_goal

    def _rollback_uncommitted_thread_and_goal(
        self,
        task: SubAgentTask,
        *,
        exc: BaseException,
        had_existing_thread: bool,
        had_existing_goal: bool,
    ) -> None:
        """Delete freshly-materialized thread/goal files when authority write never committed."""
        try:
            self._delete_new_agent_thread_and_goal(
                task,
                had_existing_thread=had_existing_thread,
                had_existing_goal=had_existing_goal,
            )
        except BaseException as rollback_exc:
            try:
                exc._run_authority_not_committed = False
                exc._thread_rollback_failed = True
                exc._thread_rollback_error = rollback_exc
            except Exception:
                raise RuntimeError("subagent thread rollback failed") from rollback_exc

    def _delete_new_agent_thread_and_goal(
        self,
        task: SubAgentTask,
        *,
        had_existing_thread: bool,
        had_existing_goal: bool,
    ) -> None:
        store = getattr(self.manager, "conversation_store", None)
        thread_id = str(getattr(task, "agent_thread_id", "") or "").strip()
        run_id = str(getattr(task, "id", "") or "").strip()
        if store is None or not thread_id:
            return
        threads = getattr(store, "threads", None)
        thread_storage = getattr(threads, "storage", None)
        thread_path = (
            thread_storage.thread_path(thread_id)
            if callable(getattr(thread_storage, "thread_path", None))
            else None
        )
        threads_dir = getattr(thread_storage, "threads_dir", None)
        goals = getattr(store, "goals", None)
        goal_storage = getattr(goals, "storage", None)
        goal_path = (
            goal_storage.goal_path(thread_id)
            if callable(getattr(goal_storage, "goal_path", None))
            else None
        )
        goals_dir = getattr(goal_storage, "goals_dir", None)

        if not had_existing_goal and isinstance(goal_path, Path) and isinstance(goals_dir, Path):
            if os.path.lexists(goal_path):
                from ...common.json_io import locked_json_path
                from ...common.nofollow_fs import unlink_file_beneath

                with locked_json_path(goal_path):
                    if os.path.lexists(goal_path):
                        unlink_file_beneath(goals_dir, (goal_path.name,))
                clock = getattr(goals, "clock", None)
                if callable(getattr(clock, "clear", None)):
                    clock.clear(thread_id)

        if not had_existing_thread and isinstance(thread_path, Path) and isinstance(threads_dir, Path):
            from ...common.json_io import locked_json_path
            from ...common.nofollow_fs import unlink_file_beneath
            from ...conversation.store_io import read_json_object_report
            from ...conversation.store_threads import _drop_cached_thread, _drop_thread_overlay
            from ...conversation.thread_read_index import publish_thread
            from ...user_space import kept_files

            kept_transition = threads_dir / "transitions" / f"agent-{thread_id}.transition"
            transition = (
                kept_transition
                if kept_files.will_use_kept(kept_transition)
                else thread_path.with_name(f".{thread_path.name}.agent-thread")
            )
            with locked_json_path(transition), locked_json_path(thread_path):
                is_kept_thread = kept_files.active_ref(thread_path) is not None
                present = kept_files.exists(thread_path) if is_kept_thread else os.path.lexists(thread_path)
                if present:
                    payload, read_error = read_json_object_report(
                        thread_path,
                        context="conversation.agent_thread.rollback",
                    )
                    if read_error is not None:
                        raise OSError(f"cannot verify newly created thread before rollback: {read_error}")
                    metadata = payload.get("metadata") if isinstance(payload, dict) else None
                    record_run_id = (
                        str(metadata.get("agent_run_id") or "").strip()
                        if isinstance(metadata, dict)
                        else ""
                    )
                    has_bindings = bool(payload.get("channel_bindings")) if isinstance(payload, dict) else False
                    if payload and (has_bindings or (run_id and record_run_id != run_id)):
                        raise RuntimeError(
                            f"refusing to rollback thread {thread_id}: unexpected owner/binding state"
                        )
                    if is_kept_thread:
                        kept_files.remove(thread_path, missing_ok=True)
                    else:
                        unlink_file_beneath(threads_dir, (thread_path.name,))
            _drop_thread_overlay(thread_path)
            _drop_cached_thread(thread_path)
            publish_thread(threads, thread_path)

    # LLM: 路径来自原 manager 算法，父状态只读一次；复核只使用原准备身份和时间，不调用 ID 生成或物化工作区。
    # 函数用途: 计算一个新任务或原准备对象的创建材料，不写文件、线程或权威数据库。
    def _prepare_run(self, params: CreateRunParams, *, run_id: str | None = None, created_at: float | None = None) -> dict[str, object]:
        """Prepare run paths and the caller-provided acceptance contract."""
        run_id = _framework_new_id("run_id") if run_id is None else run_id
        parent_task = _load_parent_task(self.manager, params.parent_id)
        scope = params.parent_delegable_scope
        if parent_task is not None and parent_task.delegable_scope_record is not None:
            scope = recorded_delegable_scope(parent_task.delegable_scope_record)
        owner = str(params.owner or getattr(self.manager, "owner_id", "") or "").strip()
        if scope is not None and scope.owner_id != owner:
            scope = DelegableScope(owner, "", "", (), "", owner_root=scope.owner_root)
        roots = params.extra_write_roots
        if scope is not None and roots is None:
            roots = [str(root) for root in active_delegable_roots(scope, purpose="create")]
        paths = (self.manager._build_work_order_paths(run_id, extra_write_roots=params.extra_write_roots)
                 if scope is None else self.manager._build_work_order_paths(
                     run_id, extra_write_roots=roots, parent_delegable_scope=scope))
        ref = params.workspace_ref
        if ref is None and parent_task is not None:
            ref = read_workspace_ref(parent_task.workspace_ref_record)
        if ref is not None:
            allowed = tuple(Path(value) for value in paths["allowed_write_roots"])
            if any(ref.root.is_relative_to(root) for root in allowed):
                permitted = tuple((root, identity) for root, identity in zip(ref.roots, ref.root_identities)
                                  if any(root.is_relative_to(base) for base in allowed))
                ref = replace(ref, roots=tuple(root for root, _ in permitted),
                              root_identities=tuple(identity for _, identity in permitted))
            else:
                ref = None
        return {
            "run_id": run_id,
            "paths": paths,
            "acceptance_checks": list(params.acceptance_checks or []),
            "now": time.time() if created_at is None else created_at,
            "parent_task": parent_task,
            "workspace_ref": ref.to_record() if ref is not None else None,
            "delegable_scope": (child_delegable_scope(scope, paths["allowed_write_roots"][1:]).to_record()
                                if scope is not None else None),
        }

    # LLM: canonical 对象仅使用原准备材料中的身份、父状态和路径；复核投影不得写入，展示短标题仍不改变目标与权限。
    # 函数用途: 组装子代理并核验宿主 actor 的 owner/父来源，比较投影只用于拒绝漂移。
    def _build_task(self, params: CreateRunParams, prepared: dict[str, object]) -> SubAgentTask:
        """Build SubAgentTask from params and prepared context."""
        run_id = prepared["run_id"]
        now = prepared["now"]

        parent_task = prepared["parent_task"]
        task = SubAgentTask(
            id=run_id,
            goal=params.goal,
            thought=params.thought,
            plan=params.plan,
            description=str(params.description or "").strip()[:240],
            agent_name=params.agent_name,
            role=params.role,
            owner=str(params.owner or getattr(self.manager, "owner_id", "") or "").strip(),
            supervisor=params.supervisor,
            final_owner=params.final_owner,
            parent_id=params.parent_id,
            root_id=params.root_id or run_id,
            depth=params.depth,
            **_session_identity_fields(run_id, parent_task),
            allowed_skills=params.allowed_skills or [],
            allowed_tools=params.allowed_tools or [],
            base_allowed_tools=list(params.allowed_tools or []),
            acceptance_checks=prepared["acceptance_checks"],
            quality_contract=_normalize_quality_contract(params.quality_contract),
            context_manifest=_normalize_context_manifest(params.context_manifest),
            context_packs=_normalize_context_packs(params.context_packs),
            effective_permissions=_task_permission_snapshot(self.manager, params, parent_task),
            created_at=now,
            updated_at=now,
            heartbeat_at=now,
            attributes=_task_attrs_for_create(self.manager, params),
            host_channel_actor=_creation_actor_record(self.manager, params, parent_task),
            delegable_scope_record=prepared["delegable_scope"],
            workspace_ref_record=prepared.get("workspace_ref"),
            tool_surface=_inherited_tool_surface(params, parent_task),
            initiating_request_id=(params.initiating_request_id
                                   or (parent_task.initiating_request_id if parent_task is not None else "")),
            **prepared["paths"],
        )
        task.forbidden_write_roots = _reconciled_forbidden_write_roots(task)
        _apply_runtime_identity_and_memory_scope(task, params, parent_task=parent_task)
        task.inheritance_manifest = build_inheritance_manifest(parent_task, task)
        rebind_task_output_refs_to_run(task)
        return task

    # LLM: 所有接管入口（显式接替、手动接管、领导权恢复、接管 run）先过统一授权门，再交 takeover.record 落账：已关闭
    #   来源只追加 superseded_by、终态不改写，未关闭来源转 TAKEN_OVER；保存后核对落盘，读不到就抛
    #   TakeoverNotPersistedError 且不写 TAKEOVER.md。转 TAKEN_OVER 的来源再经 runtime_db.run_takeover 把运行账 agent_run
    #   收成 cancelled（执行轮已静止时；副作用：写 runtime.db）。返回值仍是 TakeoverRecord，调用方契约不变。
    # 函数用途: 记录一次接管或接替并写 TAKEOVER.md，被接管来源的运行账同步收口；不结束子代理进程。
    def record_takeover(
        self,
        run_id: str,
        *,
        take_over_by: str,
        reason: str,
        locked_files: list[str] | None = None,
    ) -> TakeoverRecord:
        """Record a takeover edge and write TAKEOVER.md.

        This does not kill the subagent process; it records ownership, lock files and the successor run.
        """
        from .takeover.record import TakeoverEdgeRequest, record_takeover_edge

        # 3.txt B.4：takeover 落账同样过统一授权查询门（owner 一致性）。
        task = authorize_operation(
            self.manager,
            OperationRequest(
                operation="takeover",
                run_id=run_id,
                requester_owner=str(getattr(self.manager, "owner_id", "") or ""),
            ),
        )
        request = TakeoverEdgeRequest(take_over_by=take_over_by, reason=reason, locked_files=list(locked_files or []))
        record = record_takeover_edge(self.manager, task, request)
        if task.status == TaskStatus.TAKEN_OVER.value:
            # 未关闭来源转 TAKEN_OVER 后不会再续跑：运行账的 agent_run 同步收口为 cancelled（执行轮已静止时），
            # 否则会永远停在 created。补账失败不影响已落盘的接替。
            from ...runtime_db.run_takeover import settle_taken_over_run_best_effort

            settle_taken_over_run_best_effort(getattr(self.manager, "runtime_db", None), run_id, takeover_by=take_over_by)
        return record


def _manager_workspace_attrs(manager: Any) -> dict[str, object]:
    root = getattr(manager, "workspace_root", None)
    roots = getattr(manager, "workspace_roots", None)
    attrs: dict[str, object] = {}
    if root:
        attrs["workspace_root"] = str(root)
    if isinstance(roots, list):
        attrs["workspace_roots"] = [str(item) for item in roots if str(item or "").strip()]
    return attrs


# LLM: 子代理 cwd 与归档目录相互独立，只从父级宿主属性或 manager 用户范围继承。
# 函数用途: 保存子代理的真实文件起点，不把内部 run 目录当成产品项目目录。
def _task_attrs_for_create(manager: Any, params: CreateRunParams) -> dict[str, object]:
    from ...conversation.authority import (
        conversation_execution_cwd,
        conversation_runtime_workspace_roots,
    )

    attributes = dict(params.attributes or {})
    workspace_attrs = _manager_workspace_attrs(manager)
    cwd = conversation_execution_cwd(attributes)
    if cwd:
        try:
            workspace_attrs["workspace_root"] = str(
                Path(cwd).expanduser().resolve(strict=False)
            )
            roots = conversation_runtime_workspace_roots(attributes)
            workspace_attrs["workspace_roots"] = [
                str(Path(item).expanduser().resolve(strict=False))
                for item in roots
            ]
        except OSError:
            pass
    return {**attributes, **workspace_attrs}


# LLM: 接入面只取宿主事实：有 canonical 父任务时逐字继承父记录（子孙不能改换或放宽）；根级子代理取宿主绑定的创建上限快照
#   （create_task_attributes 已清除模型自带的同名属性）；两者都没有即通用接入面。落盘坏值按通用接入面处理，只会更窄。
# 函数用途: 计算新子代理继承的接入面，供创建时写入 canonical 任务记录。
def _inherited_tool_surface(params: CreateRunParams, parent_task: Any | None) -> str:
    if parent_task is not None:
        return recorded_surface(getattr(parent_task, "tool_surface", ""))
    authority = (params.attributes or {}).get(DIRECT_PARENT_TOOL_AUTHORITY_ATTR)
    if not isinstance(authority, dict) or authority.get("schema_version") != "direct_parent_tool_authority.v1":
        return ""
    return recorded_surface(authority.get("tool_surface", ""))


def _task_permission_snapshot(manager: Any, params: CreateRunParams, parent_task: Any | None) -> dict[str, object]:
    snapshot = getattr(manager, "owner_policy_snapshot", {})
    effective = effective_permission_snapshot(
        parent_task=parent_task,
        parent_access_mode=params.parent_access_mode,
        owner_policy=snapshot() if callable(snapshot) else snapshot,
    )
    authority = (params.attributes or {}).get(DIRECT_PARENT_TOOL_AUTHORITY_ATTR)
    if isinstance(authority, dict) and "network_ceiling" in authority:
        from ...contracts.gates.network_safety import NetworkEgressPolicy, cap_network_egress

        ceiling = authority["network_ceiling"]
        if not isinstance(ceiling, dict) or ceiling.get("enabled") is not True:
            effective["network_enabled"] = False
        elif ceiling.get("egress") is not None:
            parent = NetworkEgressPolicy.from_record(ceiling["egress"])
            if parent is None:
                effective["network_enabled"] = False
            elif parent.restricts:
                own = NetworkEgressPolicy.from_record(effective.get("network_egress")) or NetworkEgressPolicy()
                effective["network_egress"] = cap_network_egress(own, parent).to_record()
    return effective


# 权威写入后保存规范任务、登记协作能力及父子链接；本地任务表由可重放的派生投影更新。
def _finalize_created_task(manager: Any, task: SubAgentTask, parent_id: str, initial: InitialRunFiles | None) -> None:
    """Save task, register in local store, and link to parent if needed."""
    from ..coordination import defer_until_creation_guards_exit
    from ..debug_trace import trace_task_created

    manager.save(task, initial=initial)
    created = deepcopy(task)

    def publish(_failure):
        register_collaboration_agent_capability(manager, created)
        trace_task_created(manager, created)

    if not defer_until_creation_guards_exit(publish):
        publish(None)
    if parent_id:
        manager.add_child(parent_id, task.id)
