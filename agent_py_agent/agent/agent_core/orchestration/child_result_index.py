# LLM: 交付索引只登记真实产物或已结束代理的实际报告；恢复摘要不属于父级文件读取合同。
# 模块用途: 从规范任务或代理树生成统一产物引用，不用内部恢复文件假装工作成果。

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from ... import path_access_policy as _pap
from ...common.nofollow_fs import read_bytes_beneath, regular_file_exists_beneath
from ...common.text_file_window import artifact_stats as _artifact_stats
from ...memory_archive import agent_run_workspace as _run_ws
from ...model_visible_refs import current_model_ref, current_model_ref_list
from ...runtime_errors import runtime_error_report
from ...subagents.context_bundle_contracts import declared_output_refs
from ...subagents.models import SUBAGENT_ENDED_STATUSES, TaskStatus, task_status_in


# LLM: 这里只携带生成交付行所需的引用，不把 checkpoint/summary 暴露为可读成果。
# 类用途: 暂存一个树节点的产物、报告和进度字段，不产生第二份状态存储。
@dataclass(frozen=True)
class ChildResultNodeRefs:
    registry_refs: list[dict[str, object]]
    expected_outputs: list[str]
    primary_refs: list[str]
    workspace_refs: dict[str, object]
    progress_layer: dict[str, object]
    final_report_ref: str


def _opt_attr(obj: object, name: str) -> object:
    # absent: 只读投影调用方与轻量任务节点并非都挂载子代理管理器或授权列表
    return getattr(obj, name, None)


def child_result_index(agent: object, tasks: list[object]) -> list[dict[str, object]]:
    """Return refs-first child delivery rows without reading artifact bodies."""
    return [_child_result_row(agent, task) for task in tasks if _task_text(task, "id")]


# LLM: Internal tree projections and lifecycle payloads share the same refs-first
# delivery row; this helper is not a model-facing status tool.
# 函数用途: 把内部代理树节点转换成父级可读取的紧凑产物索引。
def child_result_index_from_nodes(
    nodes: list[dict[str, object]], *, owner_home: str | Path = "", external_roots: tuple[str | Path, ...] | list[str | Path] = (),
) -> list[dict[str, object]]:
    """Return the same compact index from internal agent-tree projection rows."""
    home, ext = str(owner_home or "").strip(), tuple(str(r) for r in external_roots if str(r or "").strip())
    return [_child_result_node_row(node, home, ext) for node in nodes if str(node.get("run_id") or "").strip()]


def _child_result_row(agent: object, task: object) -> dict[str, object]:
    mgr = _opt_attr(agent, "subagents")
    owner_home = _run_ws.field_path_text(mgr, "owner_scope_root", "owner_home_dir")
    grants = (str(p) for g in (_opt_attr(task, "capability_grants") or ()) for p in (_opt_attr(g, "path_scope") or ()))
    scope = _artifact_scope(owner_home, (_task_text(task, "task_workspace_dir"), _task_text(task, "output_json")),
                            (*(_opt_attr(task, "allowed_write_roots") or ()), *grants, _task_text(mgr, "workspace_root")))
    attrs = _task_attrs(task)
    artifacts = _artifact_registry_refs(task)
    expected_outputs = declared_output_refs(task)
    output_payload, output_error = _output_payload(task, owner_home)
    primary_artifact_refs = _merge_primary_refs(artifacts, _artifact_paths_from_output(output_payload), expected_outputs, scope)
    status = _task_text(task, "status")
    row: dict[str, object] = {
        "run_id": _task_text(task, "id"), "parent_run_id": _task_text(task, "parent_id"),
        "root_run_id": _task_text(task, "root_id") or _task_text(task, "id"), "agent_name": _task_text(task, "agent_name"),
        "role": _task_text(task, "role"), "status": status, "work_scope_key": str(attrs.get("work_scope_key") or ""),
        "expected_outputs": expected_outputs, "primary_artifact_refs": primary_artifact_refs,
        "primary_artifact_stats": [r for p in primary_artifact_refs if (r := _read_artifact_stat(str(p), scope)) is not None],
        "artifact_registry_refs": artifacts, "read_order": _read_order(primary_artifact_refs, ""),
        "task_root": current_model_ref(_task_text(task, "task_workspace_dir")),
    }
    if output_error is not None:
        row["output_load_error"] = runtime_error_report(output_error, context="child_result.output_json")
    return row


# LLM: 文件报告仅在规范终态且文件确实存在时可读；实际产物优先，绝不回退到恢复摘要。
# 函数用途: 将节点转为交付行，保留真实进度，不让父级读取尚未生成的内部占位报告。
def _child_result_node_row(node: dict[str, object], owner_home: str = "", ext: tuple[str, ...] = ()) -> dict[str, object]:
    ws = _dict_field(node, "workspace_refs")
    hints = tuple(str(ws.get(k) or "") for k in ("task_root", "task_work_dir", "task_output_dir", "agent_work_dir"))
    fr = Path(os.path.abspath(Path(raw).expanduser())) if (raw := str(ws.get("final_report") or "").strip()) else None
    wa = next((i for i in range(1, len(fr.parts) - 1) if fr.parts[i:i + 2] == ("work", "agents")), 0) if fr else 0
    scope = _artifact_scope(owner_home, hints, (*ext, str(ws.get("owner_workspace_dir") or ""), str(ws.get("task_root") or ""), str(Path(*fr.parts[:wa])) if fr and wa else ""))
    refs = _child_node_refs(node, scope)
    status = str(node.get("status") or "").strip()
    return {
        "run_id": str(node.get("run_id") or "").strip(), "parent_run_id": str(node.get("parent_run_id") or "").strip(),
        "root_run_id": str(node.get("root_run_id") or node.get("root_id") or "").strip(),
        "agent_name": str(node.get("agent_name") or "").strip(), "role": str(node.get("role") or "").strip(),
        "status": status, "work_scope_key": str(node.get("work_scope_key") or "").strip(),
        "expected_outputs": refs.expected_outputs, "primary_artifact_refs": refs.primary_refs,
        "primary_artifact_stats": [r for p in refs.primary_refs if (r := _read_artifact_stat(str(p), scope)) is not None],
        "artifact_registry_refs": _current_registry_refs(refs.registry_refs),
        "read_order": _read_order(refs.primary_refs, refs.final_report_ref),
        "task_root": current_model_ref(refs.workspace_refs.get("task_root")),
        "agent_work_dir": current_model_ref(refs.workspace_refs.get("agent_work_dir")),
        "progress": node.get("progress", 0.0), "current_tool": str(node.get("current_tool") or "").strip(),
        "latest_summary": str(node.get("latest_summary") or refs.progress_layer.get("latest_summary") or "").strip(),
        "last_progress_summary": str(node.get("last_progress_summary") or refs.progress_layer.get("last_progress_summary") or "").strip(),
        "not_done_reason": str(node.get("not_done_reason") or "").strip(),
        "recent_tool_trace": _dict_list(node.get("recent_tool_trace"))[-5:],
        "readiness": _readiness_label(status, refs.primary_refs, refs.final_report_ref),
    }


# LLM: 报告路径只来自规范 workspace_refs；不拼接目录、不读取正文、不从自然语言判终态。
# 函数用途: 提取真实产物和可读终态报告，恢复文件继续留在宿主自己的快照中。
def _child_node_refs(node: dict[str, object], scope: SimpleNamespace) -> ChildResultNodeRefs:
    registry_refs, artifact_refs = _dict_list(node.get("artifact_registry_refs")), _string_items(node.get("artifact_refs"))
    expected_outputs, workspace_refs, progress_layer = _node_expected_outputs(node), _dict_field(node, "workspace_refs"), _dict_field(node, "progress_layer")
    primary_refs = _merge_primary_refs(registry_refs, current_model_ref_list(artifact_refs), expected_outputs, scope)
    report = current_model_ref(workspace_refs.get("final_report"))
    report_ready = task_status_in(node.get("status"), SUBAGENT_ENDED_STATUSES) and _looks_like_existing_path(report, str(workspace_refs.get("task_root") or ""), str(scope.home or ""))
    return ChildResultNodeRefs(registry_refs, expected_outputs, primary_refs, workspace_refs, progress_layer, report if report_ready else "")


def _merge_primary_refs(registry_refs: list[dict[str, object]], extra_refs: list[str], expected_outputs: list[str],
                        scope: SimpleNamespace) -> list[str]:
    refs = [ref for item in registry_refs if (ref := current_model_ref(item.get("path")))]
    refs.extend(extra_refs)
    refs.extend(ref for ref in expected_outputs if _read_artifact_stat(ref, scope) is not None)
    return list(dict.fromkeys(refs))


def _dict_field(node: dict[str, object], key: str) -> dict[str, object]:
    value = node.get(key)
    return dict(value) if isinstance(value, dict) else {}


# LLM: readiness 只描述可读引用，不改变 status；失败报告存在也不能改判任务成功。
# 函数用途: 区分完整结果、阶段产物、终态报告和尚无可读结果。
def _readiness_label(status: str, primary_refs: list[str], final_report_ref: str) -> str:
    if task_status_in(status, {TaskStatus.DONE.value}):
        return "result_ready" if (primary_refs or final_report_ref) else "done_without_refs"
    if primary_refs:
        return "partial_artifacts_available"
    if final_report_ref:
        return "terminal_report_available"
    if task_status_in(status, {TaskStatus.RUNNING.value, TaskStatus.PLANNING.value}):
        return "running_no_result_yet"
    return "not_ready"


def _node_expected_outputs(node: dict[str, object]) -> list[str]:
    refs: list[str] = []
    for key in ("declared_output_refs", "expected_outputs", "output_refs", "output_files", "artifact_refs"):
        refs.extend(current_model_ref_list(_string_items(node.get(key))))
    return list(dict.fromkeys(refs))


# LLM: 产物优先，只有没有产物时才读取宿主记录的终态报告；不加入恢复文件。
# 函数用途: 返回无需猜测路径的文件读取顺序，不改变原始引用。
def _read_order(
    primary_refs: list[str],
    final_report_ref: str,
) -> list[str]:
    refs = [*primary_refs]
    if not refs and final_report_ref:
        refs.append(final_report_ref)
    return list(dict.fromkeys(refs))


def _artifact_paths_from_output(output: dict[str, object]) -> list[str]:
    items = output.get("artifacts")
    if not isinstance(items, list):
        return []
    return [path for path in (_artifact_item_path(item) for item in items) if path]


def _artifact_item_path(item: object) -> str:
    if not isinstance(item, dict):
        return ""
    return current_model_ref(item.get("path"))


def _artifact_registry_refs(task: object, *, limit: int = 12) -> list[dict[str, object]]:
    attrs = _task_attrs(task)
    value = attrs.get("artifact_registry_refs")
    if not isinstance(value, list):
        return []
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        key = str(row.get("artifact_id") or row.get("path") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        rows.append(_current_registry_row(row))
        if len(rows) >= limit:
            break
    return rows


def _output_payload(task: object, owner_home: str = "") -> tuple[dict[str, object], BaseException | None]:
    if not (raw_path := _task_text(task, "output_json")):
        return {}, None
    try:
        if (raw := _run_ws.read_agent_run_bytes_nofollow(raw_path, task_root=_task_text(task, "task_workspace_dir"), owner_home=owner_home)) is None:
            return {}, None
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, exc
    return (value if isinstance(value, dict) else {}), None


def _task_attrs(task: object) -> dict[str, object]:
    attrs = getattr(task, "attributes", {}) or {}
    return dict(attrs) if isinstance(attrs, dict) else {}


def _task_text(task: object, field: str) -> str:
    value = getattr(task, field, "")
    return value if isinstance(value, str) else str(value or "").strip()


def _looks_like_existing_path(value: str, task_root: str = "", owner_home: str = "") -> bool:
    try:
        return bool(str(value or "").strip()) and regular_file_exists_beneath(
            *_run_ws.resolve_agent_run_subpath(Path(value).expanduser(), task_root=task_root, owner_home=owner_home))
    except (OSError, ValueError):  # absent: 越界链接或无效终态报告路径按不存在处理
        return False


def _artifact_scope(owner_home: str, hints: tuple[str, ...], extras: tuple[str, ...]) -> SimpleNamespace:
    home = Path(os.path.abspath(owner_home)) if owner_home.strip() else next(
        (h for raw in hints if raw.strip() and (h := _pap.owner_home_by_layout(Path(os.path.abspath(raw)))) is not None), None)
    rh = None if home is None or os.path.islink(home) else _pap.real_path(home)
    dr = None if rh is None else next((p.parent for p in (rh, *rh.parents) if p.name == "owners"), None)
    roots = tuple(dict.fromkeys(r for raw in dict.fromkeys(str(x).strip() for x in extras if str(x or "").strip())
                                if _pap.owner_home_by_layout(r := _pap.real_path(Path(os.path.abspath(Path(raw).expanduser())))) is None
                                and (rh is None or not r.is_relative_to(rh)) and (dr is None or not r.is_relative_to(dr))))
    return SimpleNamespace(home=home, real_home=rh, data_root=dr, ext_roots=roots, policy=None, ext_policy=None, stats={}, dir_cache={})


def _resolve_artifact(raw: str, scope: SimpleNamespace) -> tuple[Path, tuple[str, ...]] | None:
    if not isinstance(raw, str) or not raw.strip() or (scope.home is not None and os.path.islink(scope.home)):
        return None
    abs_p = Path(os.path.abspath(Path(raw.strip()).expanduser()))
    if (rp := scope.dir_cache.get(pk := str(abs_p.parent))) is None:
        rp = scope.dir_cache[pk] = _pap.real_path(abs_p.parent)
    real, rh = (_pap.real_path(cand) if os.path.islink(cand := rp / abs_p.name) else cand), scope.real_home
    if rh is not None and real != rh and real.is_relative_to(rh):
        rel, folded = real.relative_to(rh).parts, tuple(p.casefold() for p in real.relative_to(rh).parts)
        return None if any(folded[:len(s)] == s for s in _pap.HOST_MANAGED_OWNER_STORE_PARTS) else (rh, rel)
    if _pap.owner_home_by_layout(real) is not None or (rh is None and _pap.owner_home_by_layout(abs_p) is not None) or (
        scope.data_root is not None and real.is_relative_to(scope.data_root)
    ) or not (root := next((r for r in scope.ext_roots if real.is_relative_to(r)), None)):
        return None
    if scope.policy is None:
        scope.policy = _pap.PathAccessPolicy.from_values(owner_scope_root=rh, agent_home_root=scope.data_root, workspace_roots=scope.ext_roots)
        if rh is not None:
            scope.ext_policy = _pap.PathAccessPolicy(mode=scope.policy.mode, dangerous_roots=scope.policy.dangerous_roots,
                                                     agent_home_root=scope.policy.agent_home_root, workspace_roots=scope.ext_roots)
    ok = scope.policy.check(real).allowed if rh is None else scope.policy.check_with_external_roots(real, scope.ext_roots, external_policy=scope.ext_policy).allowed
    return None if not ok else ((root.parent, (root.name,)) if real == root else (root, real.relative_to(root).parts))


def _read_artifact_stat(raw: str, scope: SimpleNamespace) -> dict[str, object] | None:
    if raw in scope.stats:
        return dict(c) if (c := scope.stats[raw]) is not None else None
    data = None
    if (resolved := _resolve_artifact(raw, scope)) is not None:
        try:
            data = read_bytes_beneath(*resolved, require_dir_fd=True)
        except (OSError, ValueError):  # absent: 产物缺失或非普通单链接文件时跳过统计
            data = None
    if data is None:
        return scope.stats.setdefault(raw, None)
    row: dict[str, object] = {"path": str(raw), "size_bytes": len(data)}
    try:
        t = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        row.update(line_count=len(t.splitlines()), char_count=len(t))
    except UnicodeDecodeError:  # absent: 二进制产物仅保留字节大小不统计文本行列数
        pass
    scope.stats[raw] = row
    return dict(row)


def _dict_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _string_items(value: object) -> list[str]:
    if not isinstance(value, list | tuple | set):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]


def _current_registry_refs(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [_current_registry_row(item) for item in rows]


def _current_registry_row(item: dict[str, object]) -> dict[str, object]:
    row = dict(item)
    if "path" in row:
        path = current_model_ref(row.get("path"))
        if path:
            row["path"] = path
        else:
            row.pop("path", None)
    return row


__all__ = ["_artifact_stats", "child_result_index", "child_result_index_from_nodes"]
