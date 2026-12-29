
"""Build compact work-state inputs from bounded task/run fact sources.

The scanner only reads known fact files under the current workspace and scoped
task/run/agent roots. Missing acceptance, constraints, or tests are represented
as ``not_recorded`` so compact resume can continue ordinary work without
inventing requirements or scanning unrelated project files. Incomplete task
location coverage cannot establish that a field is missing.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import Any

from ...common.json_io import jsonl_lines, read_private_text
from ...common.value_parsing import dedupe_strings
from ...subagents.services.agent_run_state import (
    canonical_state_path_from_payload,
    is_agent_state_locator,
    read_agent_state_payload,
)
from ...task_progress import progress_path, read_task_progress_report, task_progress_summary
from ..compact import ScopedActivityReader
from ..compact_runtime_handoff import (
    _dedupe_paths,
    _inside_workspace,
    build_runtime_handoff,
    build_scoped_runtime_handoff,
    read_scoped_fact_text,
)
from .run_intent_sources import compact_run_intent_payload

_ACCEPTANCE_FILES = ("ACCEPTANCE.md",)
_CONSTRAINT_FILES = ("CONSTRAINTS.md",)
_TEST_FILES = ("TEST_CHECKLIST.md", "failing_tests.json")


@dataclass(frozen=True)
class WorkStateFieldSourceRequest:
    plan: dict[str, Any]
    source_state: dict[str, Any]
    scoped_activity_reader: ScopedActivityReader | None = None


@dataclass(frozen=True)
class WorkStateFieldSources:
    goal: str
    next_actions: list[str]
    acceptance: dict[str, Any]
    constraints: dict[str, Any]
    latest_tests: dict[str, Any]
    read_files: list[str]
    task_progress: dict[str, Any]
    runtime_handoff: dict[str, Any]
    desired_outputs: dict[str, Any]
    run_intent: dict[str, Any]
    target_coverage: dict[str, Any]
    task_location_error: dict[str, Any] | None


def build_work_state_field_sources(request: WorkStateFieldSourceRequest) -> WorkStateFieldSources:
    roots, task_location_error = _candidate_fact_roots(request)
    partial_source = task_location_error is not None
    task_roots = _task_fact_roots(request, roots)
    ids = _scoped_ids(request)
    workspace = Path(str(request.plan["workspace_root"])).resolve()
    reader = cache(partial(read_scoped_task_state, workspace=workspace)) if _current_turn(request) else None
    items = partial(_field_items, reader=reader, workspace=workspace if reader is not None else None)
    goal = _first_item(items(task_roots, ("task.json",), json_keys=("goal",)))
    next_actions = items(task_roots, ("task.json", "next_actions.json"), json_keys=("next_actions",))
    field_payload = partial(_field_payload, partial_source=partial_source)
    acceptance = field_payload(items(roots, _ACCEPTANCE_FILES, json_keys=("acceptance_checks", "acceptance")))
    constraints = field_payload(items(roots, _CONSTRAINT_FILES, json_keys=("constraints", "hard_constraints")))
    latest_tests = _test_payload(items(roots, _TEST_FILES, json_keys=("latest_tests", "failing_tests")),
                                 partial_source=partial_source)
    read_files = dedupe_strings([*acceptance["source_paths"], *constraints["source_paths"], *latest_tests["source_paths"]])
    task_progress = _first_task_progress([workspace, *roots], ids)
    if reader is not None:
        runtime_handoff = build_scoped_runtime_handoff(
            workspace, ids, roots, request.plan.get("scope_refs") or {},
            request_id=str(request.plan["scope"].get("request_id") or ""),
            state_reader=reader, activity_reader=request.scoped_activity_reader,
        )
    else:
        runtime_handoff = build_runtime_handoff(workspace, ids)
    desired_outputs = field_payload(items(task_roots, ("task.json",), json_keys=("desired_outputs",)))
    run_intent = compact_run_intent_payload(task_roots, reader=reader)
    target_coverage = _object_payload(
        _field_objects(task_roots, ("task.json",), json_keys=("target_coverage",), reader=reader),
        partial_source=partial_source,
    )
    return WorkStateFieldSources(
        goal,
        list(next_actions["items"]),
        acceptance,
        constraints,
        latest_tests,
        read_files,
        task_progress,
        runtime_handoff,
        desired_outputs,
        run_intent,
        target_coverage,
        task_location_error,
    )


def _candidate_fact_roots(request: WorkStateFieldSourceRequest) -> tuple[list[Path], dict[str, Any] | None]:
    workspace = Path(str(request.plan["workspace_root"]))
    ids = _scoped_ids(request)
    roots = [_path_root(workspace, item) for item in request.source_state["content_paths"]]
    location_error = None
    if _current_turn(request):
        for item_id in ids:
            roots.extend(_direct_id_roots(workspace, item_id))
        task_id = str(request.plan["scope"].get("task_id") or "")
        if task_id:
            candidates, location_error = _indexed_fact_roots(workspace, task_id)
            roots.extend(candidates)
    else:
        for item_id in ids:
            roots.extend(_id_roots(workspace, item_id))
    return _existing_dirs(_dedupe_paths(roots), workspace), location_error


def _indexed_fact_roots(workspace: Path, task_id: str) -> tuple[list[Path], dict[str, Any] | None]:
    from ...conversation.task_locator import validate_task_location
    from ...user_space.home_indexes import is_sqlite_busy, lookup_task_ref

    try:
        located = lookup_task_ref(workspace, task_id, busy_retries=0)
    except (OSError, ValueError, sqlite3.Error) as exc:
        reason = "sqlite_busy" if is_sqlite_busy(exc) else "task_ref_lookup_failed"
        return [], _task_location_error(task_id, reason, {"index_complete": False}, type(exc).__name__)
    candidates = [path for item in located["paths"] if (path := validate_task_location(workspace, item, task_id))]
    coverage = located["coverage"]
    if located["status"] == "partial" or coverage.get("index_complete") is not True:
        return candidates, _task_location_error(task_id, "index_backfill_deferred", coverage)
    return candidates, None


def _task_location_error(task_id: str, reason: str, coverage: dict[str, Any], error_type: str = "") -> dict[str, Any]:
    next_action = {
        "sqlite_busy": "任务引用写事务释放后，下次 Compact 会重新核验；完成核验前不要断言验收事项缺失或已通过。",
        "index_backfill_deferred": "下次 Compact 会沿持久化偏移继续核验；完成核验前不要断言验收事项缺失或已通过。",
        "task_ref_lookup_failed": "核对任务引用账本和索引的可读性及错误类型后重试 Compact。",
    }[reason]
    report = {
        "context": "compact_work_state.task_location",
        "error_code": "COMPACT_TASK_LOCATION_INCOMPLETE",
        "status": "partial",
        "task_id": task_id,
        "reason": reason,
        "coverage": dict(coverage),
        "operation": "compact_apply_publication",
        "effect_outcome": "not_started",
        "next_action": next_action,
    }
    if reason in {"sqlite_busy", "index_backfill_deferred"}:
        report["operation"] = "compact_task_source_verification"
        if reason == "index_backfill_deferred" and coverage.get("index_records_read"):
            report["effect_outcome"] = "partial"
        # 只保存核验义务，位置及续点仍由 task-ref 规范投影复核，不从快照输入恢复游标。
        report["recheck"] = {"trigger": "next_compact_apply", "task_id": task_id}
    if error_type:
        report["error_type"] = error_type
    return report


def _task_fact_roots(
    request: WorkStateFieldSourceRequest,
    roots: list[Path],
) -> list[Path]:
    workspace = Path(str(request.plan["workspace_root"]))
    return _existing_dirs(_dedupe_paths([workspace, *roots]), workspace)


def _scoped_ids(request: WorkStateFieldSourceRequest) -> list[str]:
    scope = request.plan.get("scope", {}) if isinstance(request.plan.get("scope"), dict) else {}
    return dedupe_strings([
        str(scope.get("request_id") or ""),
        str(scope.get("session_id") or ""),
        str(scope.get("task_id") or ""),
        str(scope.get("run_id") or ""),
        str((request.plan.get("scope_refs") or {}).get("thread_id") or ""),
        *request.source_state["task_refs"],
    ])


def _first_task_progress(roots: list[Path], ids: list[str]) -> dict[str, Any]:
    roots = _dedupe_paths(roots)
    for item_id in ids:
        for root in roots:
            progress, _error = read_task_progress_report(root, item_id)
            if _task_progress_has_content(progress):
                return task_progress_summary({**progress, "ref": str(progress_path(root, item_id))})
    return {}


def _current_turn(request: WorkStateFieldSourceRequest) -> bool:
    return request.plan.get("source_scope", {}).get("mode") == "current_turn"


def _task_progress_has_content(progress: dict[str, Any]) -> bool:
    return bool(progress.get("load_error") or progress["summary"] or progress["next_action"] or progress["counts"].get("total", 0))


def _id_roots(workspace: Path, item_id: str) -> list[Path]:
    if not item_id:
        return []
    task_agent_roots = [
        path
        for pattern in ("*/work/agents/*", "*/agents/*")
        for path in sorted((workspace / "tasks").glob(pattern))
        if path.is_dir() and path.name == item_id
    ]
    return [*_direct_id_roots(workspace, item_id), *task_agent_roots]


def _direct_id_roots(workspace: Path, item_id: str) -> list[Path]:
    if Path(item_id).name != item_id or item_id in {"", ".", ".."}:
        return []
    return [
        workspace / "subagents" / item_id,
        workspace / "tasks" / item_id,
        workspace / "memory_archive" / "runtime_facts" / _safe_runtime_fact_id(item_id),
    ]


def _safe_runtime_fact_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-") or "run"


def _field_items(roots: list[Path], file_names: tuple[str, ...], *, json_keys: tuple[str, ...],
                 reader: Callable | None = None, workspace: Path | None = None) -> dict[str, Any]:
    names = tuple(dict.fromkeys((*file_names, "task.json")))
    parsed = [(_items_from_file(path, json_keys, reader=reader, workspace=workspace), str(path))
              for root in roots for path in _candidate_files(root, names)]
    return {
        "items": dedupe_strings([item for items, _path in parsed for item in items]),
        "source_paths": dedupe_strings([path for items, path in parsed if items and path]),
    }


def _source_status(value: Any, partial_source: bool) -> str:
    if value:
        return "recorded"
    return "partial" if partial_source else "not_recorded"


def _field_payload(source: dict[str, Any], *, partial_source: bool) -> dict[str, Any]:
    return {
        "items": list(source["items"]),
        "source_status": _source_status(source["items"], partial_source),
        "source_paths": list(source["source_paths"]),
    }


def _field_objects(roots: list[Path], file_names: tuple[str, ...], *, json_keys: tuple[str, ...],
                   reader: Callable | None = None) -> dict[str, Any]:
    names = tuple(dict.fromkeys((*file_names, "task.json")))
    parsed = [_parsed_object(path, json_keys, reader=reader) for root in roots for path in _candidate_files(root, names)]
    objects = [item for item, _path in parsed if item]
    return {
        "objects": objects,
        "source_paths": dedupe_strings([path for item, path in parsed if item and path]),
    }


def _parsed_object(path: Path, json_keys: tuple[str, ...], *, reader: Callable | None = None) -> tuple[dict[str, Any], str]:
    payload = _read_json_dict(path, reader=reader)
    for key in json_keys:
        value = payload.get(key)
        if isinstance(value, dict) and value:
            return dict(value), str(path)
    return {}, str(path)


def _object_payload(source: dict[str, Any], *, partial_source: bool) -> dict[str, Any]:
    objects = source.get("objects") if isinstance(source.get("objects"), list) else []
    payload = dict(objects[0]) if objects and isinstance(objects[0], dict) else {}
    return {
        "payload": payload,
        "source_status": _source_status(payload, partial_source),
        "source_paths": list(source["source_paths"]),
    }


def _first_item(source: dict[str, Any]) -> str:
    return next((item for item in source["items"] if item), "")


def _test_payload(source: dict[str, Any], *, partial_source: bool) -> dict[str, Any]:
    return {
        "status": _source_status(source["items"], partial_source),
        "items": list(source["items"]),
        "source_paths": list(source["source_paths"]),
    }


def _candidate_files(root: Path, file_names: tuple[str, ...]) -> list[Path]:
    from ...user_space import TurnFileSource, kept_files

    # 运行事实 task.json 可能已在 runtime.db 或本户月段里；同一路径照旧作为来源。
    found: list[Path] = []
    for name in file_names:
        candidate = root / name
        if name == "task.json" and kept_files.active_ref(candidate) is not None:
            if kept_files.exists(candidate) or candidate.is_file() or TurnFileSource(candidate).exists():
                found.append(candidate)
            continue
        if candidate.is_file() or (name == "task.json" and not candidate.exists() and TurnFileSource(candidate).exists()):
            found.append(candidate)
    return found


def _items_from_file(path: Path, json_keys: tuple[str, ...], *, reader: Callable | None = None,
                     workspace: Path | None = None) -> list[str]:
    if path.suffix.lower() == ".json":
        return _items_from_json(path, json_keys, reader=reader)
    return _items_from_markdown(path, workspace=workspace)


def _items_from_markdown(path: Path, *, workspace: Path | None = None) -> list[str]:
    try:
        # JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
        text = read_scoped_fact_text(path, workspace) if workspace is not None else read_private_text(path)
        lines = jsonl_lines(text)
    except (OSError, ValueError):
        return []
    return [item for line in lines if (item := _strip_markdown_item(line))]


def _items_from_json(path: Path, keys: tuple[str, ...], *, reader: Callable | None = None) -> list[str]:
    payload = _read_json_dict(path, reader=reader)
    values = [item for key in keys if key in payload for item in _value_items(payload[key])]
    if not values and path.name == "failing_tests.json":
        values.extend(_value_items(payload))
    return values


def _value_items(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list | tuple):
        return [item for raw in value for item in _value_items(raw)]
    if isinstance(value, dict):
        return [f"{key}: {_compact_value(item)}" for key, item in value.items() if _compact_value(item)]
    return [str(value).strip()] if value not in (None, "") else []


def _strip_markdown_item(line: str) -> str:
    text = line.strip()
    if not text or text.startswith("#") or text.startswith("```"):
        return ""
    for prefix in ("- [x]", "- [X]", "- [ ]", "- ", "* "):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text if len(text) <= 160 else ""


def _compact_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool | int | float):
        return str(value)
    if isinstance(value, list | tuple):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return ""


def _path_root(workspace: Path, value: str) -> Path:
    path = Path(value)
    candidate = path if path.is_absolute() else workspace / path
    try:
        resolved = candidate.resolve()
        workspace_resolved = workspace.resolve()
    except OSError:
        return workspace
    if workspace_resolved not in (resolved, *resolved.parents):
        return workspace
    return resolved if resolved.is_dir() else resolved.parent


def _has_kept_task_json(path: Path) -> bool:
    from ...user_space import kept_files

    task_path = path / "task.json"
    return kept_files.active_ref(task_path) is not None and kept_files.exists(task_path)


def _existing_dirs(paths: list[Path], workspace: Path) -> list[Path]:
    return [
        path for path in paths
        if _inside_workspace(path, workspace) and (_has_kept_task_json(path) or (path.exists() and path.is_dir()))
    ]


def _read_json_dict(path: Path, *, reader: Callable | None = None) -> dict[str, Any]:
    try:
        if reader is not None:
            return reader(path)
        payload = _task_json_payload(path) if path.name == "task.json" else json.loads(read_private_text(path))
    except (OSError, ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _task_json_payload(path: Path) -> object:
    from ...user_space import kept_files, read_packed_bytes

    if kept_files.active_ref(path) is not None:
        try:
            return json.loads(kept_files.read(path).decode("utf-8"))
        except FileNotFoundError:  # absent: kept task.json not in db, check legacy disk/packed fallback
            pass
    try:
        return read_agent_state_payload(path)
    except FileNotFoundError:
        # 原件已结算打包的运行事实：读月段原字节；其它 task.json 仍按缺失处理。
        return json.loads(read_packed_bytes(path).decode("utf-8"))


def read_scoped_task_state(path: Path, workspace: Path) -> dict[str, Any]:
    """在已绑定工作区内点读任务和其规范定位目标。"""
    def read(candidate: Path) -> dict[str, Any]:
        row = json.loads(read_scoped_fact_text(candidate, workspace))
        if not isinstance(row, dict):
            raise ValueError("runtime fact must be a JSON object")
        return row

    payload = read(path)
    if not is_agent_state_locator(payload):
        return payload
    canonical = canonical_state_path_from_payload(payload, workspace)
    if canonical is None:
        raise ValueError("canonical runtime state is outside compact scope")
    state = read(canonical)
    identity = str(state.get("run_id") or state.get("id") or "")
    if identity != str(payload.get("run_id") or "") or identity != path.parent.name:
        raise ValueError("canonical runtime state has a different run identity")
    return state


__all__ = ["WorkStateFieldSourceRequest", "WorkStateFieldSources", "build_work_state_field_sources"]
