# LLM: apply保持原非破坏性落盘与自检；只迁移新输入默认actor，不改历史metadata或v1。
# 模块用途: 将压缩计划保存为恢复产物与账本，保留原归档和快照。
from __future__ import annotations

from ...common.json_io import (
    _sync_parent_directory,
    append_private_jsonl_records_unlocked,
    appended_file_stat,
    ensure_durable_private_dir,
    locked_json_path,
    write_private_text_file_atomic,
)
from ..compact_state_run_intent import (
    compaction_state_payload,
    positive_int,
)

"""non-destructive memory compact apply records.

Human version:
This module turns a dry-run compact plan into durable apply artifacts. It does
not delete or rewrite raw archive files, snapshots, token ledgers, task files,
or artifacts. The first apply step only materializes a compact context and a
self-check report so later resume/apply stages have a trustworthy boundary.
"""

import hashlib
import json
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path
from typing import Any, BinaryIO

from ...common.nofollow_fs import (
    NoFollowPathError,
    _portable_path,
    _supports_dir_fd,
    open_private_regular,
    open_readonly_file_beneath,
    private_file_parts,
)
from ...common.tool_output_paths import RunPackReadError, tool_output_index_paths_for_lookup
from ...common.value_parsing import sequence_strings
from ...contracts.errors import error_contract
from ..compact import MemoryCompactPlanOptions, build_memory_compact_plan
from ..compact_context_bundle import (
    compact_context_bundle_match,
    compact_context_bundle_summary,
    context_bundle_match_allows_attach,
    load_main_context_bundle_ref,
    main_context_bundle_source_refs,
)
from ..compact_gate_bridge import evaluate_pre_compaction_state
from ..compact_state import (
    CompactionStateRequest,
    build_compaction_state,
    render_compaction_handoff_summary,
)
from ..compact_tool_output_refs import tool_source_refs
from ..schema import (
    RuntimeMemorySchemaOptions,
    runtime_memory_schema_payload,
)
from .work_state import (
    WorkStateSnapshotRequest,
    build_work_state_snapshot,
    incomplete_task_location,
    restore_refs_summary,
    work_state_summary,
)

COMPACT_APPLY_SCHEMA = RuntimeMemorySchemaOptions("compact_apply")
COMPACT_APPLY_BUNDLE_SCHEMA = RuntimeMemorySchemaOptions("compact_apply_bundle")
COMPACT_APPLY_LEDGER_SCHEMA = RuntimeMemorySchemaOptions("compact_apply_ledger")
COMPACT_RESTORE_REFS_SCHEMA = RuntimeMemorySchemaOptions("compact_apply_restore_refs")
COMPACT_SELF_CHECK_SCHEMA = RuntimeMemorySchemaOptions("compact_apply_self_check")
COMPACT_SELF_CHECK_FAILURE_SCHEMA = RuntimeMemorySchemaOptions("compact_apply_self_check_failure")
COMPACT_TOOL_INDEX_INCOMPLETE = "COMPACT_TOOL_INDEX_INCOMPLETE"


class IncompleteCompactSources(ValueError):
    """来源未核实或原窗口失效；不得把已有片段当完整来源。"""

    def __init__(self, reason: str, *, source_error: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.source_error = source_error


# LLM: 默认actor标识新入口，显式传入值原样保留；仅apply_memory_compact负责落盘。
# 类用途: 收集非破坏性压缩apply的输入。
@dataclass(frozen=True)
class MemoryCompactApplyOptions:
    """Bundle inputs for non-destructive compact apply."""

    plan_options: MemoryCompactPlanOptions
    actor: str = "my-agent memory compact"
    main_context_bundle_ref: str = ""
    main_context_bundle_ref_explicit: bool = False
    runtime_owner: tuple[str, str] | None = None


@dataclass(frozen=True)
class _ApplyMetadataBuildRequest:
    plan: dict[str, Any]
    options: MemoryCompactApplyOptions
    event_id: str
    now: str
    paths: dict[str, Path]
    lineage: dict[str, Any]
    run_scope_id: str


@dataclass(frozen=True)
class _PrepareApplyMetadataRequest:
    workspace: Path
    plan: dict[str, Any]
    options: MemoryCompactApplyOptions
    now: str


@dataclass(frozen=True)
class CompactApplyLineageRequest:
    ledger_path: Path
    plan_id: str
    apply_id: str
    metadata_ref: str
    apply_bundle_ref: str
    run_scope_id: str | None = None


@dataclass(frozen=True)
class CompactApplyFinalizeRequest:
    """Bundle final compact apply validation and ledger-write inputs."""

    payload: dict[str, Any]
    plan: dict[str, Any]
    paths: dict[str, Path]
    now: str
    restore_refs: dict[str, Any]
    work_state: dict[str, Any]
    apply_bundle: dict[str, Any]


def apply_memory_compact(root: str | Path, options: MemoryCompactApplyOptions) -> dict[str, Any]:
    workspace = Path(root)
    plan = build_memory_compact_plan(workspace, options.plan_options)
    directory = _compact_apply_directory(workspace, plan)
    ensure_durable_private_dir(directory)
    # 仅串行同一 scope 的前驱选择与发布，计划扫描留在锁外。
    with locked_json_path(directory / "ledger.jsonl"):
        return _apply_planned_compact(workspace, plan, options)


def _apply_planned_compact(workspace: Path, plan: dict[str, Any], options: MemoryCompactApplyOptions) -> dict[str, Any]:
    now = _utc_now()
    paths, payload = _prepare_apply_metadata(_PrepareApplyMetadataRequest(workspace, plan, options, now))
    context = render_compact_context_markdown(payload, plan)
    restore_refs, work_state, _, _ = _write_apply_state_documents(
        plan, payload, paths, now, context=context, scoped_activity_reader=options.plan_options.scoped_activity_reader,
    )
    apply_bundle = apply_bundle_payload(payload, restore_refs, work_state, paths)
    _write_json(paths["apply_bundle_json"], apply_bundle)
    _finalize_apply_payload_unlocked(
        CompactApplyFinalizeRequest(payload, plan, paths, now, restore_refs, work_state, apply_bundle)
    )
    return payload


def _prepare_apply_metadata(request: _PrepareApplyMetadataRequest) -> tuple[dict[str, Path], dict[str, Any]]:
    plan = request.plan
    workspace = request.workspace
    options = request.options
    plan_id = compact_apply_plan_id(plan)
    run_scope_id = _compact_run_scope_id(plan)
    apply_id = _unique_apply_id(workspace, plan, plan_id, request.now)
    paths = _apply_paths(workspace, apply_id, plan)
    lineage = build_compact_apply_lineage(
        CompactApplyLineageRequest(
            ledger_path=paths["ledger_jsonl"],
            plan_id=plan_id,
            apply_id=apply_id,
            metadata_ref=str(paths["metadata_json"]),
            apply_bundle_ref=str(paths["apply_bundle_json"]),
            run_scope_id=run_scope_id,
        )
    )
    main_context_bundle = load_main_context_bundle_ref(workspace, options.main_context_bundle_ref)
    payload = _metadata_payload(_ApplyMetadataBuildRequest(plan, options, apply_id, request.now, paths, lineage, run_scope_id))
    _attach_main_context_bundle(payload, main_context_bundle, plan)
    return paths, payload


def _write_apply_state_documents(
    plan: dict[str, Any],
    payload: dict[str, Any],
    paths: dict[str, Path],
    now: str,
    *,
    context: str,
    scoped_activity_reader=None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    packed_tool_sources: set[tuple[str, ...]] = set()
    restore_refs = restore_refs_payload(payload, plan, paths, now, packed_tool_sources=packed_tool_sources)
    # 当前回合的日文件 refs 只作精确恢复定位；旧工作状态 reader 不得为推断正文重新整读日历史。
    state_refs = restore_refs
    if plan.get("source_scope", {}).get("mode") == "current_turn":
        state_refs = {**restore_refs, "source_refs": {**restore_refs["source_refs"], "archive_files": []}}
    work_state = build_work_state_snapshot(
        WorkStateSnapshotRequest(plan, state_refs, paths, now, payload["apply_id"], payload["plan_id"],
                                 scoped_activity_reader, frozenset(packed_tool_sources))
    )
    source_error = incomplete_task_location(work_state)
    # 可续扫的位置投影只限制本次事实覆盖；不可恢复的来源错误仍禁止发布。
    if source_error and not source_error.get("recheck"):
        raise IncompleteCompactSources(
            f"{source_error['error_code']}: task_id={source_error['task_id']} "
            f"reason={source_error['reason']} error_type={source_error.get('error_type', '')} "
            f"effect_outcome={source_error['effect_outcome']}。{source_error['next_action']}",
            source_error=source_error,
        )
    _write_text(paths["context_md"], context)
    _write_json(paths["restore_refs_json"], restore_refs)
    _write_json(paths["work_state_snapshot_json"], work_state)
    compaction_state = build_compaction_state(CompactionStateRequest(payload, restore_refs, work_state, paths))
    handoff_summary = render_compaction_handoff_summary(compaction_state)
    _write_json(paths["compaction_state_json"], compaction_state)
    _write_text(paths["handoff_summary_md"], handoff_summary)
    payload["compaction_state"] = compaction_state
    payload["handoff_summary"] = handoff_summary
    return restore_refs, work_state, compaction_state, handoff_summary


def _apply_paths(workspace: Path, event_id: str, plan: dict[str, Any]) -> dict[str, Path]:
    directory = _compact_apply_directory(workspace, plan)
    global_directory = workspace / "memory_archive" / "compact_applies"
    return {
        "directory": directory,
        "context_md": directory / f"{event_id}.md",
        "compaction_state_json": directory / f"{event_id}.compaction_state.json",
        "handoff_summary_md": directory / f"{event_id}.handoff.md",
        "metadata_json": directory / f"{event_id}.json",
        "apply_bundle_json": directory / f"{event_id}.apply_bundle.json",
        "restore_refs_json": directory / f"{event_id}.restore_refs.json",
        "work_state_snapshot_json": directory / f"{event_id}.work_state_snapshot.json",
        "self_check_json": directory / f"{event_id}.self_check.json",
        "failed_self_check_json": directory / f"{event_id}.self_check_failed.json",
        "ledger_jsonl": directory / "ledger.jsonl",
        "global_ledger_jsonl": global_directory / "ledger.jsonl",
    }


def _metadata_payload(request: _ApplyMetadataBuildRequest) -> dict[str, Any]:
    plan = request.plan
    return {
        "version": COMPACT_APPLY_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_APPLY_SCHEMA),
        "ok": True,
        "mode": "apply",
        "dry_run": False,
        "event_id": request.event_id,
        "apply_id": request.event_id,
        "plan_id": compact_apply_plan_id(plan),
        "event_type": "memory_compact_apply",
        "compact_status": "applied_non_destructive",
        "workspace_root": plan["workspace_root"],
        "scope": plan["scope"],
        "run_scope_id": request.run_scope_id,
        **({"runtime_owner": list(request.options.runtime_owner)} if request.options.runtime_owner else {}),
        "source_plan": _source_plan(plan),
        "refs": compact_apply_refs(request.paths),
        "lineage": dict(request.lineage),
        "actor": request.options.actor,
        "main_context_bundle_ref_explicit": bool(request.options.main_context_bundle_ref_explicit),
        "created_at": request.now,
        "content_preserved": True,
        "restore_ready": True,
    }


def _source_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_scope": dict(plan.get("source_scope", {})),
        "archive_receipt_known": plan["archive"].get("receipt_known"),
        "current_append_complete": plan["archive"].get("current_append_complete"),
        "archive_record_count": plan["archive"]["record_count"],
        "archive_file_count": plan["archive"]["file_count"],
        "snapshot_file_count": plan["snapshots"]["file_count"],
        "token_ledger_count": plan["tokens"]["ledger_count"],
        "estimated_compactable_bytes": plan["estimated_compactable_bytes"],
        "risks": list(plan["risks"]),
        "recommended_actions": list(plan["recommended_actions"]),
        "plan_id": compact_apply_plan_id(plan),
        "scope_hash": compact_scope_hash(plan),
        "candidate_counts": compact_candidate_counts(plan),
        "risk_level": compact_risk_level(plan),
    }


def _attach_main_context_bundle(payload: dict[str, Any], main_context_bundle: dict[str, Any], plan: dict[str, Any]) -> None:
    match = compact_context_bundle_match(
        plan.get("scope", {}),
        main_context_bundle,
        explicit=bool(payload.get("main_context_bundle_ref_explicit")),
    )
    payload["main_context_bundle_match"] = match
    if not context_bundle_match_allows_attach(match):
        load_error = main_context_bundle.get("load_error")
        if isinstance(load_error, dict) and load_error:
            payload["main_context_bundle"] = compact_context_bundle_summary(main_context_bundle)
            return
        payload["main_context_bundle"] = compact_context_bundle_summary({**main_context_bundle, "ref": "", "loaded": False})
        return
    payload["main_context_bundle"] = compact_context_bundle_summary(main_context_bundle)
    ref = str(main_context_bundle.get("ref", "") or "")
    if ref:
        payload["refs"]["main_context_bundle"] = ref


def compact_apply_plan_id(plan: dict[str, Any]) -> str:
    return "plan-" + _sha256_json(_identity_payload(plan))[:16]


def compact_apply_id(plan_id: str, now: str) -> str:
    return "apply-" + plan_id.removeprefix("plan-") + "-" + _safe_time_segment(now)


def compact_scope_hash(plan: dict[str, Any]) -> str:
    return _sha256_json({"workspace_root": plan["workspace_root"], "scope": plan["scope"]})[:16]


def compact_candidate_counts(plan: dict[str, Any]) -> dict[str, int]:
    return {
        "archive_records": int(plan["archive"]["record_count"]),
        "archive_files": int(plan["archive"]["file_count"]),
        "snapshot_files": int(plan["snapshots"]["file_count"]),
        "token_ledgers": int(plan["tokens"]["ledger_count"]),
    }


def compact_risk_level(plan: dict[str, Any]) -> str:
    if plan["risks"]:
        return "medium"
    if int(plan["snapshots"].get("invalid_count", 0) or 0) or int(plan["tokens"].get("invalid_count", 0) or 0):
        return "medium"
    return "low"


def compact_apply_refs(paths: dict[str, Path]) -> dict[str, str]:
    return {
        "compact_context": str(paths["context_md"]),
        "compaction_state": str(paths["compaction_state_json"]),
        "handoff_summary": str(paths["handoff_summary_md"]),
        "metadata": str(paths["metadata_json"]),
        "apply_bundle": str(paths["apply_bundle_json"]),
        "restore_refs": str(paths["restore_refs_json"]),
        "work_state_snapshot": str(paths["work_state_snapshot_json"]),
        "post_compact_self_check": str(paths["self_check_json"]),
        "self_check_failure": str(paths["failed_self_check_json"]),
        "apply_ledger": str(paths["ledger_jsonl"]),
        "global_apply_ledger": str(paths.get("global_ledger_jsonl", paths["ledger_jsonl"])),
    }


def restore_refs_payload(payload: dict[str, Any], plan: dict[str, Any], paths: dict[str, Path], now: str, *,
                         packed_tool_sources: set[tuple[str, ...]] | None = None) -> dict[str, Any]:
    window = {}
    if plan.get("source_scope", {}).get("mode") == "current_turn":
        bundle = payload.get("main_context_bundle", {})
        marks = bundle.get("tool_index_marks")
        if (payload.get("main_context_bundle_match", {}).get("status") == "no_context_bundle"
                and not bundle.get("ref") and not bundle.get("loaded") and not bundle.get("load_error")):
            # 未声明来源的旧宿主只携当前事实，不发现索引；未知不能投影成已读完。
            window = {"index_paths": (), "marks": {}}
        elif (not bundle.get("loaded") or bundle.get("tool_index_sources_complete") is not True
                or not isinstance(marks, dict) or not marks
                or any(value and bundle.get("scope", {}).get(key) != value
                       for key, value in plan["scope"].items() if key in {"request_id", "run_id", "task_id"})):
            raise IncompleteCompactSources("incomplete_tool_index_sources")
        else:
            window = {"index_paths": tuple(Path(key) for key in marks), "marks": marks,
                      "modified_since_ns": bundle.get("tool_index_since_ns")}
    result = {
        "version": COMPACT_RESTORE_REFS_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_RESTORE_REFS_SCHEMA),
        "event_type": "compact_apply_restore_refs",
        "apply_id": payload["apply_id"],
        "plan_id": payload["plan_id"],
        "workspace_root": plan["workspace_root"],
        "scope": plan["scope"],
        "created_at": now,
        "lineage": dict(payload.get("lineage", {})),
        "source_scope": dict(plan.get("source_scope", {})),
        "source_refs": _source_refs(plan, packed_tool_sources=packed_tool_sources, **window),
        "apply_refs": compact_apply_refs(paths),
        "content_preserved": True,
    }
    if window:
        result["source_scope"]["tool_index_coverage"] = "validated_window" if window["index_paths"] else "unknown"
    result["source_refs"]["context_bundles"] = main_context_bundle_source_refs(payload.get("main_context_bundle", {}))
    return result


def apply_bundle_payload(
    payload: dict[str, Any], restore_refs: dict[str, Any], work_state: dict[str, Any], paths: dict[str, Path]
) -> dict[str, Any]:
    return {
        "version": COMPACT_APPLY_BUNDLE_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_APPLY_BUNDLE_SCHEMA),
        "event_id": payload["event_id"],
        "apply_id": payload["apply_id"],
        "plan_id": payload["plan_id"],
        "event_type": "compact_apply_bundle",
        "compact_status": payload["compact_status"],
        "workspace_root": payload["workspace_root"],
        "scope": payload["scope"],
        "refs": dict(payload.get("refs", compact_apply_refs(paths))),
        "lineage": dict(payload.get("lineage", {})),
        "main_context_bundle_match": dict(payload.get("main_context_bundle_match", {})),
        "compaction_state": compaction_state_payload(payload.get("compaction_state", {})),
        "restore_refs_summary": restore_refs_summary(restore_refs),
        "work_state_summary": work_state_summary(work_state),
        "resume_focus": _resume_focus_summary(work_state),
        "main_context_bundle": compact_context_bundle_summary(payload.get("main_context_bundle", {})),
        "restore_steps": _restore_steps(),
        "content_preserved": True,
    }


def ledger_record(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": COMPACT_APPLY_LEDGER_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_APPLY_LEDGER_SCHEMA),
        "event_id": payload["event_id"],
        "apply_id": payload["apply_id"],
        "plan_id": payload["plan_id"],
        "event_type": payload["event_type"],
        "compact_status": payload["compact_status"],
        "workspace_root": payload["workspace_root"],
        "scope": payload["scope"],
        "refs": payload["refs"],
        "lineage": dict(payload.get("lineage", {})),
        "compaction_state": compaction_state_payload(payload.get("compaction_state", {})),
        "main_context_bundle_match": dict(payload.get("main_context_bundle_match", {})),
        "created_at": payload["created_at"],
        "content_preserved": payload["content_preserved"],
        "restore_ready": bool(payload.get("restore_ready") and payload.get("ok") is True),
    }


def render_compact_context_markdown(payload: dict[str, Any], plan: dict[str, Any]) -> str:
    source = payload["source_plan"]
    return (
        "# Memory Compact Context\n\n"
        f"- event_id: {payload['event_id']}\n"
        f"- compact_status: {payload['compact_status']}\n"
        f"- workspace_root: {payload['workspace_root']}\n"
        f"- archive_records: {source['archive_record_count']}\n"
        f"- snapshots: {source['snapshot_file_count']}\n"
        f"- token_ledgers: {source['token_ledger_count']}\n"
        f"- main_context_bundle: {payload.get('refs', {}).get('main_context_bundle', '') or '-'}\n"
        f"- estimated_compactable_bytes: {source['estimated_compactable_bytes']}\n"
        "- content_preserved: true\n\n"
        "## Scope\n\n"
        f"{json.dumps(plan['scope'], ensure_ascii=False, sort_keys=True)}\n\n"
        "## Risks\n\n"
        f"{_bullet_lines(source['risks'])}\n\n"
        "## Recovery Rule\n\n"
        "Use this context as the compact entrypoint, then verify against raw/hook archives, "
        "compression snapshots, token ledgers, and task/run workspaces before trusting a resumed answer.\n"
    )


def build_compact_apply_lineage(request: CompactApplyLineageRequest) -> dict[str, Any]:
    with closing(_committed_scope_records(request.ledger_path, request.run_scope_id)) as records:
        previous = next(records, {})
    previous_lineage = previous.get("lineage", {}) if isinstance(previous.get("lineage"), dict) else {}
    previous_cycle = positive_int(previous_lineage.get("cycle_index"))
    if previous and previous_cycle == 0:
        previous_cycle = sum(1 for _ in _committed_scope_records(request.ledger_path, request.run_scope_id))
    refs = previous.get("refs", {}) if isinstance(previous.get("refs"), dict) else {}
    previous_apply_id = str(previous.get("apply_id") or "")
    return {
        "schema_version": 1,
        "status": "continued" if previous_apply_id else "root",
        "plan_id": request.plan_id,
        "current_apply_id": request.apply_id,
        "current_metadata_ref": request.metadata_ref,
        "current_apply_bundle_ref": request.apply_bundle_ref,
        "cycle_index": previous_cycle + 1 if previous_apply_id else 1,
        "previous_apply_id": previous_apply_id,
        "previous_metadata_ref": str(refs.get("metadata") or ""),
        "previous_apply_bundle_ref": str(refs.get("apply_bundle") or ""),
        "content_preserved": True,
    }


def _finalize_apply_payload_unlocked(request: CompactApplyFinalizeRequest) -> None:
    _attach_compaction_gate(request.payload, request.restore_refs, request.work_state)
    self_check = _attach_self_check(request)
    request.payload["post_compact_self_check"] = self_check
    request.payload["restore_refs"] = request.restore_refs
    request.payload["work_state_snapshot"] = request.work_state
    request.payload["apply_bundle"] = request.apply_bundle
    _write_json(request.paths["self_check_json"], self_check)
    # 新记录最后原子发布 metadata。崩溃留下的未发布行不可成为下一次的前驱。
    record = ledger_record(request.payload)
    record["metadata_published_last"] = True
    scope_ledger = request.paths["ledger_jsonl"]
    ledger_end = _append_durable_record_unlocked(scope_ledger, record)
    encoded = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    request.payload["scope_ledger_offset"] = ledger_end - len(encoded) - 1
    global_ledger = request.paths["global_ledger_jsonl"]
    if global_ledger != scope_ledger:
        ensure_durable_private_dir(global_ledger.parent)
        with locked_json_path(global_ledger):
            _append_durable_record_unlocked(global_ledger, record)
    _write_json(request.paths["metadata_json"], request.payload)


def _append_durable_record_unlocked(path: Path, record: dict[str, Any]) -> int:
    end: int

    def sync(descriptor, opened):
        nonlocal end
        os.fsync(descriptor)
        end = appended_file_stat(path, opened).st_size

    created = not path.exists()
    append_private_jsonl_records_unlocked(path, [record], verify=sync)
    if created:
        _sync_parent_directory(path)
    return end


def build_self_check_payload(
    plan: dict[str, Any], paths: dict[str, Path], now: str, work_state: dict[str, Any]
) -> dict[str, Any]:
    checks = _self_checks(plan, paths, work_state)
    return {
        "version": COMPACT_SELF_CHECK_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_SELF_CHECK_SCHEMA),
        "ok": all(item["ok"] for item in checks if item["severity"] == "hard"),
        "apply_id": work_state["apply_id"],
        "plan_id": work_state["plan_id"],
        "event_type": "post_compact_self_check",
        "checks": checks,
        "created_at": now,
    }


def build_self_check_failure_payload(
    payload: dict[str, Any], self_check: dict[str, Any], refs: dict[str, str], now: str
) -> dict[str, Any]:
    return {
        "version": COMPACT_SELF_CHECK_FAILURE_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_SELF_CHECK_FAILURE_SCHEMA),
        "ok": False,
        "event_id": payload["event_id"],
        "apply_id": payload["apply_id"],
        "plan_id": payload["plan_id"],
        "event_type": "compact_apply_self_check_failure",
        "compact_status": "blocked_self_check_failed",
        "created_at": now,
        "failed_checks": [item for item in self_check["checks"] if not item["ok"]],
        "refs": refs,
        "content_preserved": True,
    }


# LLM: 两类工具引用共用同一 scope 扫描；归档存在证据仅供原硬门，不改变恢复 schema 或归属。
# 函数用途: 生成压缩恢复来源，一遍读取同时保留小调用和大输出，避免每次压缩重复扫描全部索引。
def _source_refs(plan: dict[str, Any], *, index_paths: Sequence[Path] | None = None,
                 marks: dict[str, list[int]] | None = None,
                 modified_since_ns: int | None = None,
                 packed_tool_sources: set[tuple[str, ...]] | None = None) -> dict[str, list[dict[str, Any]]]:
    automatic = plan.get("source_scope", {}).get("mode") == "current_turn"
    if automatic:
        if index_paths is None or (index_paths and not marks):
            raise IncompleteCompactSources("missing_tool_index_window")
        index_paths = tool_output_index_paths_for_lookup(plan["workspace_root"], index_paths=index_paths)
        before = _validate_tool_index_window(Path(plan["workspace_root"]), index_paths, marks)
    try:
        tools = tool_source_refs(plan["workspace_root"], plan["scope"], index_paths=index_paths,
                                 marks=marks, modified_since_ns=modified_since_ns, packed_sources=packed_tool_sources)
    except RunPackReadError as exc:
        original = exc.source_cause
        path = Path(exc.filename)
        root = Path(plan["workspace_root"]).expanduser().resolve(strict=False)
        relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
        contract = error_contract(COMPACT_TOOL_INDEX_INCOMPLETE)
        error = {
            "error_code": COMPACT_TOOL_INDEX_INCOMPLETE, "path": relative,
            "error_type": type(original).__name__, "errno": original.errno if isinstance(original, OSError) else None,
            "reason": (original.strerror or str(original)) if isinstance(original, OSError) else str(original),
            "effect_outcome": "not_started",
            "recommended_action": contract.recommended_action, "next_action": contract.recovery_hint,
            "retryable": contract.retryable,
        }
        raise IncompleteCompactSources(f"{error['error_code']}: {relative}: {error['reason']}",
                                       source_error=error) from exc
    if automatic:
        _validate_tool_index_window(Path(plan["workspace_root"]), index_paths, before)
    return {
        "archive_files": _file_refs(plan["archive"].get("files", [])),
        "snapshot_files": _file_refs(plan["snapshots"].get("latest", [])),
        "token_ledgers": _file_refs(plan["tokens"].get("latest", [])),
        "raw_archive_refs": list(plan["archive"].get("raw_archive_refs", [])),
        **tools,
    }


def _validate_tool_index_window(workspace: Path, paths: Sequence[Path], marks: dict) -> dict:
    """自动调用独立拒绝旧 reader 的失效标记整读分支，读取后再核同一文件身份。"""
    current = {}
    for path in paths:
        mark = marks.get(str(path))
        if (not path.is_relative_to(workspace.resolve()) or path.parts[-3:] != ("blobs", "tool_outputs", "index.jsonl")
                or not isinstance(mark, list) or len(mark) != 3
                or any(type(value) is not int or value < 0 for value in mark)):
            raise IncompleteCompactSources("invalid_tool_index_mark")
        try:
            with os.fdopen(open_private_regular(path), "rb") as handle:
                info = os.fstat(handle.fileno())
                if mark != [0, 0, 0]:
                    if [info.st_dev, info.st_ino] != mark[:2] or info.st_size < mark[2]:
                        raise IncompleteCompactSources("changed_tool_index_window")
                    if mark[2]:
                        handle.seek(mark[2] - 1)
                        if handle.read(1) != b"\n":
                            raise IncompleteCompactSources("unaligned_tool_index_window")
                current[str(path)] = [info.st_dev, info.st_ino, info.st_size]
        except FileNotFoundError as exc:
            if mark != [0, 0, 0]:
                raise IncompleteCompactSources("missing_tool_index") from exc
            current[str(path)] = mark
    return current


def _identity_payload(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "workspace_root": plan["workspace_root"],
        "scope": plan["scope"],
        "candidate_counts": compact_candidate_counts(plan),
        "estimated_compactable_bytes": plan["estimated_compactable_bytes"],
        "risks": list(plan["risks"]),
    }


def _sha256_json(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _safe_time_segment(value: str) -> str:
    return value.replace(":", "").replace("-", "").replace("+", "Z")


def _file_refs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for item in items:
        refs.append({
            "path": str(item.get("path") or item.get("file_path") or ""),
            "size_bytes": int(item.get("size_bytes", 0) or 0),
            "created_at": str(item.get("created_at", "") or ""),
            **{key: list(item[key]) for key in ("event_ids", "content_hashes") if key in item},
        })
    return refs


def _restore_steps() -> list[str]:
    return [
        "continue from resume_focus.next_action or work_state_summary first",
        "use compact_context, work_state_snapshot, restore_refs, or post_compact_self_check only when facts are missing, refs look broken, or verification is needed",
        "use restore_refs to verify raw/hook archives, snapshots, token ledgers, and task/run workspaces when rebuilding context",
        "trust restored answers only after source refs still exist and match the requested scope",
    ]


def _resume_focus_summary(work_state: dict[str, Any]) -> dict[str, Any]:
    actions = sequence_strings(work_state.get("next_actions"))
    next_step = str(work_state.get("next_step") or "").strip()
    return {
        "next_action": actions[0] if actions else next_step,
        "next_actions": actions,
    }


def _attach_compaction_gate(
    payload: dict[str, Any], restore_refs: dict[str, Any], work_state: dict[str, Any]
) -> None:
    compaction_gate = evaluate_pre_compaction_state(payload, restore_refs, work_state)
    payload["compaction_gate"] = compaction_gate
    if not compaction_gate["pre"]["allowed"]:
        payload["ok"] = False
        payload["compact_status"] = "blocked_compaction_gate_failed"


def _attach_self_check(request: CompactApplyFinalizeRequest) -> dict[str, Any]:
    self_check = _self_check_payload(request.plan, request.paths, request.now, request.work_state)
    if not self_check["ok"]:
        request.payload["ok"] = False
        request.payload["compact_status"] = "blocked_self_check_failed"
        request.payload["self_check_failure"] = _self_check_failure_payload(
            request.payload, self_check, compact_apply_refs(request.paths), request.now
        )
        _write_json(request.paths["failed_self_check_json"], request.payload["self_check_failure"])
    return self_check


def _self_checks(plan: dict[str, Any], paths: dict[str, Path], work_state: dict[str, Any]) -> list[dict[str, Any]]:
    completeness = work_state["completeness"]
    return [
        {"name": "source_content_preserved", "ok": True, "severity": "hard"},
        {"name": "compact_context_written", "ok": paths["context_md"].exists(), "severity": "hard"},
        {"name": "restore_refs_written", "ok": paths["restore_refs_json"].exists(), "severity": "hard"},
        {"name": "apply_bundle_written", "ok": paths["apply_bundle_json"].exists(), "severity": "hard"},
        {"name": "work_state_snapshot_written", "ok": paths["work_state_snapshot_json"].exists(), "severity": "hard"},
        {"name": "restore_refs_exist", "ok": completeness["restore_refs_exist"], "severity": "hard"},
        {"name": "apply_ids_consistent", "ok": _apply_ids_consistent(paths, work_state), "severity": "hard"},
        {"name": "restore_refs_have_sources", "ok": completeness["source_refs_present"], "severity": "soft"},
        {"name": "goal_present", "ok": completeness["goal_present"], "severity": "soft"},
        {"name": "next_actions_present", "ok": completeness["next_actions_present"], "severity": "soft"},
        {"name": "acceptance_present", "ok": completeness["acceptance_present"], "severity": "soft"},
        {"name": "constraints_present", "ok": completeness["constraints_present"], "severity": "soft"},
        {"name": "latest_tests_recorded", "ok": completeness["test_state_present"], "severity": "soft"},
        {"name": "artifact_refs_valid", "ok": _artifact_refs_valid(work_state), "severity": "soft"},
        {"name": "risks_carried_forward", "ok": isinstance(plan["risks"], list), "severity": "soft"},
    ]


def _apply_ids_consistent(paths: dict[str, Path], work_state: dict[str, Any]) -> bool:
    apply_id = str(work_state["apply_id"])
    return all(apply_id in paths[key].name for key in ("metadata_json", "apply_bundle_json", "work_state_snapshot_json"))


def _artifact_refs_valid(work_state: dict[str, Any]) -> bool:
    refs = work_state.get("artifact_refs", [])
    if not isinstance(refs, list):
        return False
    paths = [Path(str(ref["path"])) for ref in refs if isinstance(ref, dict) and ref.get("path")]
    return all(path.exists() for path in paths)


def _committed_scope_records(path: Path, run_scope_id: str | None) -> Iterator[dict[str, Any]]:
    with closing(_iter_records_from_end(path)) as records:
        for record in records:
            if (run_scope_id is not None and isinstance(record.get("scope"), dict)
                    and _compact_run_scope_id(record) != run_scope_id):
                continue
            if _published_record(path, record):
                yield record


def _published_record(path: Path, record: dict[str, Any]) -> bool:
    if record.get("metadata_published_last") is not True:
        return True
    apply_id = record.get("apply_id")
    if not isinstance(apply_id, str) or not apply_id or Path(apply_id).name != apply_id:
        return False
    metadata_path = path.with_name(f"{apply_id}.json")
    try:
        with _open_compact_file(*private_file_parts(metadata_path)) as handle:
            metadata = json.load(handle)
    except FileNotFoundError:
        return False
    if not isinstance(metadata, dict) or any(
        metadata.get(key) != record.get(key) for key in ("apply_id", "scope", "compact_status", "plan_id")
    ):
        raise ValueError("compact_predecessor_metadata_mismatch")
    return True


def _iter_records_from_end(path: Path) -> Iterator[dict[str, Any]]:
    """从末尾定位一条前驱，分块跳过截断或无法解析的历史行。"""
    try:
        with _open_compact_file(*private_file_parts(path)) as handle:
            end = handle.seek(0, os.SEEK_END)
            fragments: list[bytes] = []
            while end:
                start = max(0, end - DEFAULT_BUFFER_SIZE)
                handle.seek(start)
                lines = handle.read(end - start).split(b"\n")
                fragments.append(lines[-1])
                if len(lines) > 1 or not start:
                    for line in (b"".join(reversed(fragments)), *reversed(lines[1:-1])):
                        record = _decode_ledger_record(line)
                        if record is not None:
                            yield record
                    fragments = [lines[0]] if len(lines) > 1 else []
                    if not start and fragments and (record := _decode_ledger_record(lines[0])) is not None:
                        yield record
                end = start
    except FileNotFoundError:
        return


def _decode_ledger_record(line: bytes) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        record = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


@contextmanager
def _open_compact_file(root: Path, parts: tuple[str, ...]) -> Iterator[BinaryIO]:
    """以校验过的文件身份读 metadata 或有界定位 JSONL。"""
    if _supports_dir_fd():
        with os.fdopen(open_readonly_file_beneath(root, parts), "rb") as handle:
            yield handle
        return
    target = _portable_path(root, parts, create=False)
    before = target.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise NoFollowPathError("compact file is not a regular single-link file")
    with target.open("rb") as handle:
        if not os.path.samestat(before, os.fstat(handle.fileno())):
            raise NoFollowPathError("compact file changed during open")
        yield handle


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    # LLM: self-check/metadata 等 JSON 带压缩正文，改走私有原子写（0600/0700）；缩进与尾换行保持原样。
    # 函数用途: 以仅本人可读写的权限原子替换一个 JSON 文件（写文件、可能 chmod 目录）。
    write_private_text_file_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _write_text(path: Path, content: str) -> None:
    # LLM: context/handoff Markdown 带压缩正文，改走私有原子写（0600/0700）。
    # 函数用途: 以仅本人可读写的权限原子替换一个文本文件（写文件、可能 chmod 目录）。
    write_private_text_file_atomic(path, content)


def _bullet_lines(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- none"


_self_check_payload = build_self_check_payload
_self_check_failure_payload = build_self_check_failure_payload


def _unique_apply_id(workspace: Path, plan: dict[str, Any], plan_id: str, now: str) -> str:
    base = compact_apply_id(plan_id, now)
    candidate = base
    suffix = 2
    while True:
        paths = _apply_paths(workspace, candidate, plan)
        if not paths["apply_bundle_json"].exists() and not paths["metadata_json"].exists():
            return candidate
        candidate = f"{base}-{suffix}"
        suffix += 1


def _compact_apply_directory(workspace: Path, plan: dict[str, Any]) -> Path:
    scope_id = _compact_run_scope_id(plan)
    if not scope_id:
        return workspace / "memory_archive" / "compact_applies" / "unscoped"
    return workspace / "memory_archive" / "runs" / _safe_scope_id(scope_id) / "compact_applies"


def _compact_run_scope_id(plan: dict[str, Any]) -> str:
    scope = plan.get("scope", {}) if isinstance(plan.get("scope"), dict) else {}
    for key in ("run_id", "request_id", "task_id", "session_id"):
        value = str(scope.get(key) or "").strip()
        if value:
            return value
    return ""


def _safe_scope_id(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in str(value or "")).strip("-") or "unscoped"


def _utc_now() -> str:
    return datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat()


__all__ = [
    "COMPACT_SELF_CHECK_FAILURE_SCHEMA",
    "COMPACT_SELF_CHECK_SCHEMA",
    "CompactApplyFinalizeRequest",
    "CompactApplyLineageRequest",
    "MemoryCompactApplyOptions",
    "apply_bundle_payload",
    "apply_memory_compact",
    "build_compact_apply_lineage",
    "build_self_check_failure_payload",
    "build_self_check_payload",
    "compact_apply_id",
    "compact_apply_plan_id",
    "compact_apply_refs",
    "compact_candidate_counts",
    "compact_risk_level",
    "compact_scope_hash",
    "ledger_record",
    "render_compact_context_markdown",
    "restore_refs_payload",
]
