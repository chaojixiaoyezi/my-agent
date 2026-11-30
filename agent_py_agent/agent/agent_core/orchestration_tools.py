
# LLM: 根级/递归派工保持统一创建边界；锁外建议前后共用待提交身份，物化前重校验并先查持久复用，不得扩大权限。
# 模块用途: 模型可调用的创建、插话与停止工具；显式模型优先，只重冻当前批次尚未创建的对象。
from __future__ import annotations

"""exposes model-callable orchestration tools backed by SimpleAgent subagent workflows.

这些不是普通文件工具，而是'主代理让模型触发子代理流程'的工具。
创建子代理、发送消息和直属子代理控制都在这里，真实启动由系统后台调度器负责。
"""

import json
import re
import sqlite3
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any

from ..capability.runtime_config_reload import capability_config_for_agent
from ..capability.skill_snapshot import SkillSnapshotError
from ..common.cancellation import ToolCancelled, raise_if_cancelled
from ..common.value_parsing import TOOL_TEXT_LIST_OPTIONS, string_list
from ..io.sqlite_connection import sqlite_error_details
from ..runtime_context import current_subagent_run_id
from ..runtime_db.recovery_guard import classify_sqlite_operational_error
from ..settings.model_profiles import ModelProfileError
from ..subagents.capability_scope import bind_creation_tool_authority
from ..subagents.services.base import CreateRunParams, PreparedSubagentRun
from ..subagents.services.hierarchy.scheduled_role import (
    agent_name_has_trailing_identifier,
    is_placeholder_agent_name,
)
from ..tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolInvocationContext,
    ToolRuntimePolicy,
)
from .hierarchy_tools import execute_child_creation
from .orchestration.capacity import (
    available_creation_slots as _available_creation_slots,
)
from .orchestration.capacity import (
    checked_creation_capacity as _checked_creation_capacity,
)
from .orchestration.capacity import (
    owner_capacity_caps as _owner_capacity_caps,
)
from .orchestration.capacity import (
    reserve_owner_creation_capacity as _reserve_owner_creation_capacity,
)
from .orchestration.capacity import (
    subagent_quota_result as _subagent_quota_result,
)
from .orchestration.create_constraints import (
    CreateTaskResolution,
    explicit_root_missing_write_root_error,
    find_reusable_named_child,
    resolve_create_run,
)
from .orchestration.create_payload import (
    CreateSubagentItem,
    CreateSubagentsPayloadInput,
    create_items_from_params,
    create_subagents_payload,
)
from .orchestration.create_policy import (
    create_run_params,
    prepare_audit_child_creation_scope,
)
from .orchestration.create_read_scope import (
    INPUT_PATH_NOT_VISIBLE_ERROR_CODE,
    input_read_scope_failure,
)
from .orchestration.decision_subagent import (
    SubagentModelInput,
    apply_subagent_model_decision,
    bind_subagent_decision_tools,
    decide_subagent_models,
    prepare_subagent_model_decision,
)
from .orchestration.delegation_constraints import (
    DelegationConstraintError,
    extract_delegation_constraints,
)
from .orchestration.dispatch_progress_seed import (
    DISPATCH_SEED_NOTE,
    dispatch_coverage_binding,
    seed_dispatch_task_progress,
)
from .orchestration.finding_relation import (
    fence_inactive_audit_investigations,
    prepare_audit_finding_relation,
)
from .orchestration.input_media_refs import SubagentInputMediaError
from .orchestration.lifecycle import (
    CreatedSubagentLifecycleRequest,
    publish_created_subagents,
)
from .orchestration.planned_delegation import (
    PLANNED_DELEGATION_ERROR_CODE,
    planned_delegation_failure,
)
from .orchestration.replacements import (
    cancel_unstarted_replacement_tasks,
    record_create_replacements,
    replacement_records_allow_start,
    validate_create_replacements,
)
from .orchestration.shared_context import append_parent_shared_context
from .orchestration.tool_grants import (
    CODING_SUBAGENT_TOOLS,
    READ_ONLY_SUBAGENT_TOOLS,
    subagent_allowed_tools,
)
from .orchestration.tool_specs import build_create_subagents_model_spec
from .orchestration.tools.cancel import (
    CancelSubagentsTool as CancelSubagentsTool,
)
from .orchestration.tools.cancel import (
    execute_cancel_subagents as execute_cancel_subagents,
)
from .orchestration.tools.capability import (
    ResolveCapabilityRequestsTool as ResolveCapabilityRequestsTool,
)
from .orchestration.tools.handoff_board_tool import (
    ManageHandoffBoardTool as ManageHandoffBoardTool,
)
from .orchestration.tools.list_agents import ListAgentsTool as ListAgentsTool
from .orchestration.tools.pending_requests import (
    ListPendingRequestsTool as ListPendingRequestsTool,
)
from .orchestration.tools.requirement_provenance_tool import (
    RequirementProvenanceTool as RequirementProvenanceTool,
)
from .orchestration.write_guard import (
    ExternalWriteTargetRequest,
    external_write_target_error,
)
from .parameters import subagent_intent_identity
from .runtime.guidance_tool import SendGuidanceTool as SendGuidanceTool
from .task_progress_tool import TaskProgressTool as TaskProgressTool

if TYPE_CHECKING:
    from ..core import SimpleAgent

# 派生代理名里的默认层级深度，用于生成可读的系统血缘名字。
_DEFAULT_DEPTH = 1


@dataclass(frozen=True)
class CreatedItemsResultRequest:
    agent: SimpleAgent
    resolutions: list[CreateTaskResolution]
    allowed_tool_values: list[list[str] | None]
    request_params: dict[str, object]
    capped_items: list[CreateSubagentItem]


# LLM: 原规格与可选待提交 task 驻留同一批次；网络后重建规格但复用 prepared_runs 身份，不持久化准备列表或把它当授权。
# 类用途: 在锁外建议前后传递原准备对象，再沿同一幂等、保存和发布入口提交。
@dataclass(frozen=True)
class PreparedSubagentCreation:
    task_params: list[CreateRunParams]
    items: list[CreateSubagentItem]
    allowed_tools: list[list[str] | None]
    request_params: dict[str, object]
    batch: bool = False
    prepared_runs: list[PreparedSubagentRun | None] = field(default_factory=list, repr=False, compare=False)
    entry_initialized: bool = field(default=False, repr=False, compare=False)


_MATERIALIZATION_TRACKER: ContextVar[dict[str, Any] | None] = ContextVar(
    "create_subagents_materialization_tracker",
    default=None,
)
_DEFERRED_PUBLICATION_SLOT: ContextVar[list[Any] | None] = ContextVar(
    "create_subagents_deferred_publication",
    default=None,
)


@dataclass(frozen=True)
class ValidateSingleGoalRequest:
    agent: SimpleAgent
    params: dict[str, object]
    goal: str
    allowed_tools: list[str] | None


# LLM: The plan/declared-write-scope preflight must finish before
# create_run/save/publish. Its failure is an atomic, explicitly not-started tool
# result and never changes progress, lifecycle, constraints, or completion state.
# 函数用途: 把计划绑定或显式范围校验失败包装成模型可直接修正参数后重试的结构化回执。
def _planned_delegation_result(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
    allowed_tool_values: list[list[str] | None],
) -> ToolHandlerOutcome | None:
    failure = planned_delegation_failure(agent, items, allowed_tool_values)
    if failure is None:
        return None
    return ToolHandlerOutcome(
        "create_subagents",
        False,
        json.dumps(failure, ensure_ascii=False, indent=2),
        error_code=PLANNED_DELEGATION_ERROR_CODE,
        effect_outcome="not_started",
    )


# LLM: Every system-named item-shaped request, including a one-item batch,
# consumes the same parent-scoped display ordinal. User-authored single-item
# names remain unchanged, matching the existing explicit-name contract.
# 函数用途: 给一条批量派工项补连续编号；单项返工只改系统默认名，不改用户亲自取的名字。
def _indexed_item_params(
    run_params: CreateRunParams,
    *,
    index: int,
    total: int,
) -> CreateRunParams:
    task_name = _indexed_agent_name(
        run_params.agent_name,
        role=run_params.role,
        index=index,
        require_index=total > 1,
    )
    return CreateRunParams(**{**run_params.__dict__, "agent_name": task_name})


# LLM: 消费调用方分配的同父兄弟编号；系统占位名生成谱系名，显式批量仅给尚无尾号的自定义名追加编号，无IO。
# 函数用途: 给单个补派的系统默认名称续上同一父级的历史编号，避免每批都显示同名 worker。
def _indexed_agent_name(agent_name: str, *, role: str, index: int, require_index: bool = False) -> str:
    name = str(agent_name or "").strip()
    if _needs_system_lineage_name(name, role=role):
        return f"agent-d{_DEFAULT_DEPTH}-{_role_suffix(role)}-{index}"
    if require_index and not agent_name_has_trailing_identifier(name):
        return f"{name}-{index}"
    return name


# LLM: create_run_params may already have expanded an omitted name into the
# unnumbered top-level lineage stem; it is still system-owned, not an explicit
# display name. Do not broaden this check to arbitrary agent-d* custom names.
# 函数用途: 识别空白/占位名以及系统刚生成但尚未编号的第一层名称。
def _needs_system_lineage_name(agent_name: str, *, role: str) -> bool:
    name = str(agent_name or "").strip()
    if is_placeholder_agent_name(name):
        return True
    expected = f"agent-d{_DEFAULT_DEPTH}-{_role_suffix(role)}"
    return name.casefold() == expected.casefold()


def _role_suffix(role: str) -> str:
    suffix = str(role or "worker").strip().replace("_", "-").strip("-") or "worker"
    if suffix in {"general", "child", "subagent", "agent"}:
        return "worker"
    return suffix


# LLM: 模型引用错误沿原 TOOL_INVALID_ARGUMENTS；附件引用错误带自己的结构化码（异常属性），都是整批 not_started。
# 函数用途: 把创建前属性装配抛出的参数错误转成模型可修正的 not_started 回执。
def _not_started_create_result(exc: Exception) -> ToolHandlerOutcome:
    code = "" if type(exc) is ModelProfileError else str(getattr(exc, "error_code", "") or "")
    return ToolHandlerOutcome(
        "create_subagents", False, str(exc),
        error_code=code or "TOOL_INVALID_ARGUMENTS", effect_outcome="not_started",
    )


# LLM: 唯一模型派工工具只向原根/递归服务传递权限与取消快照；不得在外层锁住可选网络建议。
#   model_spec 按本 agent 的 capability 开关 subagent_input_media_enabled（capability_config_for_agent，只认 True）
#   在快照读取时确定；执行时仍由 bind_subagent_input_media 鲜活复核，不保存构造期开关。
# 类用途: 暴露创建直属孩子的统一工具，复用原服务校验、幂等、保存和启动链。
class CreateSubagentsTool(BaseTool):
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"),
        idempotency_policy=IdempotencyPolicy("operation"),
        # output_files 是交付元数据和界面线索，不是文件所有权。与 会话运行时 一样，
        # 父子代理可以共享 cwd 并通过实际 diff/测试合并；只对精确的控制面
        # 身份保留持久逻辑互斥。
        resource_scopes=ResourceScopePolicy(mode="none"),
        input_policy=ToolInputPolicy(
            internal_parameters=("dry_run", "extra_write_roots", "__input_migration"),
        ),
        promotes_task=True,
    )

    # LLM: schema实例仍只受宿主媒体开关控制，不随模型参数变化。
    # 函数用途: 绑定原代理与按开关生成的唯一items合同。
    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    @property
    def model_spec(self):
        return build_create_subagents_model_spec(input_media=(
            getattr(capability_config_for_agent(self.agent), "subagent_input_media_enabled", False) is True))

    # LLM: 根和递归各自持有同一 manager 创建边界；本层不得包住整个调用，否则锁外决策会重新落到锁内。
    # 函数用途: 将直属或递归派工送入原创建服务，并把停止转成明确的中断回执。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        try:
            if current_subagent_run_id(self.agent):
                nested_params = _nested_create_params(self.agent, params)
                if isinstance(nested_params, ToolHandlerOutcome):
                    return nested_params
                return execute_child_creation(
                    self.agent,
                    nested_params,
                    tool_name="create_subagents",
                )
            return execute_create_subagents_service(self.agent, params)
        except DelegationConstraintError as exc:
            return _not_started_create_result(exc)
        except ToolCancelled as exc:
            return _cancelled_create_subagents_result(exc)

    # LLM: claim前从独立items提取原逻辑资源域；不能把整批JSON当锁，也不能因新形状丢掉接替锁。
    # 函数用途: 为每个child保持原input_refs和replacement_for_run_ids逻辑锁。
    def effective_resource_scopes(self, arguments, write_boundary, workspace_root):
        from ..tooling.models import resource_scopes_for_runtime_policy

        policy = replace(self.runtime_policy, resource_scopes=ResourceScopePolicy(
            parameter_names=("input_refs", "replacement_for_run_ids"),
            parameter_kinds={"input_refs": "logical", "replacement_for_run_ids": "logical"}))
        items = arguments.get("items")
        views = items if isinstance(items, list) and items else [arguments]
        return tuple(dict.fromkeys("logical:" + scope for item in views if isinstance(item, dict)
            for scope in resource_scopes_for_runtime_policy(policy, item)))

    # LLM: 原 ToolInvocationContext 快照同时提供创建工具上界和可选选择的 schema；只在本次 handler 绑定，不能补到共享 RunParams。
    # 函数用途: 给根/递归创建传递当前真实工具快照，退出恢复，防止并发工作片串用目录或估算。
    def execute_scoped(
        self,
        params: dict[str, object],
        context: ToolInvocationContext,
    ) -> ToolHandlerOutcome:
        with bind_creation_tool_authority(context.runtime_snapshot), bind_subagent_decision_tools(context.runtime_snapshot):
            return self.execute(params)


# LLM: A propagated user/turn cancellation is a known interrupted create, not a generic handler
# crash.  Mark the operation failed (never succeeded or replayable) and tell the stop controller
# to reconcile any durable prefix; generic unknown remains reserved for genuinely unproven effects.
# 函数用途: 把派工安全点收到的停止信号转换成明确“已中断”工具结果，避免界面误报副作用未知。
def _cancelled_create_subagents_result(exc: ToolCancelled) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "create_subagents",
        False,
        json.dumps(
            {
                "ok": False,
                "error": str(exc) or "interrupted",
                "status": "cancelled",
                "message": "派工已中断；已落盘的子代理由当前停止链按结构化谱系收口。",
            },
            ensure_ascii=False,
        ),
        error_code="CANCELLED",
        effect_outcome="failed",
    )


# LLM: 递归与根工具共用规范items，不推断旧顶层goal；仅转换为原层级服务children，不改变权限。
# 函数用途: 将每个独立派工项交给下一层原创建事务。
def _nested_create_params(
    agent: SimpleAgent,
    params: dict[str, object],
) -> dict[str, object] | ToolHandlerOutcome:
    items = create_items_from_params(params)
    if isinstance(items, str):
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            items,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    delegated_items = items
    allowed_tool_values = [subagent_allowed_tools(item.params) for item in delegated_items]
    if invalid := _planned_delegation_result(agent, delegated_items, allowed_tool_values):
        return invalid
    top_c = params.get("delegation_constraints")
    children = [dict(item.params) for item in delegated_items]
    for child in children:
        child.pop("items", None)
        if top_c and "delegation_constraints" not in child:
            child["delegation_constraints"] = top_c
    return {
        "children": children,
        "dry_run": bool(params.get("dry_run", False)),
        "max_depth": params.get("max_depth", 0),
        "max_children": params.get("max_children", 0),
    }


# 函数用途: 在创建锁外完成模型建议校验与能力包首请求初始化，缩短锁内持锁时间。
def _apply_creation_prep(
    agent: SimpleAgent,
    prepared: PreparedSubagentCreation,
    decision,
    outcome,
) -> PreparedSubagentCreation:
    if not isinstance(prepared, PreparedSubagentCreation):
        return prepared
    from ..capability.subagent_package_entries import (
        prepare_subagent_entry_initialization,
        subagent_entries_enabled,
    )

    if decision is not None:
        advice = apply_subagent_model_decision(agent, decision, outcome, _decision_children(agent, prepared))
        for index, proposal in advice.items():
            if prepared.prepared_runs[index] is not None:
                prepared.prepared_runs[index] = replace(prepared.prepared_runs[index], model_advice=proposal)
    if getattr(agent, "subagents", None) is not None and subagent_entries_enabled(agent):
        if len(prepared.prepared_runs) < len(prepared.task_params) or any(
            run is None and find_reusable_named_child(agent.subagents, request) is None
            for run, request in zip(prepared.prepared_runs, prepared.task_params, strict=True)
        ):
            _decision_children(agent, prepared)
        prepared.prepared_runs[:] = [
            prepare_subagent_entry_initialization(agent, run) if run else None
            for run in prepared.prepared_runs
        ]
        return replace(prepared, entry_initialized=True)
    return prepared


# 函数用途: 刷新一次锁外准备并保持既有的 owner 容量预留一致性。
def _refresh_stale_creation_outside_guard(
    agent: SimpleAgent,
    params: dict[str, object],
    prepared: PreparedSubagentCreation,
    decision,
    outcome,
    *,
    root: str,
) -> PreparedSubagentCreation | ToolHandlerOutcome:
    current = _prepare_create_subagents(agent, params)
    if isinstance(current, ToolHandlerOutcome):
        return current
    if root and _publication_root(agent, current) != root:
        return _owner_reservation_lost_result()
    if _owner_capacity_caps(agent) and (
        len(current.task_params) != len(prepared.task_params)
        or any(
            run is None and find_reusable_named_child(agent.subagents, request) is None
            for run, request in zip(prepared.prepared_runs, current.task_params, strict=True)
        )
    ):
        return _owner_reservation_lost_result()
    refreshed = replace(current, prepared_runs=prepared.prepared_runs, entry_initialized=False)
    return _apply_creation_prep(agent, refreshed, decision, outcome)


# LLM: 60-TUI 2.2：模板、工具与规格准备（含模型建议与能力包首请求准备）全部在创建锁外完成；
#   锁内只核预留与代次 CAS 后直接物化；若进锁时发现代次已变，立即释放创建锁到锁外重做准备后再重进，
#   不在锁内滞留；最终发射启动/绑定（release_before_start=True）同样在锁外执行。
# 函数用途: 在原创建服务批量建议模型，复核后只把 pending 绑定原准备载体，等待期间仍可取消。
def execute_create_subagents_service(
    agent: SimpleAgent,
    params: dict[str, object],
) -> ToolHandlerOutcome:
    """Create audit/runtime children without pretending an internal service call is a model tool call."""

    from ..subagents.services.persistence.owner_capacity import (
        bind_owner_reservation,
        owner_reservation_held,
        release_owner_reservation,
    )
    from ..subagents.services.persistence.run_index import SubagentRunIndexUnavailable

    materialization_started = False
    reservation = None
    tracker: dict[str, Any] = {"tracked": False, "committed": 0}
    try:
        with ExitStack() as pins:
            generation = pins.enter_context(_pinned_creation_generation(agent))
            root_hint = _bound_publication_root(agent)
            root_generation = pins.enter_context(_pinned_creation_generation(agent, root_id=root_hint)) if root_hint else None
            prepared = _prepare_create_subagents(agent, params)
            if isinstance(prepared, ToolHandlerOutcome):
                return prepared
            decision = prepare_subagent_model_decision(agent, params, lambda: _decision_children(agent, prepared))
            outcome = decide_subagent_models(agent, decision) if decision is not None else None
            prepared = _apply_creation_prep(agent, prepared, decision, outcome)
            reservation = _reserve_owner_batch(agent, prepared)
            if isinstance(reservation, ToolHandlerOutcome):
                return reservation
            manager = agent.subagents
            max_outside_reprep = 2
            publication = None
            with bind_owner_reservation(reservation):
                for prep_attempt in range(max_outside_reprep + 1):
                    root = _publication_root(agent, prepared)
                    guard = manager.root_creation_guard(root) if root else _create_subagents_transaction(agent)
                    need_outside_reprep = False
                    # 全项目代次仍覆盖锁外准备；取得根锁后只在此处核对，随后不同根可并行发表。
                    with guard:
                        raise_if_cancelled()
                        if reservation is not None and not owner_reservation_held(reservation):
                            return _owner_reservation_lost_result()
                        if _prepared_is_stale(agent, root_generation if root else generation, decision, root_id=root):
                            if prep_attempt < max_outside_reprep and callable(getattr(manager, "creation_guard", None)):
                                need_outside_reprep = True
                            else:
                                refreshed = _refresh_stale_creation_outside_guard(
                                    agent, params, prepared, decision, outcome, root=root,
                                )
                                if isinstance(refreshed, ToolHandlerOutcome):
                                    return refreshed
                                prepared = refreshed
                        if not need_outside_reprep:
                            materialization_started = True
                            token = _MATERIALIZATION_TRACKER.set(tracker)
                            deferred_slot: list[Any] | None = (
                                [] if (not root and callable(getattr(manager, "creation_guard", None))) else None
                            )
                            pub_token = _DEFERRED_PUBLICATION_SLOT.set(deferred_slot)
                            try:
                                if root:
                                    publication = _materialize_create_subagents(
                                        agent, prepared, release_before_start=True,
                                    )
                                else:
                                    direct_outcome = _materialize_create_subagents(agent, prepared)
                                    if deferred_slot:
                                        publication = deferred_slot[0]
                                    else:
                                        return direct_outcome
                            finally:
                                _DEFERRED_PUBLICATION_SLOT.reset(pub_token)
                                _MATERIALIZATION_TRACKER.reset(token)
                            break
                    # 发现代次已变且尚有锁外重试次数：已退出 CG_BARRIER/CG，在锁外重新准备后再进锁。
                    generation = pins.enter_context(_pinned_creation_generation(agent))
                    root_hint = _bound_publication_root(agent)
                    root_generation = (
                        pins.enter_context(_pinned_creation_generation(agent, root_id=root_hint))
                        if root_hint else None
                    )
                    refreshed = _refresh_stale_creation_outside_guard(
                        agent, params, prepared, decision, outcome, root=root,
                    )
                    if isinstance(refreshed, ToolHandlerOutcome):
                        return refreshed
                    prepared = refreshed
            raise_if_cancelled()
            return publication()
    except (ToolCancelled, InterruptedError):
        raise
    except Exception as exc:
        import logging
        import traceback as _tb

        from ..common.log_redaction import redact_sensitive_text

        pre_commit_db_busy = (
            tracker.get("tracked") is True
            and int(tracker.get("committed", 0)) == 0
            and isinstance(exc, sqlite3.OperationalError)
            and classify_sqlite_operational_error(exc) == "bounded_backoff"
            and getattr(exc, "_run_authority_not_committed", False) is True
            and getattr(exc, "_thread_rollback_failed", False) is not True
        )
        index_preflight = not materialization_started and isinstance(exc, SubagentRunIndexUnavailable)
        if not index_preflight and not pre_commit_db_busy:
            logging.getLogger(__name__).error(
                "create_subagents crashed: %s\n%s",
                type(exc).__name__,
                redact_sensitive_text(_tb.format_exc()),
            )

        if pre_commit_db_busy:
            reason = redact_sensitive_text(str(exc))
            return ToolHandlerOutcome(
                "create_subagents",
                False,
                f"运行账本暂时繁忙（{type(exc).__name__}: {reason}），本次尚未创建任何子代理；"
                "请保持原任务参数直接重试。",
                error_code="RUNTIME_DB_RECOVERY_DEFERRED",
                reported_error_code=getattr(exc, "error_code", "") or "RUNTIME_DB_BUSY",
                effect_outcome="not_started",
                result_envelope={
                    "error_type": type(exc).__name__,
                    "reason": reason,
                    "failure_stage": "materialization_pre_commit",
                    "partial_creation_possible": False,
                    "retryable": True,
                    "sqlite_error": sqlite_error_details(exc),
                },
            )

        # 名额预留与模型建议在物化前执行，只有物化会开始写入本批孩子的正式记录。
        if not materialization_started:
            reason = redact_sensitive_text(str(exc))
            if index_preflight:
                next_step = (
                    "先用 list_agents 核实运行账本；若仍报索引未就绪，请等待原提交或恢复完成后，"
                    "再提交同一派工请求；不要更换任务身份或重复派工。"
                )
            else:
                next_step = "请按上述原因检查预检所需的参数或运行状态，确认恢复后再提交同一派工请求。"
            return ToolHandlerOutcome(
                "create_subagents", False,
                f"子代理创建预检未通过：{type(exc).__name__}: {reason}。本次尚未创建子代理。" + next_step,
                error_code=getattr(exc, "error_code", "") or "TOOL_EXECUTION_FAILED",
                effect_outcome="not_started",
                result_envelope={"error_type": type(exc).__name__, "reason": reason,
                                 "failure_stage": "preflight", "partial_creation_possible": False},
            )

        return ToolHandlerOutcome(
            "create_subagents",
            False,
            f"子代理创建服务出错（{type(exc).__name__}），不是已经确认的参数错误。"
            "可能已有部分创建；先用 list_agents 核对当前子代理，避免重复派工。",
            error_code="TOOL_EXECUTION_FAILED",
            effect_outcome="unknown",
            result_envelope={"error_type": type(exc).__name__, "partial_creation_possible": True,
                             "error_category": "storage" if isinstance(exc, OSError) else "internal"},
        )
    finally:
        release_owner_reservation(reservation, manager=getattr(agent, "subagents", None))


# LLM: L40：只有 owner 级上限适用时才在锁外给尚未冻结的新孩子分配准备身份（不重冻已有项、不取创建锁），让预留记下将发表的
#   run id 作“从未发表”的核验依据；锁内物化沿同一准备对象重冻并提交，id 不变。分配出错不在这里报，留给锁内原物化路径照旧处理。
# 函数用途: 在根创建锁之前为本批申请 owner 级整批预留，返回预留、结构化拒绝或 None。
def _reserve_owner_batch(agent: SimpleAgent, prepared: PreparedSubagentCreation):
    caps = _owner_capacity_caps(agent)
    if not caps or not prepared.task_params:
        return None
    runs = prepared.prepared_runs
    while len(runs) < len(prepared.task_params):
        runs.append(None)
    for index, params in enumerate(prepared.task_params):
        if runs[index] is None and find_reusable_named_child(agent.subagents, params) is None:
            runs[index] = agent.subagents.base_service.prepare_run(params=params)
    run_ids = [run.run_id for run in runs if run is not None]
    return _reserve_owner_creation_capacity(agent, caps, len(run_ids), run_ids)


# 函数用途: 本批 owner 预留在进入根创建锁前已过期并被回收时的整批未启动回执。
def _owner_reservation_lost_result() -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "create_subagents",
        False,
        "本批的 owner 级预留已失效，或并发变更后原预留不覆盖待创建项；本批没有创建任何子代理。"
        "可以直接重新提交同一派工。",
        error_code="SUBAGENT_CAPACITY_UNAVAILABLE",
        effect_outcome="not_started",
    )


# 无创建锁（无 manager 或其不提供创建锁）时的代次哨兵：没有互斥语义可核，直接沿用锁外准备。
_NO_CREATION_GUARD = object()


# LLM: 有创建锁时钉住其工作区代次条目直到锁内 CAS 结束（A18 活动引用不被淘汰）；无创建锁给哨兵，拿不到工作区给 None。
# 函数用途: 记下并钉住锁外准备所依据的子代理创建事务代次。
@contextmanager
def _pinned_creation_generation(agent: object, *, root_id: str = ""):
    manager = getattr(agent, "subagents", None)
    if not callable(getattr(manager, "creation_guard", None)):
        yield _NO_CREATION_GUARD
        return
    workspace = getattr(manager, "workspace", None)
    if workspace is None:
        yield None
        return
    from ..subagents.coordination import pinned_creation_generation

    with pinned_creation_generation(workspace, root_id=root_id) as generation:
        yield generation


# LLM: 有创建锁时取其工作区的事务代次；拿不到工作区返回 None，提交时一律在锁内重新准备。
# 函数用途: 读取锁外准备所依据的子代理创建事务代次，供锁内版本 CAS 比对。
def _creation_generation(agent: object, *, root_id: str = ""):
    manager = getattr(agent, "subagents", None)
    if not callable(getattr(manager, "creation_guard", None)):
        return _NO_CREATION_GUARD
    workspace = getattr(manager, "workspace", None)
    if workspace is None:
        return None
    from ..subagents.coordination import creation_generation

    return creation_generation(workspace, root_id=root_id)


# LLM: 有创建锁：锁内代次与准备前一致才沿用锁外准备（版本 CAS），拿不到代次一律重新准备。
#   无创建锁（无互斥可核）：保持原两段语义，只有锁外做过模型建议时才在提交前重新准备。
# 函数用途: 判断锁外准备在提交时是否必须在锁内重新准备。
def _prepared_is_stale(agent: object, generation, decision, *, root_id: str = "") -> bool:
    if generation is _NO_CREATION_GUARD:
        return decision is not None
    return generation is None or _creation_generation(agent, root_id=root_id) != generation


# LLM: One owner-local file guard serializes only create preflight/materialization;
# stop-side reconciliation also waits on this exact manager-owned boundary before
# re-reading lineage. Child runtime remains fully parallel and never holds this lock.
# 函数用途: 复用 manager 的唯一创建事务锁，防止并发重复创建和停止时漏掉迟到子代理。
def _create_subagents_transaction(agent: object):
    guard = getattr(getattr(agent, "subagents", None), "creation_guard", None)
    if not callable(guard):
        return nullcontext()
    return guard()

# LLM: 所有请求共用规范items准备；旧单派仅从宿主迁移事实选择回执投影，不保留另一条创建实现。
# 函数用途: 整批准备直属子代理，失败时不创建，v1兼容不改变事务或权限。
def _prepare_create_subagents(agent: SimpleAgent, params: dict[str, object]) -> PreparedSubagentCreation | ToolHandlerOutcome:
    if not agent.config.enable_subagents:
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            "配置已禁用 subagent。",
            error_code="TOOL_UNAVAILABLE",
            effect_outcome="not_started",
        )
    items = create_items_from_params(params)
    if isinstance(items, str):
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            items,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    prepared = _prepare_items(agent, items, params)
    migration = params.get("__input_migration") or {}
    projection = migration.get("create_projection") or {}
    if isinstance(prepared, PreparedSubagentCreation) and projection.get("single") is True:
        prepared = replace(prepared, batch=False)
    return prepared


# LLM: A cancellation after materialization but before publication must leave the record visible
# to stop-side lineage reconciliation without binding or starting a new child execution.
# 函数用途: 发布单个已创建子代理前再次检查停止信号，避免停止后仍启动后台执行。
def _created_tasks_result(
    agent: SimpleAgent,
    resolutions: list[CreateTaskResolution],
    allowed_tools: list[str] | str | None,
    request_params: dict[str, object],
) -> ToolHandlerOutcome:
    raise_if_cancelled()
    tasks = [item.task for item in resolutions]
    replacement_records = record_create_replacements(agent, tasks)
    if replacement_records and not replacement_records_allow_start(replacement_records):
        return _replacement_record_failure_result(agent, resolutions, replacement_records)
    lifecycle = publish_created_subagents(CreatedSubagentLifecycleRequest(agent, tasks, request_params))
    relation_fence = fence_inactive_audit_investigations(agent, tasks)
    payload = create_subagents_payload(
        CreateSubagentsPayloadInput(
            agent=agent,
            resolutions=resolutions,
            allowed_tools=allowed_tools,
            request_params=request_params,
            auto_start=lifecycle.auto_start,
            replacement_records=replacement_records,
            conversation_bind_errors=lifecycle.conversation_bind_errors,
        )
    )
    if relation_fence:
        payload["finding_investigation_fence"] = relation_fence
    # 派工计划写入 task_progress 待办，供进度展示和续轮使用；note 同时进入工具结果。
    if seed := seed_dispatch_task_progress(agent, tasks):
        payload["task_progress_seed"] = {**seed, "note": DISPATCH_SEED_NOTE}
    # P1 covers 绑定回执:回显绑定/警示绑错 id/没绑时提醒清单还有 open 项可绑。
    if binding := dispatch_coverage_binding(agent, tasks):
        payload["coverage_binding"] = binding
    return _create_subagents_success(payload)


# LLM: 全批次规格（含显式模型引用）先构造成功才物化；重复准备没有创建副作用，参数错误不能留下部分 child。
# 函数用途: 校验批量派工并返回原创建规格，供锁外建议和最终物化共用。
def _prepare_items(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
    request_params: dict[str, object],
) -> PreparedSubagentCreation | ToolHandlerOutcome:
    top_c = request_params.get("delegation_constraints")
    if top_c:
        for item in items:
            if "delegation_constraints" not in item.params:
                item.params["delegation_constraints"] = top_c
    capacity = _checked_creation_capacity(agent)
    if isinstance(capacity, ToolHandlerOutcome):
        if not capacity.effect_outcome:
            capacity.effect_outcome = "not_started"
        return capacity
    slots, limits = capacity
    if len(items) > slots:
        quota_outcome = _subagent_quota_result(len(items), slots, limits)
        if not quota_outcome.effect_outcome:
            quota_outcome.effect_outcome = "not_started"
        return quota_outcome
    related_items, relation_error = _items_with_finding_relations(agent, items)
    if relation_error:
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            relation_error,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    capped = _items_with_parent_context(agent, related_items)
    capped, skill_error = _items_with_skill_snapshot_refs(agent, capped)
    if skill_error:
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            skill_error,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    capped, audit_scope_error = _items_with_audit_child_scopes(agent, capped)
    if audit_scope_error:
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            audit_scope_error,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    allowed_tool_values = [subagent_allowed_tools(item.params) for item in capped]
    if invalid := _planned_delegation_result(agent, capped, allowed_tool_values):
        return invalid
    validation = _validate_items(agent, capped, allowed_tool_values)
    if validation:
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            validation,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    try:
        task_params = _indexed_item_run_params(agent, capped)
    except (ModelProfileError, SubagentInputMediaError, DelegationConstraintError) as exc:
        return _not_started_create_result(exc)
    if goal_error := _persistent_goal_scope_error(task_params):
        return ToolHandlerOutcome(
            "create_subagents",
            False,
            goal_error,
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
        )
    if invalid := _replacement_preflight_result(agent, task_params):
        return invalid
    if invalid := _input_read_scope_result(agent, capped, task_params):
        return invalid
    return PreparedSubagentCreation(task_params, capped, allowed_tool_values, request_params, batch=True)


# LLM: 先查原持久复用；仅新孩子只读准备一次身份，第二次校验沿同一 task 重冻当前规格和权限，不物化或新建去重记录。
# 函数用途: 将模型建议绑定到随后提交的真实准备对象，现有孩子不分配准备身份或重新选模型。
def _decision_children(agent: SimpleAgent, prepared: PreparedSubagentCreation) -> list[SubagentModelInput]:
    while len(prepared.prepared_runs) < len(prepared.task_params):
        prepared.prepared_runs.append(None)
    result = []
    for index, (item, params) in enumerate(zip(prepared.items, prepared.task_params, strict=True)):
        reused = find_reusable_named_child(agent.subagents, params) is not None
        run = prepared.prepared_runs[index]
        if not reused:
            service = agent.subagents.base_service
            run = service.refreeze_run(params=params, prepared=run) if run else service.prepare_run(params=params)
        prepared.prepared_runs[index] = None if reused else run
        result.append(SubagentModelInput(item.params, params, reused, run.task if run and not reused else None))
    return result



def _bound_publication_root(agent) -> str:
    run = getattr(agent, "_current_run_params", None)
    attributes = getattr(run, "task_attributes", None) or {}
    root = attributes.get("conversation_task_id") if isinstance(attributes, dict) else None
    if not isinstance(root, str) or not root or not callable(getattr(agent.subagents, "root_creation_guard", None)):
        return ""
    return root


def _publication_root(agent, prepared: PreparedSubagentCreation) -> str:
    root = _bound_publication_root(agent)
    if not root or not prepared.task_params or any(
        params.root_id != root or params.parent_id not in {"", root}
        or (params.attributes or {}).get("replacement_for_run_ids")
        for params in prepared.task_params
    ):
        return ""
    return root

# LLM: 唯一物化出口持原 creation_guard；开启包准备时给同一 canonical 对象传 typed 初始化材料，Jev off 不调用选择模型。
# 函数用途: 把最终验证过的单项或批量规格沿原幂等和发布机制落盘。
def _materialize_create_subagents(agent: SimpleAgent, prepared: PreparedSubagentCreation, *, release_before_start=False):
    if not getattr(prepared, "entry_initialized", False):
        from ..capability.subagent_package_entries import (
            prepare_subagent_entry_initialization,
            subagent_entries_enabled,
        )

        if subagent_entries_enabled(agent):
            _decision_children(agent, prepared)
            prepared.prepared_runs[:] = [prepare_subagent_entry_initialization(agent, run) if run else None
                                         for run in prepared.prepared_runs]
    resolutions = _resolve_task_params(agent, prepared.task_params, prepared.prepared_runs)
    if not prepared.batch:
        def finish():
            return _created_tasks_result(agent, resolutions, prepared.allowed_tools[0], prepared.request_params)
    else:
        request = CreatedItemsResultRequest(
            agent=agent, resolutions=resolutions, allowed_tool_values=prepared.allowed_tools,
            request_params=prepared.request_params, capped_items=prepared.items,
        )
        _save_created_items(request)
        def finish():
            return _created_items_result(request)
    if release_before_start:
        return finish
    deferred_slot = _DEFERRED_PUBLICATION_SLOT.get()
    if deferred_slot is not None:
        deferred_slot.append(finish)
        return None
    return finish()


# LLM: Batch persistence is cancellation-aware between records.  Partial canonical records are
# intentional and remain discoverable by exact request lineage; no late lifecycle publication is
# allowed after the token flips.
# 函数用途: 批量保存和发布子代理时逐项检查停止信号，跳过 create_run 已持久落盘且无未落盘增量的记录。
def _save_created_items(request: CreatedItemsResultRequest) -> None:
    for item in request.resolutions:
        raise_if_cancelled()
        if getattr(item, "persisted", False) or item.reused:
            continue
        request.agent.subagents.save(item.task)


def _created_items_result(request: CreatedItemsResultRequest) -> ToolHandlerOutcome:
    tasks = [item.task for item in request.resolutions]
    raise_if_cancelled()
    replacement_records = record_create_replacements(request.agent, tasks)
    if replacement_records and not replacement_records_allow_start(replacement_records):
        return _replacement_record_failure_result(
            request.agent,
            request.resolutions,
            replacement_records,
        )
    payload_request = _items_payload_request(request.request_params, request.capped_items)
    lifecycle = publish_created_subagents(CreatedSubagentLifecycleRequest(request.agent, tasks, payload_request))
    relation_fence = fence_inactive_audit_investigations(request.agent, tasks)
    payload = create_subagents_payload(
        CreateSubagentsPayloadInput(
            agent=request.agent,
            resolutions=request.resolutions,
            allowed_tools=_payload_allowed_tools(request.allowed_tool_values),
            request_params=payload_request,
            auto_start=lifecycle.auto_start,
            replacement_records=replacement_records,
            conversation_bind_errors=lifecycle.conversation_bind_errors,
        )
    )
    if relation_fence:
        payload["finding_investigation_fence"] = relation_fence
    payload["batch_mode"] = "items"
    # 单任务与 items 批量共用同一套进度账本和监督出口。
    if seed := seed_dispatch_task_progress(request.agent, tasks):
        payload["task_progress_seed"] = {**seed, "note": DISPATCH_SEED_NOTE}
    # P1 covers 绑定回执。
    if binding := dispatch_coverage_binding(request.agent, tasks):
        payload["coverage_binding"] = binding
    return _create_subagents_success(payload)


# LLM: Replacement source validation runs after full parameter normalization but
# before any run id, workspace, authority row, or lifecycle event is materialized.
# 函数用途: 把无效接管关系作为整批未启动错误返回，避免先造 child 再发现旧 run 不可接管。
def _replacement_preflight_result(
    agent: SimpleAgent,
    task_params: list[CreateRunParams],
) -> ToolHandlerOutcome | None:
    issues = validate_create_replacements(agent, task_params)
    if not issues:
        return None
    payload = {
        "ok": False,
        "error_code": "SUBAGENT_REPLACEMENT_INVALID",
        "error": "接管关系无效；本批没有创建任何子代理。",
        "issues": issues,
        "next_action": {
            "action": "repair_replacement_run_ids_and_retry",
            "retry_tool": "create_subagents",
        },
    }
    return ToolHandlerOutcome(
        "create_subagents",
        False,
        json.dumps(payload, ensure_ascii=False, indent=2),
        error_code="SUBAGENT_REPLACEMENT_INVALID",
        effect_outcome="not_started",
    )


# LLM: 在全部参数规范化之后、任何 run/工作区/权威行物化之前运行；只读显式输入字段，
#   子代理读不到就整批 not_started 拒绝，与越界产物和无效接管的结构化拒绝同一约定。
# 函数用途: 创建前拦下子代理根本读不到的输入路径，并用大白话告诉父代理先把文件放进工作区或写进任务。
def _input_read_scope_result(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
    task_params: list[CreateRunParams],
) -> ToolHandlerOutcome | None:
    failure = input_read_scope_failure(agent, [item.params for item in items], task_params)
    if failure is None:
        return None
    return ToolHandlerOutcome(
        "create_subagents",
        False,
        json.dumps(failure, ensure_ascii=False, indent=2),
        error_code=INPUT_PATH_NOT_VISIBLE_ERROR_CODE,
        effect_outcome="not_started",
    )


# LLM: Lifecycle publication is forbidden after a replacement edge write fails;
# newly created records are fenced terminal and their failure remains structured.
# 函数用途: 接管落账异常时取消尚未启动的新 child，并向模型返回可恢复的明确错误。
def _replacement_record_failure_result(
    agent: SimpleAgent,
    resolutions: list[CreateTaskResolution],
    records: list[dict[str, object]],
) -> ToolHandlerOutcome:
    cancelled = cancel_unstarted_replacement_tasks(agent.subagents, resolutions, records)
    payload = {
        "ok": False,
        "error_code": "SUBAGENT_REPLACEMENT_RECORD_FAILED",
        "error": "接管关系未全部落账；本批新 child 均未启动。",
        "replacement_records": records,
        "creation_fence": cancelled,
        "next_action": {
            "action": "retry_after_replacement_state_recovers",
            "retry_tool": "create_subagents",
        },
    }
    return ToolHandlerOutcome(
        "create_subagents",
        False,
        json.dumps(payload, ensure_ascii=False, indent=2),
        error_code="SUBAGENT_REPLACEMENT_RECORD_FAILED",
        effect_outcome="not_started",
    )


# LLM: The compact result envelope preserves typed scheduling and bounded Todo
# facts across large-output externalization; it must not copy goals or child output.
# 函数用途: 生成成功派工结果，并保留 TUI 仍需读取的结构化小字段。
def _create_subagents_success(payload: dict[str, object]) -> ToolHandlerOutcome:
    lifecycle = payload.get("schedule_lifecycle")
    envelope = {"schedule_lifecycle": dict(lifecycle)} if isinstance(lifecycle, dict) else {}
    progress_seed = payload.get("task_progress_seed")
    if isinstance(progress_seed, dict):
        envelope["task_progress_seed"] = {
            "run_id": str(progress_seed.get("run_id") or ""),
            "seeded": _positive_limit(progress_seed.get("seeded")),
            "generation_id": str(progress_seed.get("generation_id") or ""),
            "plan_revision": _positive_limit(progress_seed.get("plan_revision")),
            "items": [
                {
                    "id": str(item.get("id") or ""),
                    "title": str(item.get("title") or ""),
                    "status": str(item.get("status") or "pending"),
                }
                for item in list(progress_seed.get("items") or [])[:64]
                if isinstance(item, dict)
            ],
        }
    coverage_binding = payload.get("coverage_binding")
    if isinstance(coverage_binding, dict):
        envelope["coverage_binding"] = _bounded_coverage_binding(coverage_binding)
    return ToolHandlerOutcome(
        "create_subagents",
        True,
        json.dumps(payload, ensure_ascii=False, indent=2),
        result_envelope=envelope,
    )


# LLM: Only bounded ids and explicit exact bindings survive output reduction;
# human notes and arbitrary provider payload fields must not enter the envelope.
# 函数用途: 压缩派工绑定回执，供当前模型轮和 TUI 读取稳定的小字段。
def _bounded_coverage_binding(binding: dict[str, object]) -> dict[str, object]:
    raw_bound = binding.get("bound")
    bound = dict(raw_bound) if isinstance(raw_bound, dict) else {}
    return {
        "schema_version": str(binding.get("schema_version") or ""),
        "binding_mode": str(binding.get("binding_mode") or ""),
        "ledger_run_id": str(binding.get("ledger_run_id") or ""),
        "open_target_ids": _bounded_text_list(binding.get("open_target_ids")),
        "open_count": _positive_limit(binding.get("open_count")),
        "bound": {
            str(run_id): _bounded_text_list(covers)
            for run_id, covers in bound.items()
            if str(run_id or "").strip()
        },
        "unbound_child_run_ids": _bounded_text_list(
            binding.get("unbound_child_run_ids")
        ),
    }


# LLM: Envelope arrays are capped and normalized without accepting scalar prose.
# 函数用途: 把绑定回执中的字符串数组限制为最多 24 个非空值。
def _bounded_text_list(value: object) -> list[str]:
    values = value if isinstance(value, list | tuple) else ()
    return [str(item) for item in list(values)[:24] if str(item or "").strip()]


def _items_with_parent_context(agent: SimpleAgent, items: list[CreateSubagentItem]) -> list[CreateSubagentItem]:
    return [
        CreateSubagentItem(goal=item.goal, params=append_parent_shared_context(agent, item.params))
        for item in items
    ]


def _items_with_finding_relations(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
) -> tuple[list[CreateSubagentItem], str]:
    related: list[CreateSubagentItem] = []
    for item in items:
        params, error = prepare_audit_finding_relation(
            agent,
            item.params,
            goal=item.goal,
        )
        if error:
            return [], error
        related.append(CreateSubagentItem(goal=item.goal, params=params))
    return related, ""


def _items_with_skill_snapshot_refs(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
) -> tuple[list[CreateSubagentItem], str]:
    normalized: list[CreateSubagentItem] = []
    for index, item in enumerate(items):
        params, error = _params_with_skill_snapshot_refs(agent, item.params)
        if error:
            return [], f"items[{index}] {error}"
        normalized.append(CreateSubagentItem(goal=item.goal, params=params))
    return normalized, ""


def _items_with_audit_child_scopes(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
) -> tuple[list[CreateSubagentItem], str]:
    scoped: list[CreateSubagentItem] = []
    for index, item in enumerate(items):
        params, error = prepare_audit_child_creation_scope(agent, item.params)
        if error:
            return [], f"items[{index}] {error}"
        scoped.append(CreateSubagentItem(goal=item.goal, params=params))
    return scoped, ""


# LLM: 派工只从父级当前快照铸造引用；模型 attributes 中的旧引用先删除，包固定整包摘要和激活代次，不展开私有成员。
# 函数用途: 将显式 allowed_skills 规范化为可继承的公开 Skill／能力包引用，并在创建前拒绝整批缺失能力。
def _params_with_skill_snapshot_refs(
    agent: SimpleAgent,
    params: dict[str, object],
) -> tuple[dict[str, object], str]:
    requested = string_list(params.get("allowed_skills"), TOOL_TEXT_LIST_OPTIONS)
    normalized = dict(params)
    attrs = dict(params.get("attributes") or {}) if isinstance(params.get("attributes"), dict) else {}
    attrs.pop("skill_snapshot_refs", None)
    if not requested:
        normalized.pop("allowed_skills", None)
        normalized["attributes"] = attrs
        return normalized, ""
    try:
        snapshot = agent.current_skill_snapshot()
        entries = []
        missing = []
        seen: set[str] = set()
        for reference in requested:
            entry = snapshot.resolve_reference(reference)
            if entry is None:
                missing.append(reference)
                continue
            if entry.stable_id not in seen:
                entries.append(entry)
                seen.add(entry.stable_id)
    except SkillSnapshotError as exc:
        return normalized, f"无法读取当前 Skill 快照：{exc}"
    if missing:
        return normalized, "allowed_skills 含当前 owner 不可用或已禁用的 Skill／能力包：" + ", ".join(missing)
    normalized["allowed_skills"] = [entry.stable_id for entry in entries]
    attrs["skill_snapshot_refs"] = [entry.to_ref() for entry in entries]
    normalized["attributes"] = attrs
    return normalized, ""


def _validate_items(
    agent: SimpleAgent,
    items: list[CreateSubagentItem],
    allowed_tool_values: list[list[str] | None],
) -> str:
    seen: set[str] = set()
    for item, allowed_tools in zip(items, allowed_tool_values, strict=True):
        identity = subagent_intent_identity({}, item.params)
        if identity in seen:
            return (
                "create_subagents items 含重复的结构化子任务；每项必须是不同的具体工作。"
                "若确实需要多个代理，请把职责、交付边界或 replacement_for_run_ids 明确拆开。"
            )
        seen.add(identity)
        validation = _validate_single_goal(ValidateSingleGoalRequest(agent, item.params, item.goal, allowed_tools))
        if validation:
            return validation
    return ""


# LLM: S1-6（V2-W6）：persistent_goal 只有在孩子工具范围含 get_goal 与 update_goal 时才能成立。范围取物化所用的
#   同一份 create_run_params 结果（继承范围也经同一解析），判定与 seed_delegated_goal 一致；缺工具时在任何 run 物化
#   之前按原参数错误返回。seed_delegated_goal 的 ValueError 保留作纵深防御。
# 函数用途: 预校验带 persistent_goal 的子任务工具范围，返回缺失说明（空串表示通过）。
def _persistent_goal_scope_error(task_params: list[CreateRunParams]) -> str:
    for index, run_params in enumerate(task_params, start=1):
        if not str((run_params.attributes or {}).get("persistent_goal") or "").strip():
            continue
        granted = set(run_params.allowed_tools or [])
        missing = [name for name in ("get_goal", "update_goal") if name not in granted]
        if missing:
            return (f"第 {index} 项带 persistent_goal，但子代理工具范围缺少 {'、'.join(missing)}；"
                    "请把它们加入 allowed_tools，或去掉 persistent_goal 改为普通派工。")
    return ""


def _indexed_item_run_params(agent: SimpleAgent, items: list[CreateSubagentItem]) -> list[CreateRunParams]:
    prepared = [
        create_run_params(
            agent,
            item.params,
            item.goal,
            subagent_allowed_tools(item.params),
        )
        for item in items
    ]
    start_index = _next_system_lineage_index(agent, prepared)
    run_params_by_item: list[CreateRunParams] = []
    for offset, run_params in enumerate(prepared):
        index = start_index + offset
        indexed = _indexed_item_params(run_params, index=index, total=len(items))
        run_params_by_item.append(indexed)
    return run_params_by_item


# LLM: Generated display names are stable sibling identities for TUI/Web control.
# The ordinal is scoped to the exact parent and generated root-lineage prefix and
# includes terminal history so a
# later batch cannot reuse an earlier child's name.
# 函数用途: 为同一父代理后续批次找到尚未使用的下一个系统编号。
def _next_system_lineage_index(
    agent: SimpleAgent,
    prepared: list[CreateRunParams],
) -> int:
    if not prepared:
        return 1
    from ..subagents.manager import creation_run_index, read_after_pending_commit

    parent_id = str(prepared[0].parent_id or "").strip()
    index = creation_run_index(agent.subagents)
    if index is not None:
        return read_after_pending_commit(partial(index.next_system_index, parent_id, _DEFAULT_DEPTH))
    pattern = re.compile(
        rf"^agent-d{_DEFAULT_DEPTH}-.+-(?P<index>[1-9][0-9]*)$"
    )
    try:
        existing = list(agent.subagents.list_runs())
    except (AttributeError, OSError, TypeError, ValueError):
        return 1
    highest = 0
    for task in existing:
        if str(getattr(task, "parent_id", "") or "").strip() != parent_id:
            continue
        match = pattern.fullmatch(str(getattr(task, "agent_name", "") or "").strip())
        if match:
            highest = max(highest, int(match.group("index")))
    return highest + 1


def _items_payload_request(request_params: dict[str, object], items: list[CreateSubagentItem]) -> dict[str, object]:
    payload_request = dict(request_params)
    payload_request["items"] = [item.params for item in items]
    return payload_request


def _validate_single_goal(request: ValidateSingleGoalRequest) -> str:
    missing_write_root = explicit_root_missing_write_root_error(request.agent, request.params, request.goal)
    if missing_write_root:
        return missing_write_root
    target_error = external_write_target_error(
        ExternalWriteTargetRequest(
            agent=request.agent,
            allowed_tools=request.allowed_tools or CODING_SUBAGENT_TOOLS,
            params=request.params,
        )
    )
    return target_error or ""


# LLM: 逐项取消检查和原持久幂等不变；可选准备身份只透传，部分创建仍由原 canonical 父链供停止协调发现。
# 函数用途: 逐个创建或复用子代理，保持准备对象并在安全点响应停止，避免整批继续落盘。
def _resolve_task_params(agent: SimpleAgent, task_params: list[CreateRunParams], prepared_runs: list[PreparedSubagentRun | None] | None = None) -> list[CreateTaskResolution]:
    tracker = _MATERIALIZATION_TRACKER.get()
    if tracker is not None:
        tracker["tracked"] = True
    resolutions: list[CreateTaskResolution] = []
    for index, item in enumerate(task_params):
        raise_if_cancelled()
        prepared = prepared_runs[index] if prepared_runs and index < len(prepared_runs) else None
        resolution = resolve_create_run(agent.subagents, item, prepared=prepared)
        if tracker is not None and not resolution.reused:
            tracker["committed"] = int(tracker.get("committed", 0)) + 1
        resolutions.append(resolution)
    raise_if_cancelled()
    return resolutions


def _payload_allowed_tools(values: list[list[str] | None]) -> list[str] | str | None:
    if not values:
        return None
    first = values[0]
    if all(value == first for value in values):
        return first
    return "per_item"


# LLM: Zero means this layer adds no limit; invalid values never become accidental negative capacity.
# 函数用途: 把配置容量收紧为非负整数。
def _positive_limit(value: object) -> int:
    if not isinstance(value, (int, float, str)):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0
