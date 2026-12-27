
from __future__ import annotations

from ..common.json_io import jsonl_lines

"""read-only control-plane queries for runtime memory.

Human version:
The control plane is the small "where is the thing?" API. It does not load full
tool outputs or rewrite memory files. It only scans lightweight ledgers and
returns scoped references that compact/resume/debug flows can follow.
"""

import json
import logging
import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..common.home_paths import canonical_task_root
from ..common.nofollow_fs import read_bytes_beneath
from ..common.step_looks import step_real_path
from ..common.tool_index_stream import (
    _PRESCREEN_ESCAPE_PATTERN as _PRESCREEN_ESCAPE_PATTERN,
)
from ..common.tool_index_stream import (
    _skip_record_bytes as _skip_record_bytes,
)
from ..common.tool_index_stream import (
    tool_index_prescreen_pattern as _tool_ref_prescreen_pattern,
)
from ..common.tool_output_paths import (
    check_tool_output_index_deadline,
    task_tool_output_index,
    tool_output_index_paths_for_tasks,
    tool_output_root,
)
from ..user_space.tool_output_index import (
    iter_prescreened_tool_index_lines,
    tool_output_index_paths_for_lookup,
)
from .artifact.reader import _verified_owner_run_rows
from .schema import (
    RuntimeMemorySchemaOptions,
    runtime_memory_schema_payload,
)

CONTROL_PLANE_QUERY_SCHEMA = RuntimeMemorySchemaOptions("control_plane_query")
CONTROL_PLANE_TASK_RUN_REF_SCHEMA = RuntimeMemorySchemaOptions("control_plane_task_run_ref")
CONTROL_PLANE_DECODE_ERROR_SCHEMA = RuntimeMemorySchemaOptions("control_plane_decode_error")


@dataclass(frozen=True)
class MemoryControlPlaneQueryOptions:
    """Bundle filters for a read-only memory control-plane query."""

    date: str = ""
    task_id: str = ""
    run_id: str = ""
    event_type: str = ""
    include_missing_refs: bool = True
    limit: int = 50


@dataclass(frozen=True)
class _ControlPlaneResultParts:
    workspace: Path
    options: MemoryControlPlaneQueryOptions
    daily_events: list[dict[str, Any]]
    task_run_refs: list[dict[str, Any]]
    compact_applies: list[dict[str, Any]]
    tool_outputs: list[dict[str, Any]]


def query_memory_control_plane(root: str | Path, options: MemoryControlPlaneQueryOptions) -> dict[str, Any]:
    workspace = Path(root)
    daily_events = _limited(_matching_records(_daily_events(workspace, options), options), options.limit)
    compact_applies = _limited(_matching_records(_compact_applies(workspace), options), options.limit)
    tool_outputs = _limited(_tool_outputs(workspace, options), options.limit)
    task_run_refs = _limited(_task_run_refs(daily_events, options), options.limit)
    return _result_payload(
        _ControlPlaneResultParts(workspace, options, daily_events, task_run_refs, compact_applies, tool_outputs)
    )


def _result_payload(parts: _ControlPlaneResultParts) -> dict[str, Any]:
    return {
        "version": CONTROL_PLANE_QUERY_SCHEMA.version,
        "schema": runtime_memory_schema_payload(CONTROL_PLANE_QUERY_SCHEMA),
        "ok": True,
        "workspace_root": str(parts.workspace),
        "scope": _scope_payload(parts.options),
        "daily_events": parts.daily_events,
        "task_run_refs": parts.task_run_refs,
        "compact_applies": parts.compact_applies,
        "tool_outputs": parts.tool_outputs,
        "counts": {
            "daily_events": len(parts.daily_events),
            "task_run_refs": len(parts.task_run_refs),
            "compact_applies": len(parts.compact_applies),
            "tool_outputs": len(parts.tool_outputs),
        },
    }


def _daily_events(workspace: Path, options: MemoryControlPlaneQueryOptions) -> list[dict[str, Any]]:
    paths = [workspace / "daily" / options.date / "events.jsonl"] if options.date else _daily_event_paths(workspace)
    return _read_many_jsonl(paths)


def _daily_event_paths(workspace: Path) -> list[Path]:
    return sorted((workspace / "daily").glob("*/events.jsonl"))


def _compact_applies(workspace: Path) -> list[dict[str, Any]]:
    return _read_jsonl(workspace / "memory_archive" / "compact_applies" / "ledger.jsonl")


# LLM: 通用控制面的嵌套scope、坏行投影及顺序不变；无安全run/task条件时完整解析，不提前截断读取。
# 函数用途: 共用唯一索引读取器返回已匹配的控制面工具记录，不累积不相关历史。
def _tool_outputs(workspace: Path, options: MemoryControlPlaneQueryOptions | None = None) -> list[dict[str, Any]]:
    options = options or MemoryControlPlaneQueryOptions(limit=0)
    prescreen = _tool_ref_prescreen_pattern((options.run_id or options.task_id,))
    rows: list[dict[str, Any]] = []
    for path in tool_output_index_paths_for_lookup(workspace):
        rows.extend(record for number, text in iter_prescreened_tool_index_lines(path, prescreen, universal_newlines=True)
                    if _matches_scope(record := _decode_line(path, number, text), options))
    return rows


def _task_run_refs(
    daily_events: list[dict[str, Any]], options: MemoryControlPlaneQueryOptions
) -> list[dict[str, Any]]:
    refs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for event in daily_events:
        ref = _task_run_ref(event, options.include_missing_refs)
        if ref:
            refs_by_key[(ref["task_id"], ref["run_id"])] = ref
    return list(refs_by_key.values())


def _task_run_ref(event: dict[str, Any], include_missing_refs: bool) -> dict[str, Any]:
    refs = event.get("refs") if isinstance(event.get("refs"), dict) else {}
    missing_refs = _missing_refs(refs)
    if missing_refs and not include_missing_refs:
        return {}
    return {
        "version": CONTROL_PLANE_TASK_RUN_REF_SCHEMA.version,
        "schema": runtime_memory_schema_payload(CONTROL_PLANE_TASK_RUN_REF_SCHEMA),
        "task_id": str(event.get("task_id") or ""),
        "run_id": str(event.get("run_id") or ""),
        "status": str(event.get("status") or ""),
        "progress": event.get("progress", 0.0),
        "summary": str(event.get("summary") or ""),
        "refs": dict(refs),
        "missing_refs": missing_refs,
    }


def _matching_records(
    records: list[dict[str, Any]], options: MemoryControlPlaneQueryOptions
) -> list[dict[str, Any]]:
    return [record for record in records if _matches_scope(record, options)]


def _matches_scope(record: dict[str, Any], options: MemoryControlPlaneQueryOptions) -> bool:
    return (
        _matches_value(_record_value(record, "task_id"), options.task_id)
        and _matches_value(_record_value(record, "run_id"), options.run_id)
        and _matches_value(str(record.get("event_type") or record.get("kind") or ""), options.event_type)
    )


def _record_value(record: dict[str, Any], key: str) -> str:
    scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
    return str(record.get(key) or scope.get(key) or "")


def _matches_value(actual: str, expected: str) -> bool:
    return not expected or actual == expected


def _scope_payload(options: MemoryControlPlaneQueryOptions) -> dict[str, Any]:
    return {
        "date": options.date,
        "task_id": options.task_id,
        "run_id": options.run_id,
        "event_type": options.event_type,
        "include_missing_refs": options.include_missing_refs,
        "limit": options.limit,
    }


def _missing_refs(refs: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for key, value in refs.items():
        text = str(value or "")
        if text and _looks_like_path(text) and not Path(text).exists():
            missing.append(str(key))
    return missing


def _looks_like_path(value: str) -> bool:
    return "/" in value or "\\" in value or value.endswith((".json", ".jsonl", ".md"))


def _read_many_jsonl(paths: list[Path]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        rows.extend(_read_jsonl(path))
    return rows


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    # 顺序必须是"先按 LF 切记录、再 enumerate"：把 enumerate 交给 jsonl_lines 会丢掉行号语义并直接报错。
    # JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
    for line_number, line in enumerate(jsonl_lines(path.read_text(encoding="utf-8")), start=1):
        if line.strip():
            rows.append(_decode_line(path, line_number, line))
    return rows


def _decode_line(path: Path, line_number: int, line: str) -> dict[str, Any]:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        return _decode_error(path, line_number, exc)
    return payload if isinstance(payload, dict) else _decode_error(path, line_number, None)


def _decode_error(path: Path, line_number: int, exc: json.JSONDecodeError | None) -> dict[str, Any]:
    return {
        "version": CONTROL_PLANE_DECODE_ERROR_SCHEMA.version,
        "schema": runtime_memory_schema_payload(CONTROL_PLANE_DECODE_ERROR_SCHEMA),
        "kind": "control_plane_decode_error",
        "path": str(path),
        "line_number": line_number,
        "error": str(exc) if exc else "JSONL row is not an object",
    }


def _limited(records: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    return records[:limit] if limit > 0 else records


# LLM: 有任务范围时只补这批事件的提示；仅凭运行编号查询的读者仍查全部历史。
#   两种范围都按同一文件顺序、行序和 _record_value/_matches_scope 匹配，每个运行只取前 N 条。
#   读取失败（OSError/UnicodeDecodeError）与旧路径一样向上抛出：旧路径每个 run 的独立查询都会在同一个
#   坏文件处失败，所以这里抛出即代表"每个 run 各得一条同类型读取错误"。
#   错误合同（mc4-1302，3a 已接受的有意变化）：本读取器只依赖工具输出索引，不再整读
#   daily/*/events.jsonl 与 memory_archive/compact_applies/ledger.jsonl；这两个无关账本损坏（非法
#   UTF-8）时旧路径会给每个 run 报 UnicodeDecodeError、curator 可能因 load_errors 拒绝整批输入，
#   新路径照常返回工具引用。这是行为改进，不是等价修改。
# 函数用途: 按 run_id 集合批量读取工具输出索引里的匹配行（只读元数据，不读 artifact 正文）。
def query_tool_output_refs_for_runs(
    root: str | Path,
    *,
    run_ids: tuple[str, ...],
    limit_per_run: int,
    tasks: Collection[tuple[str, str]] | None = None,
    conversation_root: Path | None = None,
) -> dict[str, Any]:
    workspace = Path(root)
    collected: dict[str, list[dict[str, Any]]] = {run_id: [] for run_id in run_ids}
    options_by_run = {
        run_id: MemoryControlPlaneQueryOptions(run_id=run_id, limit=limit_per_run)
        for run_id in run_ids
    }
    prescreen = _tool_ref_prescreen_pattern(run_ids)
    missing = set()
    if tasks is None:
        paths = tool_output_index_paths_for_lookup(workspace)
    else:
        from ..user_space.home_indexes import read_current_task_refs

        task_ids = {task for task, _ in tasks}
        bound = bound_tool_indexes(workspace, task_ids, read_refs=read_current_task_refs,
                                   conversation_root=conversation_root)
        missing = task_ids - bound.keys()
        paths = tool_output_index_paths_for_tasks(workspace, tasks, bound_indexes=bound)
    primary = tool_output_root(step_real_path(workspace.expanduser()))
    literals = frozenset(run_id.strip() for run_id in collected)
    for path in paths:
        if path.parent == primary:
            rows = _verified_owner_run_rows(workspace, path, literals)
            if rows is not None:
                for record in rows:
                    _collect_matching_record(record, collected, options_by_run)
                continue
        _collect_tool_output_rows(path, collected, options_by_run, prescreen)
    if missing:
        return {"ok": False, "status": "partial", "error_code": "TOOL_INDEX_LOCATION_INCOMPLETE",
                "unlocated_task_ids": sorted(missing), "tool_outputs_by_run": collected}
    return {"ok": True, "tool_outputs_by_run": collected}


# 函数用途: 会话链接和定位库都只是提示，按本户规范目录和真实任务状态确认归属。
def _verified_index(scope, task_id, candidate):
    from ..conversation.task_locator import _read_candidate

    if not isinstance(candidate, str) or not candidate:
        return None
    try:
        folder, _, _reason = _read_candidate(scope, candidate, task_id)
    # keep: 过深的坏状态只影响本任务，不能让后面的定位项停止核验。
    except RecursionError:
        return None
    if folder is None or canonical_task_root(scope.owner_root, folder) is None:
        return None
    return task_tool_output_index(scope.owner_root, folder)


# 函数用途: 直接读取本户指定任务的关联，不列会话、任务或日期目录。
def _linked_index(scope, root, task_id):
    from ..common.opaque_id import validate_opaque_id

    try:
        name = validate_opaque_id(task_id, kind="task_id") + ".json"
        path = root / "tasks" / name
        if not path.is_relative_to(scope.owner_root) or not path.is_file():
            return None
        raw = read_bytes_beneath(scope.owner_root, path.relative_to(scope.owner_root).parts)
        if raw is None:
            return None
        link = json.loads(raw)
        if isinstance(link, dict) and link.get("task_id") == task_id:
            return _verified_index(scope, task_id, link.get("task_path"))
    # keep: 单条关联损坏时只查该任务的位置投影，不能拿损坏的路径读工具记录。
    except (ValueError, OSError, RecursionError) as exc:
        logging.getLogger(__name__).warning("TOOL_INDEX_LINK_UNREADABLE task=%s error=%s", task_id, type(exc).__name__)
    return None


def _task_link_roots(scope, conversation_root=None):
    from ..user_space.managed_dispatch_recovery import (
        canonical_conversation_root,
        legacy_conversation_root,
    )

    home = SimpleNamespace(home_dir=scope.owner_root, workspace_dir=scope.owner_root / "workspace")
    return dict.fromkeys((conversation_root, canonical_conversation_root(home), legacy_conversation_root(home)))


def tool_index_source_revision(scope):
    """每户只看一次发布源、定位库和会话目录。只用代次安排复查，不据此认领任何调用。"""
    import hashlib

    from ..common.cache_freshness import cache_stat_signature, wal_stat_signature
    from ..common.tool_output_paths import TOOL_OUTPUT_SEALED_MANIFEST_NAME

    primary = tool_output_root(scope.owner_root)
    wal = scope.projection.with_name(scope.projection.name + "-wal")
    paths = (scope.source, scope.projection, wal, primary / TOOL_OUTPUT_SEALED_MANIFEST_NAME,
             scope.owner_root / "runs", *(root / "tasks" for root in _task_link_roots(scope) if root is not None))
    stamps = []
    for path in paths:
        try:
            stamps.append((wal_stat_signature if path == wal else cache_stat_signature)(path.lstat()))
        # absent: 尚未创建的发布源或定位库也有确定状态，首次出现时必须换代。
        except FileNotFoundError:
            stamps.append(None)
    return hashlib.sha256(repr(stamps).encode("ascii")).hexdigest()


def _bound_run_indexes(scope, missing, run_folders, indexes, invalid):
    from ..user_space import packed_runs_present, read_packed_run_files

    # 缺散件时整批共用一个月包快照筛出有状态的候选，不能每个空日期都打开一次库。
    packed = packed_runs_present(scope.owner_root)
    archived = {}
    for task_id in missing:
        for folder in run_folders(task_id):
            check_tool_output_index_deadline()
            state = folder / "work/state.json"
            if not state.is_file():
                if packed:
                    archived[state] = task_id
                continue
            if (path := _verified_index(scope, task_id, str(folder))) is not None:
                indexes[task_id] = path
                break
            invalid.add(task_id)
    if archived:
        for state in read_packed_run_files(archived):
            check_tool_output_index_deadline()
            task_id = archived[state]
            if task_id not in indexes:
                path = _verified_index(scope, task_id, str(state.parent.parent))
                if path is None:
                    invalid.add(task_id)
                else:
                    indexes[task_id] = path


# 函数用途: 一批共用定位快照，仅点查未命中会话关联的任务，不启动旧工作区目录扫描。
def bound_tool_indexes(owner_home, task_ids, *, read_refs, conversation_root=None, run_folders=None, invalid=None):
    from ..user_space.home_indexes import task_ref_lookup_scope

    indexes = {}
    invalid = set() if invalid is None else invalid
    if not task_ids:
        return indexes
    try:
        scope = task_ref_lookup_scope(owner_home)
        roots = _task_link_roots(scope, conversation_root)
        for task_id in task_ids:
            check_tool_output_index_deadline()
            for root in roots:
                if root is not None and (path := _linked_index(scope, root, task_id)) is not None:
                    indexes[task_id] = path
                    break
        missing = task_ids - indexes.keys()
        if not missing:
            return indexes
        candidates = read_refs(scope, missing)
        # 到这里定位事务已经关闭，逐项核验状态、属主与索引文件不占用数据库快照。
        for task_id, result in (candidates or {}).items():
            check_tool_output_index_deadline()
            if len(result["paths"]) == 1:
                path = _verified_index(scope, task_id, result["paths"][0])
                if path is not None:
                    indexes[task_id] = path
            if result["paths"] and task_id not in indexes:
                invalid.add(task_id)
        if run_folders is not None:
            # 调度工具可在首次发布任务路径前收尾。原工作区和整目录月包都有同一份任务身份。
            _bound_run_indexes(scope, missing - indexes.keys() - invalid, run_folders, indexes, invalid)
    # keep: 定位库不可读时保留已经核实的任务，未核实的轮次留在待办。
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        logging.getLogger(__name__).warning("TOOL_INDEX_LOCATOR_UNREADABLE error=%s", type(exc).__name__)
        invalid.update(set(task_ids) - indexes.keys())
    return indexes


# LLM: Curator 的桶与截断规则不变，逐行读取、UTF-8 和保守预筛交给 Compact 也使用的唯一读取器。
# 函数用途: 把一个工具输出索引文件的匹配行收进各 run 的桶里。
def _collect_tool_output_rows(
    path: Path,
    collected: dict[str, list[dict[str, Any]]],
    options_by_run: dict[str, MemoryControlPlaneQueryOptions],
    prescreen: re.Pattern[bytes] | None,
) -> None:
    for line_number, text in iter_prescreened_tool_index_lines(path, prescreen):
        record = _decode_line(path, line_number, text)
        _collect_matching_record(record, collected, options_by_run)


# LLM: 归属判断复用控制面同一套语义：先按 _record_value 找候选 run（顶层或 scope），再走 _matches_scope
#   完整确认（批量契约里 task_id/event_type 为空，不额外筛）；桶满后不再收集——等价于旧路径
#   "先全量过滤、再取前 N 条"的截断结果（超限行既不处理也不报错）。
# 函数用途: 把一条已解析记录收进匹配 run 的桶（若未满）。
def _collect_matching_record(
    record: dict[str, Any],
    collected: dict[str, list[dict[str, Any]]],
    options_by_run: dict[str, MemoryControlPlaneQueryOptions],
) -> None:
    record_run = _record_value(record, "run_id")
    options = options_by_run.get(record_run)
    if options is None:
        return
    bucket = collected[record_run]
    if options.limit > 0 and len(bucket) >= options.limit:
        return
    if not _matches_scope(record, options):
        return
    bucket.append(record)


__all__ = [
    "MemoryControlPlaneQueryOptions",
    "iter_prescreened_tool_index_lines",
    "query_memory_control_plane",
    "query_tool_output_refs_for_runs",
]
