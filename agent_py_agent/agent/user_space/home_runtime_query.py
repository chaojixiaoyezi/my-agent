
from __future__ import annotations

import json
from dataclasses import dataclass
from heapq import merge
from itertools import groupby, islice
from pathlib import Path
from typing import Any

from ..common.json_io import read_json_object_report
from .home_daily_memory_query import (
    DailyMemoryQuery,
    DailyMemoryRecordsReport,
    daily_memory_files,
    read_daily_memory_records,
    read_daily_memory_records_report,
)
from .home_layout import MyAgentHomePaths, home_paths, safe_task_slug
from .home_runtime_status import home_runtime_status_payload


@dataclass(frozen=True)
class TaskWorkspaceQuery:
    query: str = ""
    date_key: str | None = None
    limit: int = 20


def list_task_workspaces(paths: MyAgentHomePaths | str | Path, request: TaskWorkspaceQuery) -> list[dict[str, Any]]:
    home = _coerce_home_paths(paths)
    items: list[dict[str, Any]] = []
    limit = int(request.limit or 0)
    # 一页采用界面默认条数；正文预取不超过剩余结果数，过滤掉的候选由下一批接着查。
    page = TaskWorkspaceQuery.limit
    keys = _ordered_task_state_files(home, request.date_key, page if request.query or limit <= 0 else min(limit, page))
    while limit <= 0 or len(items) < limit:
        paths_page = list(islice(keys, page if limit <= 0 else min(page, limit - len(items))))
        if not paths_page:
            break
        packed = _packed_run_sources(paths_page)
        for state_path in paths_page:
            item = _task_workspace_payload(state_path, packed)
            if _matches_query(item, request.query):
                items.append(item)
    return items


def find_task_workspace(paths: MyAgentHomePaths | str | Path, task_ref: str) -> dict[str, Any] | None:
    ref = str(task_ref or "").strip()
    if not ref:
        return None
    home = _coerce_home_paths(paths)
    for item in list_task_workspaces(home, TaskWorkspaceQuery(limit=0)):
        if _task_workspace_ref_matches(item, ref):
            return item
    return None


def home_task_workspace_payload(paths: MyAgentHomePaths | str | Path, task_ref: str) -> dict[str, Any] | None:
    item = find_task_workspace(paths, task_ref)
    if item is None:
        return None
    state = item["state"]
    reads = _recommended_task_reads(item)
    return {
        "run_id": str(state.get("run_id") or task_ref),
        "task_id": str(state.get("task_id") or state.get("task_name") or task_ref),
        "exists": True,
        "source": "home_task_workspace",
        "status": str(state.get("status") or state.get("source") or "workspace"),
        "verification_status": str(state.get("verification_status") or ""),
        "goal": str(state.get("task_name") or state.get("task_id") or task_ref),
        "updated_at": str(state.get("updated_at") or ""),
        "task_dir": item["root"],
        "state_path": item["state_path"],
        "timeline_path": item["timeline_path"],
        "recommended_read_paths": reads,
        "authority_validation": _validate_paths(reads),
    }


def home_runtime_status(paths: MyAgentHomePaths | str | Path) -> dict[str, Any]:
    home = _coerce_home_paths(paths)
    return home_runtime_status_payload(
        home,
        daily_files=len(daily_memory_files(home, None)),
        task_workspaces=len(_task_state_files(home, None)),
    )


def _coerce_home_paths(paths: MyAgentHomePaths | str | Path) -> MyAgentHomePaths:
    if isinstance(paths, MyAgentHomePaths):
        return paths
    return home_paths(paths)


def _task_state_files(paths: MyAgentHomePaths, date_key: str | None) -> list[Path]:
    # 状态页要完整计数，只打开一次清单快照；有限条目的列表才按键继续翻页。
    return list(_ordered_task_state_files(paths, date_key, None))


def _ordered_task_state_files(paths, date_key, page_size):
    # 散件和清单都按原先的 Path 逆序；相邻同路径只算一次。读正文时仍以实际散件为先。
    sources = []
    for root in _task_workspace_roots(paths):
        sources.append(_loose_state_files(root, date_key))
        if root.name == "runs":
            sources.append(_packed_state_files(root, date_key, page_size))
    for path, _ in groupby(merge(*sources, reverse=True)):
        yield path


# LLM: 状态查询只投影宿主运行记录；兼读旧 tasks 归档，不按目录名判业务任务状态。
# 函数用途: 查找新 runs 与历史 tasks 的真实 state 文件，避免布局分离后 /home 漏掉运行。
def _task_workspace_roots(paths: MyAgentHomePaths) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(
        Path(value)
        for attr in ("owner_runs_dir", "owner_tasks_dir")
        if (value := getattr(paths, attr, None))
    ))


def _loose_state_files(root: Path, date_key: str | None):
    if not root.exists():
        return
    date_dirs = [root / date_key] if date_key else sorted((path for path in root.iterdir() if path.is_dir()), reverse=True)
    for date_dir in date_dirs:
        yield from sorted(date_dir.glob("*/work/state.json"), reverse=True)


def _packed_state_files(root: Path, date_key: str | None, page_size: int | None):
    from . import packed_run_state_paths

    try:
        if page_size is None:
            yield from reversed(packed_run_state_paths(root.parent, date_key, None))
            return
        before = None
        while page := packed_run_state_paths(root.parent, date_key, None, limit=page_size, before=before):
            yield from page
            if len(page) < page_size:
                return
            before = page[-1]
    except OSError:
        return  # 展示列表仍可读散件；权威索引重建走完整快照，不用此降级。


def _packed_run_sources(state_paths: list[Path]) -> dict[Path, bytes] | None:
    """原件缺失的状态与身份一次读回；读不了返回 None，由各条按需读取并报告结构化错误。"""
    from . import read_packed_run_files

    missing = [path for path in state_paths if not path.exists()]
    try:
        return read_packed_run_files([*missing, *(path.with_name("run_workspace.json") for path in missing)])
    except OSError:
        return None


def _task_workspace_payload(state_path: Path, packed: dict[Path, bytes] | None = None) -> dict[str, Any]:
    from . import RunFileSource

    root = state_path.parent.parent
    work = root / "work"
    state_source = RunFileSource(state_path, packed)
    state_report = read_json_object_report(state_source, context="home_runtime_query.task_state")
    workspace_path = work / "run_workspace.json"
    workspace_report = read_json_object_report(RunFileSource(workspace_path, packed),
                                               context="home_runtime_query.run_workspace")
    timeline = work / "timeline.jsonl"
    state_payload = (
        state_report.payload
        if state_report.load_error
        else _state_with_workspace_identity(state_report.payload, workspace_report.payload)
    )
    return {
        "root": str(root),
        "date": root.parent.name,
        "slug": root.name,
        "exists": root.exists() or state_source.read_found,
        "state_path": str(state_path),
        "workspace_path": str(workspace_path),
        "timeline_path": str(timeline),
        "task_yaml_path": str(work / "task.yaml"),
        "output_dir": str(root / "output"),
        "work_dir": str(work),
        "runtime_dir": str(work / "runtime"),
        "agents_dir": str(work / "agents"),
        "logs_dir": str(work / "logs"),
        "state": state_payload,
        "workspace": workspace_report.payload,
        "state_load_error": state_report.load_error or {},
        "workspace_load_error": workspace_report.load_error or {},
    }


def _state_with_workspace_identity(state: dict[str, Any], workspace: dict[str, Any]) -> dict[str, Any]:
    payload = dict(state) if isinstance(state, dict) else {}
    if not isinstance(workspace, dict):
        return payload
    for key in ("request_id", "run_id", "task_id", "task_title", "prompt_fingerprint", "owner_id", "owner_home", "task_name", "source"):
        if not payload.get(key) and workspace.get(key):
            payload[key] = workspace[key]
    return payload


def _task_workspace_ref_matches(item: dict[str, Any], ref: str) -> bool:
    state = item.get("state", {}) if isinstance(item.get("state"), dict) else {}
    workspace = item.get("workspace", {}) if isinstance(item.get("workspace"), dict) else {}
    candidates = [
        item.get("slug", ""),
        safe_task_slug(ref),
        state.get("task_id", ""),
        state.get("task_name", ""),
        state.get("run_id", ""),
        state.get("request_id", ""),
        workspace.get("task_id", ""),
        workspace.get("task_name", ""),
        workspace.get("run_id", ""),
        workspace.get("request_id", ""),
    ]
    return ref in {str(value) for value in candidates} or safe_task_slug(ref) == str(item.get("slug") or "")


def _recommended_task_reads(item: dict[str, Any]) -> list[str]:
    paths = [
        item.get("workspace_path", ""),
        item.get("state_path", ""),
        item.get("timeline_path", ""),
        item.get("task_yaml_path", ""),
    ]
    return [str(path) for path in paths if path and Path(str(path)).exists()]


def _validate_paths(paths: list[str]) -> dict[str, Any]:
    missing = [path for path in paths if path and not Path(path).exists()]
    return {"ok": not missing, "missing_paths": missing}


def _matches_query(item: dict[str, Any], query: str) -> bool:
    return _text_contains(item, query)


def _text_contains(value: dict[str, Any], query: str) -> bool:
    text = str(query or "").strip().lower()
    if not text:
        return True
    return text in json.dumps(value, ensure_ascii=False, sort_keys=True).lower()


__all__ = [
    "DailyMemoryQuery",
    "DailyMemoryRecordsReport",
    "TaskWorkspaceQuery",
    "find_task_workspace",
    "home_runtime_status",
    "home_task_workspace_payload",
    "list_task_workspaces",
    "read_daily_memory_records",
    "read_daily_memory_records_report",
]
