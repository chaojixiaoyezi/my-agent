
# LLM: 递归创建在全部规格校验成功后才物化；锁外建议返回后重冻同一准备身份，仍先复查原权限和持久复用。
# 模块用途: 沿原调度器提交当前 child 的下一层准备对象，显式模型优先，现有孩子保持原记录。
from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass, replace

from ..action_protocol import subagent_schedule_envelope_from_payload
from ..common.cancellation import raise_if_cancelled
from ..common.value_parsing import TOOL_TEXT_LIST_OPTIONS, string_list
from ..runtime_context import current_subagent_run_id
from ..runtime_errors import runtime_error_report
from ..settings.model_profiles import ModelProfileError
from ..subagents.services.hierarchy.qa_scheduler import quality_advice_payload
from ..subagents.services.hierarchy.schedule_idempotency import find_reusable_scheduled_child
from ..subagents.services.hierarchy.scheduler import (
    HierarchyChildSpec,
    HierarchyScheduleRequest,
    HierarchyScheduleResult,
    _child_create_params,
    scheduled_child_create_params,
)
from ..tooling.models import ToolHandlerOutcome
from .orchestration.capacity import (
    checked_creation_capacity,
    owner_capacity_caps,
    reserve_owner_creation_capacity,
    subagent_quota_result,
)
from .orchestration.create_constraints import resolved_extra_write_roots
from .orchestration.create_context import create_context_manifest, create_context_packs
from .orchestration.create_policy import (
    create_task_attributes,
    normalize_create_output_params,
)
from .orchestration.create_read_scope import (
    INPUT_PATH_NOT_VISIBLE_ERROR_CODE,
    input_read_scope_failure,
)
from .orchestration.decision_subagent import (
    SubagentModelInput,
    apply_subagent_model_decision,
    decide_subagent_models,
    prepare_subagent_model_decision,
)
from .orchestration.dispatch.start_receipt import auto_start_accepted
from .orchestration.dispatch.state_contract import dispatch_state_contract_payload
from .orchestration.input_media_refs import SubagentInputMediaError
from .orchestration.lifecycle import (
    CreatedSubagentLifecycleRequest,
    publish_created_subagents,
)
from .orchestration.write_guard import ExternalWriteTargetRequest, external_write_target_error
from .parameters import _bool_param, _non_negative_int


@dataclass(frozen=True)
class ScheduleRequestBuildParams:
    agent: object
    parent_run_id: str
    child_specs: list[HierarchyChildSpec]
    raw_params: dict[str, object]


@dataclass(frozen=True)
class ScheduleLifecyclePayload:
    auto_start: dict[str, object] | None
    load_errors: list[dict[str, object]]
    conversation_bind_errors: list[dict[str, object]]


# LLM: 在任何子代理准备或物化前先检查父级委托约束，禁止违反 allow_descendants、max_cumulative_children=0 或递归深度。
# 函数用途: 前置拦截违反后代策略的派发请求，以 SUBAGENT_DESCENDANTS_FORBIDDEN 整批拒绝。
def _check_descendant_forbidden(agent: object, *, tool_name: str = "create_subagents") -> ToolHandlerOutcome | None:
    from .orchestration.delegation_constraints import extract_delegation_constraints

    constraints = extract_delegation_constraints(None, agent=agent)
    if constraints is not None:
        # 该字段是父交给本代理的剩余代数，创建时已逐代递减；不能再扣绝对树深度。
        depth_exceeded = constraints.max_descendant_depth == 0
        if (
            not constraints.allow_descendants
            or constraints.max_cumulative_children == 0
            or depth_exceeded
            or "spawn_children" in constraints.prohibited_actions
        ):
            reasons = []
            if not constraints.allow_descendants:
                reasons.append("allow_descendants=false")
            if constraints.max_cumulative_children == 0:
                reasons.append("max_cumulative_children=0")
            if depth_exceeded:
                reasons.append("max_descendant_depth=0 (remaining generations exhausted)")
            if "spawn_children" in constraints.prohibited_actions:
                reasons.append("prohibited_actions contains spawn_children")
            payload = {
                "ok": False,
                "error_code": "SUBAGENT_DESCENDANTS_FORBIDDEN",
                "error": "当前代理禁止创建后代：" + "; ".join(reasons) + "；本批没有创建任何子代理。",
                "reasons": reasons,
                "constraints": {
                    "allow_descendants": constraints.allow_descendants,
                    "max_cumulative_children": constraints.max_cumulative_children,
                    "remaining_descendant_depth": constraints.max_descendant_depth,
                },
                "effect_outcome": "not_started",
                "how_to_fix": "在当前代理内完成任务；不得重试同一派工或自行扩大原委托约束。若需要额外层级，请由有权父级按原合同重新派工。",
            }
            return ToolHandlerOutcome(
                tool_name,
                False,
                json.dumps(payload, ensure_ascii=False, indent=2),
                error_code="SUBAGENT_DESCENDANTS_FORBIDDEN",
                effect_outcome="not_started",
            )
    return None


# LLM: 原 manager 锁只覆盖准备/物化，Jev 锁外；typed pending 绑定原 prepared run，schedule_child_runs 仍唯一创建，不更换模型。
# 函数用途: 在当前子代理名下创建下一层，只为新孩子保存经重新核验的待验证建议。
def execute_child_creation(
    agent: object,
    params: dict[str, object],
    *,
    tool_name: str = "create_subagents",
) -> ToolHandlerOutcome:
    descendant_check = _check_descendant_forbidden(agent, tool_name=tool_name)
    if descendant_check is not None:
        return descendant_check
    params = _schedule_tool_params(params)
    from ..subagents.services.persistence.owner_capacity import (
        bind_owner_reservation,
        owner_reservation_held,
        release_owner_reservation,
    )
    from .orchestration_tools import (
        _owner_reservation_lost_result,
        _pinned_creation_generation,
        _prepared_is_stale,
    )

    caps = owner_capacity_caps(agent)
    reservation = None
    try:
        with _pinned_creation_generation(agent) as generation:
            prepared = _prepare_child_creation(agent, params, tool_name=tool_name)
            if isinstance(prepared, ToolHandlerOutcome):
                return prepared
            decision = prepare_subagent_model_decision(agent, params, lambda: _decision_children(agent, params, prepared))
            outcome = decide_subagent_models(agent, decision) if decision is not None else None
            if caps and prepared.apply:
                _decision_children(agent, params, prepared)
                run_ids = [run.run_id for run in prepared.prepared_runs if run is not None]
                reservation = reserve_owner_creation_capacity(agent, caps, len(run_ids), run_ids)
                if isinstance(reservation, ToolHandlerOutcome):
                    return reservation
            manager = agent.subagents
            root = _nested_publication_root(manager, prepared)
            guard = manager.root_creation_guard(root) if root else _creation_guard(agent)
            with bind_owner_reservation(reservation), guard:
                raise_if_cancelled()
                if reservation is not None and not owner_reservation_held(reservation):
                    return _owner_reservation_lost_result()
                if _prepared_is_stale(agent, generation, decision):
                    current = _prepare_child_creation(agent, params, tool_name=tool_name)
                    if isinstance(current, ToolHandlerOutcome):
                        return current
                    prepared = replace(current, prepared_runs=prepared.prepared_runs)
                    if root and _nested_publication_root(manager, prepared) != root:
                        return _owner_reservation_lost_result()
                    if caps and prepared.apply:
                        _decision_children(agent, params, prepared)
                        if not {run.run_id for run in prepared.prepared_runs if run}.issubset(run_ids):
                            return _owner_reservation_lost_result()
                if decision is not None:
                    advice = apply_subagent_model_decision(agent, decision, outcome, _decision_children(agent, params, prepared))
                    for index, proposal in advice.items():
                        prepared.prepared_runs[index] = replace(prepared.prepared_runs[index], model_advice=proposal)
                if not root:
                    return _materialize_child_creation(agent, params, prepared, tool_name=tool_name)
                publication = _materialize_child_creation(
                    agent, params, prepared, tool_name=tool_name, release_before_start=True,
                )
            raise_if_cancelled()
            return publication() if callable(publication) else publication
    finally:
        release_owner_reservation(reservation, manager=getattr(agent, "subagents", None))



def _nested_publication_root(manager, prepared: HierarchyScheduleRequest) -> str:
    if not prepared.apply or not callable(getattr(manager, "root_creation_guard", None)):
        return ""
    parent = manager.load(prepared.parent_run_id)
    attributes = getattr(parent, "attributes", None) or {}
    root = attributes.get("conversation_task_id") if isinstance(attributes, dict) else None
    if isinstance(root, str) and root and parent.root_id == root:
        return root
    return ""

# LLM: 锁对象仍由 manager 唯一拥有，本函数不新建锁或持久状态；普通测试适配器允许没有该接口。
# 函数用途: 取得原递归创建事务边界，确保网络前后使用同一把锁。
def _creation_guard(agent: object):
    guard = getattr(getattr(agent, "subagents", None), "creation_guard", None)
    return guard() if callable(guard) else nullcontext()


# LLM: 重复准备复用原规格/容量/权限检查且不保存 child；网络后必须重新调用，不能沿用过期父级事实。
# 函数用途: 为一次递归创建准备全部规格和原调度请求。
def _prepare_child_creation(agent: object, params: dict, *, tool_name: str) -> HierarchyScheduleRequest | ToolHandlerOutcome:
    parent_run_id = current_subagent_run_id(agent)
    if not parent_run_id:
        return _schedule_error(
            "缺少当前 subagent runner 上下文；顶层派工请直接使用 create_subagents。",
            tool_name=tool_name,
            effect_outcome="not_started",
        )
    child_specs = _hierarchy_child_specs(agent, params, tool_name=tool_name)
    if isinstance(child_specs, ToolHandlerOutcome):
        return child_specs
    bulk_error = _bulk_schedule_error(agent, child_specs)
    if bulk_error:
        return _schedule_error(bulk_error, tool_name=tool_name, effect_outcome="not_started")
    capacity = checked_creation_capacity(agent)
    if isinstance(capacity, ToolHandlerOutcome):
        return capacity
    slots, limits = capacity
    new_count = len(child_specs)
    manager = getattr(agent, "subagents", None)
    if manager is not None and parent_run_id:
        try:
            parent = manager.load(parent_run_id)
            if parent is not None:
                reused_count = 0
                for index, spec in enumerate(child_specs):
                    canonical = scheduled_child_create_params(
                        manager, parent, spec, sibling_index=len(parent.child_ids) + 1 + index,
                    )
                    if find_reusable_scheduled_child(manager, canonical) is not None:
                        reused_count += 1
                new_count = len(child_specs) - reused_count
        except Exception:
            pass

    if limits.get("cumulative_cap") is not None:
        cum_cap = limits["cumulative_cap"]
        existing = limits.get("existing_cumulative", 0)
        if existing + new_count > cum_cap:
            return subagent_quota_result(len(child_specs), slots, limits)

    if new_count > slots:
        return subagent_quota_result(len(child_specs), slots, limits)
    target_error = _hierarchy_target_error(agent, child_specs)
    if target_error:
        return _schedule_error(target_error, tool_name=tool_name, effect_outcome="not_started")
    if read_scope_error := _child_input_read_scope_error(agent, params, child_specs, tool_name):
        return read_scope_error
    try:
        return _schedule_request(ScheduleRequestBuildParams(agent, parent_run_id, child_specs, params))
    except (IndexError, TypeError, ValueError) as exc:
        return _schedule_error(_schedule_validation_error_message(exc), tool_name=tool_name, effect_outcome="not_started")
    except PermissionError as exc:
        return ToolHandlerOutcome(
            tool_name,
            False,
            str(exc),
            error_code="TOOL_PERMISSION_DENIED",
            effect_outcome="not_started",
        )


# LLM: 与根创建同一预检；孙代理规范参数沿 _child_create_params 构造（与 _decision_children 同一算法），
#   显式输入读原始 children 字典。父记录或参数构造出错时交给随后的原校验报告，这里不拦截。
# 函数用途: 递归派工前拦下下一层子代理读不到的显式输入路径，整批不创建并提示父代理怎么修。
def _child_input_read_scope_error(
    agent: object,
    raw_params: dict,
    child_specs: list[HierarchyChildSpec],
    tool_name: str,
) -> ToolHandlerOutcome | None:
    raw = _json_list_param(raw_params.get("children"))
    try:
        parent = agent.subagents.load(current_subagent_run_id(agent))
        task_params = [
            _child_create_params(parent, spec, sibling_index=len(parent.child_ids) + 1 + index)
            for index, spec in enumerate(child_specs)
        ]
    except (FileNotFoundError, IndexError, TypeError, ValueError, PermissionError):
        return None
    if len(raw) != len(task_params):
        return None
    failure = input_read_scope_failure(agent, raw, task_params)
    if failure is None:
        return None
    return ToolHandlerOutcome(
        tool_name,
        False,
        json.dumps(failure, ensure_ascii=False, indent=2),
        error_code=INPUT_PATH_NOT_VISIBLE_ERROR_CODE,
        effect_outcome="not_started",
    )


# LLM: 复用原 scheduler 参数和持久查重；仅新项取得真实准备身份，网络后同对象重冻当前父权限，不能按目标文本猜身份或物化。
# 函数用途: 将递归建议绑定到原待提交孩子，复用项不新增身份或重选模型。
def _decision_children(agent: object, params: dict, prepared: HierarchyScheduleRequest) -> list[SubagentModelInput]:
    raw = _json_list_param(params.get("children"))
    parent = agent.subagents.load(prepared.parent_run_id)
    while len(prepared.prepared_runs) < len(prepared.child_specs):
        prepared.prepared_runs.append(None)
    result = []
    for index, (item, spec) in enumerate(zip(raw, prepared.child_specs, strict=True)):
        canonical = scheduled_child_create_params(agent.subagents, parent, spec,
                                                  sibling_index=len(parent.child_ids) + 1 + index)
        reused = find_reusable_scheduled_child(agent.subagents, canonical) is not None
        run = prepared.prepared_runs[index]
        if not reused:
            service = agent.subagents.base_service
            run = service.refreeze_run(params=canonical, prepared=run) if run else service.prepare_run(params=canonical)
        prepared.prepared_runs[index] = None if reused else run
        result.append(SubagentModelInput(item, spec, reused, run.task if run and not reused else canonical))
    return result


# LLM: 原递归保存出口持创建锁；包资格只给同一已授权准备对象，既有复用/调度判定及模型建议边界保持。
# 函数用途: 沿原层级调度器物化已校验的孩子并发布启动回执。
def _materialize_child_creation(agent: object, params: dict, prepared: HierarchyScheduleRequest, *,
                                tool_name: str, release_before_start=False):
    from ..capability.subagent_package_entries import (
        prepare_subagent_entry_initialization,
        subagent_entries_enabled,
    )

    try:
        if subagent_entries_enabled(agent):
            _decision_children(agent, params, prepared)
            prepared.prepared_runs[:] = [prepare_subagent_entry_initialization(agent, run) if run else None
                                         for run in prepared.prepared_runs]
        result = agent.subagents.hierarchy.schedule_child_runs(params=prepared)
    except (IndexError, TypeError, ValueError) as exc:
        return _schedule_error(
            _schedule_validation_error_message(exc),
            tool_name=tool_name,
        )
    except PermissionError as exc:
        return ToolHandlerOutcome(
            tool_name,
            False,
            str(exc),
            error_code="TOOL_PERMISSION_DENIED",
            effect_outcome="not_started",
        )
    _persist_scheduled_delegation_scopes(agent, result)
    if release_before_start:
        return lambda: _child_creation_response(agent, result, params, tool_name=tool_name)
    return _child_creation_response(agent, result, params, tool_name=tool_name)


def _child_creation_response(agent, result, params, *, tool_name: str) -> ToolHandlerOutcome:
    lifecycle = _schedule_lifecycle(agent, result, params)
    auto_start = _schedule_auto_start_payload(lifecycle.auto_start)
    state_payload = dispatch_state_contract_payload(agent)
    current_state = state_payload.get("current_turn_run_state", {})
    return ToolHandlerOutcome(
        tool_name,
        True,
        _schedule_payload_json(
            result,
            {
                "pending_start_run_ids": _pending_start_run_ids(result, auto_start),
                "auto_start": auto_start,
                "schedule_load_errors": lifecycle.load_errors,
                "conversation_bind_errors": lifecycle.conversation_bind_errors,
                **state_payload,
                "schedule_lifecycle": _start_lifecycle_payload(
                    result,
                    auto_start,
                    current_state,
                ),
            },
            tool_name=tool_name,
        ),
    )


# LLM: 将递归物化新创建的子代理约束同步落入 delegations.granted_scope_json 权威表。
# 函数用途: 在 schedule_child_runs 成功后更新 delegations 记录。
def _persist_scheduled_delegation_scopes(agent: object, result: HierarchyScheduleResult) -> None:
    manager = getattr(agent, "subagents", None)
    if manager is None or not result.created_run_ids:
        return
    repo = getattr(manager, "runtime_db", None)
    if repo is None:
        return
    for run_id in result.created_run_ids:
        try:
            task = manager.load(run_id)
            if task and isinstance(getattr(task, "attributes", None), dict):
                constraints_data = task.attributes.get("delegation_constraints")
                if constraints_data:
                    with repo._runtime_connection() as conn:
                        conn.execute(
                            """UPDATE delegations SET granted_scope_json = ?
                            WHERE child_agent_run_id = ?
                               OR child_agent_run_id IN (SELECT agent_run_id FROM agent_runs WHERE run_id = ?)""",
                            (json.dumps(constraints_data, ensure_ascii=False), run_id, run_id),
                        )
                        conn.commit()
        except Exception:
            pass


def _schedule_error(
    message: str,
    code: str = "TOOL_INVALID_ARGUMENTS",
    *,
    tool_name: str = "create_subagents",
    effect_outcome: str = "",
) -> ToolHandlerOutcome:
    if effect_outcome:
        return ToolHandlerOutcome(tool_name, False, message, error_code=code, effect_outcome=effect_outcome)
    return ToolHandlerOutcome(tool_name, False, message, error_code=code)


def _schedule_validation_error_message(exc: Exception) -> str:
    return (
        f"create_subagents 参数无效: {exc.__class__.__name__}。"
        "请检查 agent_name 是否带可识别后缀、children 是否为对象列表、"
        "role/goal/allowed_tools/output_files 是否放在每个 child 对象里。"
    )


def _schedule_tool_params(params: dict[str, object]) -> dict[str, object]:
    return dict(params)


# LLM: Recursive scheduling receives the same request-local cancellation check as ordinary tools;
# the hierarchy domain calls it only between durable children and never owns a second stop token.
# 函数用途: 构造递归派工请求，并把当前 TUI/IM 回合的停止安全点传给逐项调度器。
def _schedule_request(request: ScheduleRequestBuildParams) -> HierarchyScheduleRequest:
    return HierarchyScheduleRequest(
        parent_run_id=request.parent_run_id,
        child_specs=request.child_specs,
        apply=_schedule_apply_default(request.raw_params),
        requested_by=request.parent_run_id,
        max_children=_non_negative_int(request.raw_params.get("max_children"), default=0),
        max_depth=_schedule_max_depth(request.raw_params),
        interrupt_check=raise_if_cancelled,
    )


def _schedule_apply_default(params: dict[str, object]) -> bool:
    if "apply" in params:
        raise ValueError("create_subagents 不接受 apply；创建后会由系统自动启动。")
    if "dry_run" in params:
        return not _bool_param(params.get("dry_run"), default=True)
    return True


def _schedule_payload_json(
    result: HierarchyScheduleResult,
    state_payload: dict[str, object] | None = None,
    *,
    tool_name: str = "create_subagents",
) -> str:
    payload = {
        "parent_run_id": result.parent_run_id,
        "root_id": result.root_id,
        "dry_run": result.dry_run,
        "blocked": result.blocked,
        "reason": result.reason,
        "created_run_ids": result.created_run_ids,
        "reused_run_ids": result.reused_run_ids,
        "planned_count": result.planned_count,
        "items": [_schedule_item_payload(item) for item in result.items],
    }
    payload.update(state_payload or {})
    if result.quality_advice is not None:
        payload["quality_advice"] = quality_advice_payload(result.quality_advice)
    payload["typed_envelope"] = subagent_schedule_envelope_from_payload(
        payload,
        tool=tool_name,
    ).to_dict()
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _schedule_auto_start_payload(auto_start: dict[str, object] | None) -> dict[str, object]:
    if not isinstance(auto_start, dict):
        return {"status": "not_attempted"}
    allowed = {
        "status",
        "acceptance_status",
        "dispatch_mode",
        "run_ids",
        "deferred_run_ids",
        "started_run_ids",
        "failed_run_ids",
        "warnings",
    }
    payload = {key: auto_start[key] for key in allowed if key in auto_start}
    return payload or {"status": str(auto_start.get("status") or "unknown")}


# LLM: Public nested-create payloads expose only work still waiting for host start;
# internal dispatch candidates remain inside the hierarchy scheduler implementation.
# 函数用途: 计算真正尚未启动的子任务，避免把内部调度候选误展示成模型操作指令。
def _pending_start_run_ids(
    result: HierarchyScheduleResult,
    auto_start: dict[str, object],
) -> list[str]:
    deferred = string_list(auto_start.get("deferred_run_ids"), TOOL_TEXT_LIST_OPTIONS)
    if deferred:
        return deferred
    if str(auto_start.get("status") or "") in {"accepted", "not_needed"} or auto_start_accepted(auto_start):
        return []
    return list(result.dispatch_run_ids)


# LLM: Start receipt, observed RUNNING state, and terminal failure are separate
# facts. This projection never acts as a quality or delivery acceptance gate.
# 函数用途: 给孙代理创建结果补齐启动阶段事实，方便父代理看状态但不要求再次推动。
def _start_lifecycle_payload(
    result: HierarchyScheduleResult,
    auto_start: dict[str, object],
    current_state: object,
) -> dict[str, object]:
    state = current_state if isinstance(current_state, dict) else {}
    recorded = [*result.created_run_ids, *result.reused_run_ids]
    raw_status = str(auto_start.get("status") or "not_attempted")
    accepted = (
        string_list(auto_start.get("run_ids"), TOOL_TEXT_LIST_OPTIONS)
        if raw_status == "accepted" or auto_start_accepted(auto_start)
        else []
    )
    running = [
        run_id
        for run_id in string_list(state.get("running_run_ids"), TOOL_TEXT_LIST_OPTIONS)
        if run_id in recorded
    ]
    failed = list(
        dict.fromkeys(
            [
                *string_list(auto_start.get("failed_run_ids"), TOOL_TEXT_LIST_OPTIONS),
                *[
                    run_id
                    for run_id in string_list(state.get("blocked_run_ids"), TOOL_TEXT_LIST_OPTIONS)
                    if run_id in recorded
                ],
            ]
        )
    )
    if failed and accepted:
        start_status = "partially_started"
    elif failed:
        start_status = "failed"
    elif accepted:
        start_status = "accepted"
    elif raw_status == "deferred":
        start_status = "deferred"
    else:
        start_status = "not_started"
    return {
        "requested_count": len(recorded),
        "recorded_run_ids": recorded,
        "start_accepted_run_ids": accepted,
        "running_run_ids": running,
        "failed_run_ids": failed,
        "start_status": start_status,
        "counts": {
            "recorded": len(recorded),
            "start_accepted": len(accepted),
            "running": len(running),
            "failed": len(failed),
        },
        "authority": {
            "recorded": "subagent_store",
            "start_accepted": "background_start_receipt",
            "running": "task_state_machine",
        },
    }


def _schedule_lifecycle(agent: object, result: HierarchyScheduleResult, params: dict[str, object]):
    if result.dry_run or result.blocked:
        tasks, load_errors = _load_schedule_dispatch_tasks(agent, [*result.created_run_ids, *result.reused_run_ids])
        lifecycle = publish_created_subagents(
            CreatedSubagentLifecycleRequest(agent, tasks, {**params, "defer_start": True})
        )
        return ScheduleLifecyclePayload(
            auto_start=lifecycle.auto_start,
            load_errors=load_errors,
            conversation_bind_errors=lifecycle.conversation_bind_errors,
        )
    tasks, load_errors = _load_schedule_dispatch_tasks(agent, result.dispatch_run_ids)
    lifecycle = publish_created_subagents(CreatedSubagentLifecycleRequest(agent, tasks, params))
    return ScheduleLifecyclePayload(
        auto_start=lifecycle.auto_start,
        load_errors=load_errors,
        conversation_bind_errors=lifecycle.conversation_bind_errors,
    )


def _load_schedule_dispatch_tasks(agent: object, run_ids: list[str]) -> tuple[list[object], list[dict[str, object]]]:
    manager = getattr(agent, "subagents", None)
    tasks: list[object] = []
    load_errors: list[dict[str, object]] = []
    for run_id in run_ids:
        try:
            task = manager.load(run_id)
        except Exception as exc:
            load_errors.append({
                "run_id": str(run_id or ""),
                **runtime_error_report(exc, context="create_subagents.nested_load"),
            })
            continue
        if getattr(task, "id", "") == run_id:
            tasks.append(task)
    return tasks, load_errors


def _schedule_item_payload(item) -> dict[str, object]:
    return {
        "run_id": item.run_id,
        "parent_id": item.parent_id,
        "root_id": item.root_id,
        "depth": item.depth,
        "role": item.role,
        "agent_name": item.agent_name,
        "goal": item.goal,
        "created": item.created,
        "reason": item.reason,
    }


def _hierarchy_child_specs(
    agent: object,
    params: dict[str, object],
    *,
    tool_name: str,
) -> list[HierarchyChildSpec] | ToolHandlerOutcome:
    if "child_specs" in params:
        return _schedule_error(
            "子代理创建只接受 children；请移除 child_specs。",
            tool_name=tool_name,
            effect_outcome="not_started",
        )
    raw_children = params.get("children")
    if raw_children is None:
        return []
    children = _json_list_param(raw_children)
    if not children:
        return []
    specs: list[HierarchyChildSpec] = []
    for raw in children:
        spec = _hierarchy_child_spec(agent, raw, tool_name=tool_name)
        if isinstance(spec, ToolHandlerOutcome):
            return spec
        specs.append(spec)
    return specs


# LLM: Descendants must read the same canonical per-call limit as root creation;
# 0 keeps the repository-wide numeric convention of unlimited.
# 函数用途: 拦住单次递归创建过多下级，避免子代理绕过根代理的并发资源边界。
def _bulk_schedule_error(agent: object, child_specs: list[HierarchyChildSpec]) -> str:
    try:
        limit = max(
            0,
            int(
                getattr(
                    getattr(agent, "config", None),
                    "subagent_hierarchy_max_children_per_tool_call",
                    0,
                )
                or 0
            ),
        )
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return ""
    if len(child_specs) <= limit:
        return ""
    return (
        f"create_subagents 单次最多创建 {limit} 个下一层任务；"
        "请拆成多次调用，并保持每个 goal 短小完整。"
    )


# LLM: 递归规格沿原路径/模型校验；命名来源只能取未补默认值的原参数，供原显式幂等合同复用，不能从名字猜。
# 函数用途: 构造孙代理规格并记录名称是否用户明确填写；无效模型仍在整个批次落盘前报错。
def _hierarchy_child_spec(
    agent: object,
    raw: object,
    *,
    tool_name: str,
) -> HierarchyChildSpec | ToolHandlerOutcome:
    if not isinstance(raw, dict):
        return _schedule_error("children 每一项必须是对象。", tool_name=tool_name, effect_outcome="not_started")
    raw = normalize_create_output_params(raw, agent)
    goal = str(raw.get("goal") or "").strip()
    if not goal:
        return _schedule_error("children 每一项必须包含 goal。", tool_name=tool_name, effect_outcome="not_started")
    try:
        attrs = create_task_attributes(raw, agent)
    except (ModelProfileError, SubagentInputMediaError) as exc:
        code = "" if type(exc) is ModelProfileError else str(getattr(exc, "error_code", "") or "")
        return ToolHandlerOutcome(
            tool_name, False, str(exc),
            error_code=code or "TOOL_INVALID_ARGUMENTS", effect_outcome="not_started",
        )
    attrs["host_agent_name_origin.v1"] = {"explicit": bool(str(raw.get("agent_name") or "").strip())}
    return HierarchyChildSpec(
        goal=goal,
        description=str(raw.get("description") or "").strip()[:240],
        agent_name=str(raw.get("agent_name") or raw.get("role") or "worker").strip(),
        role=str(raw.get("role") or "worker").strip(),
        thought=str(raw.get("thought") or "").strip(),
        plan=string_list(raw.get("plan"), TOOL_TEXT_LIST_OPTIONS),
        allowed_skills=string_list(raw.get("allowed_skills"), TOOL_TEXT_LIST_OPTIONS),
        allowed_tools=string_list(raw.get("allowed_tools"), TOOL_TEXT_LIST_OPTIONS),
        acceptance_checks=[],
        extra_write_roots=resolved_extra_write_roots(agent, raw, goal),
        context_manifest=create_context_manifest(raw),
        context_packs=create_context_packs(raw),
        attributes=attrs,
    )


def _json_list_param(value: object) -> list[object]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _hierarchy_target_error(agent, specs: list[HierarchyChildSpec]) -> str:
    for spec in specs:
        target_error = external_write_target_error(
            ExternalWriteTargetRequest(
                agent=agent,
                allowed_tools=spec.allowed_tools,
                params={**spec.attributes, "extra_write_roots": list(spec.extra_write_roots)},
            )
        )
        if target_error:
            return target_error
    return ""


def _schedule_max_depth(params: dict[str, object]) -> int:
    return _non_negative_int(params.get("max_depth"), default=0)
