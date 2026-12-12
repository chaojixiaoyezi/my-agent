"""代理树的模型只读视图，与界面共用事实源但不暴露内部恢复路径。"""

# LLM: 这里只投影已经通过 owner/subtree 裁决的快照；稳定摘要只供软观察，不重新查树、改状态或推断完成。
# 模块用途: 把界面快照变成模型状态和产物引用，并区分实际进展与计时变化；完整正文仍交统一归档保存。

from __future__ import annotations

import hashlib
import json
import time

from ...subagents.models import TaskStatus
from ..orchestration.progress_watch import ProgressReadContext, classify_nodes

# recent_tool_failure 是节点投影时从权威事件流现算的最近工具失败段，让父级分清"被拦下"与"在思考"。
# replaced_by 是已被接替的结构化关系（接替者与 superseded/taken_over），让父级不再使用被取代的旧结果。
_NODE_FIELDS = (
    "run_id", "parent_run_id", "root_run_id", "agent_name", "role", "status", "replaced_by",
    "failure_type", "current_tool", "updated_at", "seconds_since_progress",
    "not_done_reason", "goal_digest", "last_progress_summary", "blockers",
    "recent_tool_failure", "model", "reasoning_effort",
)
# 实时视图单条消息的最大字符数，超长截断以控制渲染开销。
_LIVE_CHARS = 12000


# LLM: 消费同一次授权快照和结果视图；当前 runner 由 scope_resolution 精确识别，不含自身查询、心跳或耗时。
# 函数用途: 为代理状态查询提供稳定进展指纹；真实工具进展、结果、增删节点及状态变化才重置成功重复提醒。
def agent_tree_progress_observation(snapshot: dict[str, object], payload: dict[str, object]) -> dict[str, object]:
    results = {row.get("run_id"): row for row in _rows(payload.get("nodes"))}
    resolution = _pick(snapshot.get("scope_resolution"), ("source", "effective"))
    caller = _pick(resolution.get("effective"), ("run_id",)).get("run_id") if resolution.get("source") == "current_runner_context" else None
    nodes = []
    for node in _rows(snapshot.get("nodes")):
        if caller and node.get("run_id") == caller:
            continue
        stable = _pick(node, (
            "run_id", "parent_run_id", "root_run_id", "status", "failure_type",
            "current_tool", "last_progress_at", "findings_recorded", "child_ids",
        ))
        stable.update(_pick(results.get(node.get("run_id")), ("readiness", "read_order")))
        nodes.append(stable)
    nodes.sort(key=lambda row: str(row.get("run_id") or ""))
    stable_tree = {**_pick(payload, ("root_id", "scope", "scope_resolution")), "nodes": nodes}
    active = {TaskStatus.PLANNING.value, TaskStatus.PENDING.value, TaskStatus.RUNNING.value}
    return {
        "sha256": hashlib.sha256(_json(stable_tree).encode("utf-8")).hexdigest(),
        "pending": any(node.get("status") in active for node in nodes),
    }


# LLM: 输入必须是 agent_tree_status_payload 的已授权结果；UI/source/recovery refs 不属于读取合同。
# 函数用途: 为模型生成紧凑快照，保留每个代理身份、状态、阻塞原因和实际可读产物，不写任何文件。
def agent_tree_model_payload(snapshot: dict[str, object], *,
                             progress_context: ProgressReadContext | None = None) -> dict[str, object]:
    results = {
        row["run_id"]: row for row in _rows(snapshot.get("child_result_index"))
        if row.get("run_id")
    }
    main = snapshot.get("main")
    advice = snapshot.get("coordination_advice")
    return {
        "schema_version": "agent_tree_model_status.v1",
        "effect": "read_only",
        "scope": snapshot.get("scope"),
        "root_id": snapshot.get("root_id"),
        "main": _pick(main, ("run_id", "status", "current_tool")),
        "nodes": _model_nodes(_rows(snapshot.get("nodes")), results, progress_context),
        "scope_resolution": snapshot.get("scope_resolution", {}),
        "scope_warnings": snapshot.get("scope_warnings", []),
        "warnings": snapshot.get("warnings", []),
        "policy": {"read_only": True, "does_not_dispatch": True, "does_not_clear_pending_work": True},
        "guidance": advice.get("next_step_zh", "") if isinstance(advice, dict) else "",
        "read_policy": "read_order 是文件读取引用；空列表表示本快照尚无可读结果，不等于失败。不要猜内部状态路径。",
    }


# LLM: 完整正文不变；长树先覆盖更多节点，每节点只留首条完整引用并准确计遗漏，余项沿统一归档恢复。
# 函数用途: 生成有界JSON状态摘要，防止前部节点贪占引用预算而吞掉后续状态或切坏路径。
def agent_tree_model_preview(payload: dict[str, object]) -> str:
    full = _json(payload)
    if len(full) <= _LIVE_CHARS:
        return full
    nodes = _rows(payload.get("nodes"))
    preview = {**payload, "nodes": [], "details_omitted": True, "total_nodes": len(nodes)}
    preview["details_read_policy"] = "完整节点及产物引用请使用本次工具的 read_artifact_hint；不要拼接归档路径。"
    if "lesson_report" in preview and len(_json(preview)) > _LIVE_CHARS:
        preview.pop("lesson_report")
        preview["lesson_report_omitted"] = True
    selected: list[dict[str, object]] = []
    for node in nodes:
        row = _pick(node, ("run_id", "parent_run_id", "role", "status", "replaced_by", "failure_type", "current_tool",
                           "readiness", "recent_tool_failure", "model", "reasoning_effort"))
        row["last_progress_summary"] = str(node.get("last_progress_summary") or "")[:160]
        # 预览只留进展分类的状态与原因码，完整来源仍在本次工具的完整结果里。
        row["progress"] = _pick(node.get("progress"), ("state", "reason"))
        refs = node.get("read_order")
        refs = [item for item in refs if isinstance(item, str) and item] if isinstance(refs, list) else []
        kept_refs = refs[:1]
        row["read_order"] = kept_refs
        row["omitted_read_refs"] = max(0, len(refs) - len(kept_refs))
        candidate = {**preview, "nodes": [*selected, row], "omitted_nodes": len(nodes) - len(selected) - 1}
        if len(_json(candidate)) > _LIVE_CHARS:
            break
        selected.append(row)
    preview["nodes"] = selected
    preview["omitted_nodes"] = len(nodes) - len(selected)
    return _json(preview)


# LLM: ORCH-03：每个节点在原白名单字段之外附上只读 progress 分类（progress_watch.v1），同一次快照共用一个观察时间；
#   分类不进 agent_tree_progress_observation 的稳定指纹，单纯时间流逝不会重置重复提醒。list_agents 传入冻结的
#   ProgressReadContext（配置上限、必需来源、git 关联）；没传的旧调用沿纯投影，覆盖标 partial。
# 函数用途: 生成模型节点列表并附上进展分类。
def _model_nodes(nodes: list[dict[str, object]], results: dict[object, dict[str, object]],
                 context: ProgressReadContext | None = None) -> list[dict[str, object]]:
    progress = classify_nodes(nodes, now=time.time(), context=context)
    rows = []
    for node, classified in zip(nodes, progress, strict=True):
        row = _model_node(node, results.get(node.get("run_id"), {}))
        row["progress"] = classified
        rows.append(row)
    return rows


# LLM: 只读取白名单状态字段及规范 result index，不把 recovery summary/checkpoint 当成交付结果。
# 函数用途: 生成一个代理的模型状态行，去掉重复分层字段和界面私有文件路径。
def _model_node(node: dict[str, object], result: dict[str, object]) -> dict[str, object]:
    row = _pick(node, _NODE_FIELDS)
    row["readiness"] = result.get("readiness", "not_ready")
    row["read_order"] = list(result.get("read_order") or [])
    return row


# LLM: 不规范化状态别名、不裁剪身份或路径；仅删除没有信息的空值。
# 函数用途: 复制当前视图需要的字段，保持原始结构化事实。
def _pick(value: object, fields: tuple[str, ...]) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in fields if key in value and value[key] not in (None, "", [], {})}


# LLM: 仅接受快照中的字典数组，不从正文推导或补建代理节点。
# 函数用途: 安全遍历已有节点或索引行。
def _rows(value: object) -> list[dict[str, object]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


# LLM: 模型视图与归档使用同一 JSON 编码，保持引用原文且不引入展示缩写。
# 函数用途: 将结构化快照编码成紧凑中文 JSON。
def _json(value: dict[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
