# LLM: 创建回执读canonical状态；解析独立items时尊重宿主关闭goal提示及Audit来源隔离，不从目标文字增加精确读取范围。
# 模块用途: 组装子代理派工条目和父级回执，不替父级决定分工或等待时机。

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ...action_protocol import subagent_schedule_envelope_from_payload
from ...common.value_parsing import TOOL_TEXT_LIST_OPTIONS, string_list
from ...contracts.idempotency import idempotency_key, operation_id
from ...model_visible_refs import current_model_ref, current_model_ref_list, current_model_text
from ...subagents.context_bundle_refs import execution_cwd
from ...subagents.role_templates import role_template_snapshot_for_task
from ..runner.ref_fields import (
    EXPLICIT_INPUT_REFS_KEY,
    _file_refs_from_value,
    _normalize_file_ref,
    params_explicit_input_refs,
    params_output_refs,
)
from .child_result_index import child_result_index
from .coordinator_policy import coordinator_parent_execution_scope
from .create_constraints import created_tasks, dispatchable_tasks, reused_tasks
from .dispatch.start_receipt import auto_start_accepted
from .dispatch.state_contract import dispatch_state_contract_payload
from .finding_relation import finding_investigation_payload


@dataclass(frozen=True)
class CreateSubagentsPayloadInput:
    agent: object
    resolutions: list
    allowed_tools: object
    request_params: dict[str, object]
    auto_start: dict[str, object] | None = None
    replacement_records: list[dict[str, object]] | None = None
    conversation_bind_errors: list[dict[str, object]] | None = None


# LLM: 发布可能触发取消或 runner 更新，状态须读取原任务最新记录；只能陈述已记录、已启动和待事件的结构化事实，不得附带模型
# 查询/推进工具调用，否则 provider 会把回执当下一条操作指令反复轮询。
# 函数用途: 汇总一批创建或复用的子代理，并生成父级可读的启动回执。
def create_subagents_payload(request: CreateSubagentsPayloadInput) -> dict[str, object]:
    agent = request.agent
    resolutions = request.resolutions
    auto_start = request.auto_start
    request_params = request.request_params
    tasks = [agent.subagents.load(item.task.id) for item in resolutions]
    created = created_tasks(resolutions)
    reused = reused_tasks(resolutions)
    dispatchable = dispatchable_tasks(tasks)
    pending_start = _pending_start_tasks(dispatchable, request_params, auto_start)
    result_index = child_result_index(agent, tasks)
    payload: dict[str, object] = {
        "created": len(created),
        "created_run_ids": [task.id for task in created],
        "reused_run_ids": [task.id for task in reused],
        "pending_start_run_ids": [task.id for task in pending_start],
        "auto_start": _auto_start_payload(auto_start),
        "next_action": _next_action(dispatchable, request_params, auto_start),
        "allowed_tools": request.allowed_tools or "automatic",
        "operation_contract": _operation_contract(request_params, created, reused, pending_start),
        "replacement_records": request.replacement_records or [],
        "conversation_bind_errors": request.conversation_bind_errors or [],
        "scheduling_advice": _scheduling_advice(tasks, request_params, auto_start),
        "child_result_index": result_index,
        "child_output_read_order": _child_output_read_order(result_index),
        "parent_execution_scope": coordinator_parent_execution_scope(),
        "tasks": [_task_payload(task) for task in tasks],
    }
    payload.update(dispatch_state_contract_payload(agent))
    payload["schedule_lifecycle"] = _schedule_lifecycle_payload(
        tasks,
        auto_start,
        payload.get("current_turn_run_state"),
    )
    investigations = finding_investigation_payload(
        tasks,
        payload["schedule_lifecycle"],
    )
    if investigations:
        payload["finding_investigations"] = investigations
    payload["typed_envelope"] = subagent_schedule_envelope_from_payload(payload, tool="create_subagents").to_dict()
    return payload


def _auto_start_payload(auto_start: dict[str, object] | None) -> dict[str, object]:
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
        # blocked/failed/延期时的确切生命周期闸门原因，模型据此决定等待、重派或停止。
        "reason",
        "reason_code",
        "error_code",
        "deferred_reason",
        "skipped_run_ids",
        "conversation_gate",
        "error",
    }
    payload = {key: auto_start[key] for key in allowed if key in auto_start}
    if auto_start_accepted(auto_start):
        payload["start_status"] = "accepted"
    return payload or {"status": str(auto_start.get("status") or "unknown")}


def _schedule_lifecycle_payload(
    tasks: list[object],
    auto_start: dict[str, object] | None,
    current_state: object,
) -> dict[str, object]:
    """区分任务记录、调度接收与 runner 运行，禁止用一个 started 混称三层事实。"""
    state = current_state if isinstance(current_state, dict) else {}
    task_ids = [_task_text(task, "id") for task in tasks if _task_text(task, "id")]
    raw_status = str((auto_start or {}).get("status") or "not_attempted")
    accepted = (
        _string_items((auto_start or {}).get("run_ids"))
        if raw_status == "accepted" or auto_start_accepted(auto_start)
        else []
    )
    running = [
        run_id
        for run_id in _string_items(state.get("running_run_ids"))
        if run_id in task_ids
    ]
    failed = list(
        dict.fromkeys(
            [
                *_string_items((auto_start or {}).get("failed_run_ids")),
                *_string_items(state.get("blocked_run_ids")),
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
        "requested_count": len(task_ids),
        "recorded_run_ids": task_ids,
        "start_accepted_run_ids": accepted,
        "running_run_ids": running,
        "failed_run_ids": failed,
        "start_status": start_status,
        "counts": {
            "recorded": len(task_ids),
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


# LLM: 部分启动回执按显式 started_run_ids 排除已接纳项；不得把同批失败投影到仍在运行的复用孩子。
# 函数用途: 列出尚未接纳启动的孩子，支持新任务与重复投递混合批次。
def _pending_start_tasks(
    tasks: list,
    request_params: dict[str, object],
    auto_start: dict[str, object] | None,
) -> list:
    if bool(request_params.get("defer_start")):
        return tasks
    deferred = set(_string_items((auto_start or {}).get("deferred_run_ids")))
    if deferred:
        return [task for task in tasks if _task_text(task, "id") in deferred]
    if auto_start_accepted(auto_start) or (auto_start or {}).get("status") == "not_needed":
        return []
    started = set(_string_items((auto_start or {}).get("started_run_ids")))
    return [task for task in tasks if _task_text(task, "id") not in started]


def _operation_contract(
    request_params: dict[str, object],
    created: list,
    reused: list,
    pending_start: list,
) -> dict[str, object]:
    payload = {"params": request_params}
    return {
        "contract": "idempotency.v1",
        "operation": "create_subagents",
        "idempotency_key": idempotency_key("create_subagents", payload),
        "operation_id": operation_id("create_subagents", payload),
        "created_run_ids": [task.id for task in created],
        "reused_run_ids": [task.id for task in reused],
        "pending_start_run_ids": [task.id for task in pending_start],
    }


# LLM: 回执只报告异步启动与事件交付，不强迫结束当前回合或轮询；延迟创建仍读显式状态。
# 函数用途: 让父级继续不冲突的工作，需要孩子结果时才自然让出等待。
def _next_action(
    tasks,
    request_params: dict[str, object],
    auto_start: dict[str, object] | None = None,
) -> dict[str, object]:
    run_ids = [task.id for task in tasks]
    if not run_ids:
        return {
            "action": "report_creation_state",
            "run_ids": [],
            "reason": "create_subagents 没有可启动的新 run；按本回执事实处理即可。",
        }
    if bool(request_params.get("defer_start")):
        return {
            "action": "await_dependency_event",
            "run_ids": run_ids,
            "reason": "这是底层显式延迟创建；运行时会在依赖满足后自动恢复，不需要模型推进。",
        }
    deferred = _string_items((auto_start or {}).get("deferred_run_ids"))
    if deferred:
        return {
            "action": "await_lifecycle_event",
            "run_ids": run_ids,
            "reason": "部分子代理已自动启动；底层显式延迟的 run 会留在 pending_start_run_ids，等依赖满足后由系统启动。",
        }
    if auto_start_accepted(auto_start):
        started_text = (
            "本批子代理已被后台接纳，正在受管队列里排队，空出工位后按顺序自动开跑，不需要重新派发。"
            if (auto_start or {}).get("status") == "queued"
            else "本批子代理已在后台运行。"
        )
        return {
            "action": "continue_independent_work",
            "run_ids": run_ids,
            "immediate_control_tools": ["send_guidance", "cancel_subagents"],
            "reason": (
                f"{started_text}你可以继续自己的独立工作、使用已完成结果或给直属孩子追加要求。"
                "需要的结果尚未到达且没有其他有用工作时，再自然结束本轮等待事件。"
                "孩子的结果或异常会交给直接父级，不必等全部兄弟完成；不要反复轮询或重复它们的工作。"
            ),
        }
    return {
        "action": "await_lifecycle_event",
        "run_ids": run_ids,
        "reason": "自动启动未完成；底层恢复器会处理可恢复故障，模型只需等生命周期事件或向用户说明真实阻塞。",
    }


# LLM: task_root 保留为内部运行定位符；普通相对文件只相对于同一宿主 execution_cwd。
# 函数用途: 明确告诉父级孩子实际在哪工作，避免拿内部目录拼业务文件路径。
def _task_payload(task: object) -> dict[str, object]:
    attrs = _task_attributes(task)
    refusals = attrs.pop("delegation_path_refusals", None)
    payload = {
        "id": _task_text(task, "id"),
        "goal": current_model_text(_task_text(task, "goal")),
        "status": _task_text(task, "status"),
        "task_root": current_model_ref(_task_text(task, "task_workspace_dir")),
        "task_root_role": "internal_run_state",
        "execution_cwd": execution_cwd(task),
        "attributes": attrs,
    }
    if source := _task_text(task, "initiating_request_id"):
        payload.update(
            initiating_request_id=source,
            root_run_id=_task_text(task, "root_id") or _task_text(task, "id"),
            parent_run_id=_task_text(task, "parent_id"),
            attempt_id=_task_text(task, "runner_active_attempt_id"),
        )
    scope = getattr(task, "delegable_scope_record", None)
    if isinstance(scope, dict):
        payload["grant_revision"] = scope.get("permission_version", "")
    if isinstance(refusals, list) and isinstance(scope, dict):
        payload["delegation_path_refusals"] = [
            {**row, "staging_location": current_model_ref(_task_text(task, "output_dir")),
             "staging_ref": current_model_ref(str(Path(task.output_dir) / row.get("expected_relative_location", "")))}
            for row in refusals if isinstance(row, dict)
        ]
    return payload


def _child_output_read_order(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for row in rows:
        result.append(
            {
                "run_id": str(row.get("run_id") or ""),
                "agent_name": str(row.get("agent_name") or ""),
                "role": str(row.get("role") or ""),
                "status": str(row.get("status") or ""),
                "expected_outputs": list(row.get("expected_outputs") or []),
                "read_order": list(row.get("read_order") or []),
            }
        )
    return result


def _task_text(task: object, field: str) -> str:
    value = getattr(task, field, "")
    return value if isinstance(value, str) else ""


def _task_attributes(task: object) -> dict[str, object]:
    attrs = getattr(task, "attributes", {}) or {}
    if not isinstance(attrs, dict):
        return {}
    return {
        str(key): projected
        for key, value in attrs.items()
        if (projected := _task_attribute_value(str(key), value)) not in ("", [], None)
    }


def _task_attribute_value(key: str, value: object) -> object:
    ref_keys = {"input_refs", "output_refs", "output_files", "artifact_refs", "required_read_paths"}
    if key in ref_keys:
        return current_model_ref_list(value)
    if isinstance(value, str):
        return current_model_text(value)
    return value


# LLM: Quality-role ordering is advisory only; never expose hidden defer controls to the model.
# 函数用途: 提醒父代理等前置产物出现后再创建依赖型下级，不替模型设置启动门。
def _scheduling_advice(tasks: list, request_params: dict[str, object], auto_start: dict[str, object] | None) -> list[dict[str, object]]:
    del request_params
    advice: list[dict[str, object]] = []
    quality_tasks = [task for task in tasks if _is_dependent_quality_role(task) and _task_text(task, "id")]
    deferred = set(_string_items((auto_start or {}).get("deferred_run_ids")))
    early = [task for task in quality_tasks if _task_text(task, "id") not in deferred]
    if early:
        advice.append(
            {
                "code": "dependent_quality_task_started_early",
                "run_ids": [_task_text(task, "id") for task in early],
                "message": "测试、找错、验收、汇总这类任务通常依赖前置产物；如果产物还没出来，应等前置产物 refs 出现后再创建这些 child。",
            }
        )
    return advice


def _is_dependent_quality_role(task: object) -> bool:
    snapshot = role_template_snapshot_for_task(task)
    return bool(snapshot.get("depends_on_outputs"))


def _string_items(value: object) -> list[str]:
    if not isinstance(value, list | tuple | set):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


_SHARED_DIRECTIVE_ROLES = frozenset(
    {
        "primary_directive",
        "directive",
        "instruction",
        "brief",
    }
)


@dataclass(frozen=True)
class CreateSubagentItem:
    goal: str
    params: dict[str, object]


# LLM: 接替来源只读规范items；无效整批请求返回空列表项，不回退旧顶层默认值；不创建、不落账。
# 函数用途: 列出每个待建子代理的有效 replacement_for_run_ids，供运行时一次性编排守卫与创建边界用同一口径判断。
def effective_replacement_ids_per_child(params: dict[str, object]) -> list[list[str]]:
    from .replacements import replacement_source_ids

    items = create_items_from_params(params)
    if isinstance(items, str):
        return [[]]
    views = [item.params for item in items] or [params]
    return [replacement_source_ids(view.get("replacement_for_run_ids")) for view in views]


# LLM: 业务只消费非空canonical items；宿主控制字段不广播，v1兼容已在版本边界完成。
# 函数用途: 整批解析独立派工项，不再猜单项模式或解析JSON字符串。
def create_items_from_params(params: dict[str, object]) -> list[CreateSubagentItem] | str:
    protocol_error = _batch_protocol_error(params)
    if protocol_error:
        return protocol_error
    raw_items = params.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return "create_subagents 必须提供非空items；一项也用items数组，每项自带非空goal。"
    model_fields = {"goal", "role", "model", "effort", "allowed_tools", "allowed_skills", "covers", "description", "plan", "input_refs", "output_files", "artifact_refs", "persistent_goal", "agent_name", "tool_preset", "replacement_for_run_ids", "related_finding_id", "long_running", "service_window_seconds", "audit_source_id", "input_media_refs"}
    if set(params) & model_fields:
        return "派工字段必须放在各自items内；整批说明只接受batch_summary，不广播顶层默认值。"
    items = raw_items
    parsed: list[CreateSubagentItem] = []
    # index 用 0 基下标:错误文案里 items[N] 是方括号数组写法,模型按 JSON 下标理解;
    # 旧的 1 基编号(items[2]=第2个)会让模型自纠时改错对象(真机空 goal 自纠场景)。
    for index, raw in enumerate(items):
        item = _create_item(params, raw, index)
        if isinstance(item, str):
            return item
        parsed.append(item)
    return parsed


def _batch_protocol_error(params: dict[str, object]) -> str:
    if "tasks" in params:
        return "create_subagents 批量派工只接受 items；请把 tasks 改成 items。"
    for key in ("replaces_run_ids", "supersedes_run_ids"):
        if key in params:
            return f"create_subagents 接管关系只接受 replacement_for_run_ids；请移除 {key}。"
    raw_items = params.get("items")
    item_error = _item_protocol_error(raw_items)
    if item_error:
        return item_error
    return ""


def _item_protocol_error(raw_items: object) -> str:
    items = _json_list_param(raw_items) if raw_items is not None else []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        bad_key = _unsupported_replacement_key(item)
        if bad_key:
            return f"items[{index}] 接管关系只接受 replacement_for_run_ids；请移除 {bad_key}。"
    return ""


def _unsupported_replacement_key(params: dict[str, object]) -> str:
    for key in ("replaces_run_ids", "supersedes_run_ids"):
        if key in params:
            return key
    return ""


# LLM: canonical item已独立化；旧显式字段标记只取宿主迁移事实，不从展开后的字段重新推断递归意图。
# 函数用途: 校验一个独立派工项并保留原始item的显式工具声明事实。
def _create_item(
    base_params: dict[str, object],
    raw: object,
    index: int,
) -> CreateSubagentItem | str:
    if not isinstance(raw, dict):
        return f"items[{index}](第 {index + 1} 个)必须是 JSON 对象。整批未创建;修正后重发完整 items。"
    goal = str(raw.get("goal") or "").strip()
    if not goal:
        # 空/全空白 goal 整批拒绝:一个空壳子代理落地就会 Context Gate BLOCKED 变僵尸
        # (真机 0/22 根因#1)。文案给自纠指引,别让模型失败即放弃退回独自写。
        return (
            f"items[{index}](第 {index + 1} 个)缺少必填 goal——每个 item 必须自带非空 goal,"
            "说清这个子代理具体做什么、产出什么。整批未创建,一个也没派出;补上 goal 后重发完整 items。"
        )
    merged = _create_item_params(base_params, raw, goal)
    migration = base_params.get("__input_migration") or {}
    flags = (migration.get("create_projection") or {}).get("item_allowed_tools_explicit", [])
    if index < len(flags) and type(flags[index]) is bool:
        merged["_item_allowed_tools_explicit"] = flags[index]
    return CreateSubagentItem(goal=goal, params=merged)


# LLM: item已在输入边界独立化；显式字段来源来自宿主事实，输入路径在合并goal路径前冻结，不广播顶层字段。
# 函数用途: 生成一个批量 item 的完整派工参数，并保留调用方显式声明的输入路径供创建前预检。
def _create_item_params(
    base_params: dict[str, object],
    raw: dict[str, object],
    goal: str,
) -> dict[str, object]:
    merged = dict(raw)
    if merged.get("model") in (None, ""):
        merged.pop("model", None)
    merged["_item_allowed_tools_explicit"] = "allowed_tools" in raw
    merged["goal"] = goal
    # 并入 goal 文本扒出的路径之前先记下调用方显式声明的输入，创建前可见性预检只认这一份。
    merged[EXPLICIT_INPUT_REFS_KEY] = params_explicit_input_refs(merged)
    _merge_item_required_read_paths(merged, base_params, goal)
    return merged


# LLM: 顶层清单不广播；显式False或结构化Audit来源均禁止从goal抽路径，其余显式输入保持，纯参数合并无写入。
# 函数用途: 合并当前item的必读资料，不让兄弟来源文件从目标文字进入精确读边界。
def _merge_item_required_read_paths(
    merged: dict[str, object],
    base_params: dict[str, object],
    goal: str,
) -> None:
    refs = _merge_refs(
        [
            _shared_directive_pack_paths(base_params.get("context_packs")),
            string_list(merged.get("required_read_paths"), TOOL_TEXT_LIST_OPTIONS),
            _item_manifest_required_read_paths(merged.get("context_manifest")),
            (_existing_goal_file_refs(goal, output_refs=params_output_refs(merged))
             if merged.get("_include_goal_file_hints") is not False and not merged.get("audit_source_id") else []),
        ]
    )
    if refs:
        merged["required_read_paths"] = refs


def _item_manifest_required_read_paths(value: object) -> list[str]:
    if not isinstance(value, dict):
        return []
    return string_list(value.get("required_read_paths"), TOOL_TEXT_LIST_OPTIONS)


def _shared_directive_pack_paths(value: object) -> list[str]:
    packs = _context_pack_list(value)
    paths: list[str] = []
    for pack in packs:
        role = str(pack.get("role") or pack.get("kind") or "").strip().lower()
        if role not in _SHARED_DIRECTIVE_ROLES:
            continue
        paths.extend(string_list(pack.get("path") or pack.get("ref"), TOOL_TEXT_LIST_OPTIONS))
    return paths


def _existing_goal_file_refs(goal: str, *, output_refs: list[str]) -> list[str]:
    refs = []
    for ref in _file_refs_from_value(goal):
        normalized = _normalize_file_ref(ref)
        if not normalized or _ref_matches_any_output(normalized, output_refs):
            continue
        if _ref_exists_now(normalized):
            refs.append(normalized)
    return refs


def _context_pack_list(value: object) -> list[dict[str, object]]:
    if isinstance(value, dict):
        return [dict(value)]
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _merge_refs(groups: list[list[str]]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            _append_merged_ref(merged, seen, item)
    return merged


def _append_merged_ref(merged: list[str], seen: set[str], item: object) -> None:
    normalized = _normalize_file_ref(item)
    if not normalized or normalized in seen:
        return
    seen.add(normalized)
    merged.append(normalized)


def _ref_exists_now(ref: str) -> bool:
    path = Path(ref).expanduser()
    if path.is_absolute():
        return path.exists()
    return Path(ref).exists()


def _ref_matches_any_output(ref: str, output_refs: list[str]) -> bool:
    return any(_path_ref_matches(ref, output_ref) for output_ref in output_refs)


def _path_ref_matches(left: str, right: str) -> bool:
    left_text = str(left or "").strip().replace("\\", "/")
    right_text = str(right or "").strip().replace("\\", "/")
    if not left_text or not right_text:
        return False
    return (
        left_text == right_text
        or left_text.endswith("/" + right_text)
        or right_text.endswith("/" + left_text)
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
