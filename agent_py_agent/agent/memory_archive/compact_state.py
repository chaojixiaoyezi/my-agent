
from __future__ import annotations

"""Machine state and readable handoff summary for compact apply.

The compact state is intentionally refs-first.  It gives future runtime
auto-compact a stable machine packet while keeping the Markdown summary as a
model-facing handoff note, not as the source of truth.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.value_parsing import sequence_strings
from .compact_apply.work_state import pending_task_source_recheck, restore_refs_summary
from .compact_runtime_handoff import render_runtime_handoff_lines, runtime_handoff_payload
from .compact_state_run_intent import (
    desired_outputs_line,
    desired_outputs_payload,
    run_intent_line,
    run_intent_payload,
)
from .schema import (
    RuntimeMemorySchemaOptions,
    runtime_memory_schema_payload,
)

COMPACT_STATE_SCHEMA = RuntimeMemorySchemaOptions("compact_state")


@dataclass(frozen=True)
class CompactionStateRequest:
    """Inputs needed to build one compact handoff boundary."""

    metadata: dict[str, Any]
    restore_refs: dict[str, Any]
    work_state: dict[str, Any]
    paths: dict[str, Path]


def build_compaction_state(request: CompactionStateRequest) -> dict[str, Any]:
    """Return the machine-readable state carried across repeated compactions."""

    metadata = request.metadata
    lineage = metadata.get("lineage", {}) if isinstance(metadata.get("lineage"), dict) else {}
    previous = _previous_compaction_state(lineage)
    source_refs = request.restore_refs.get("source_refs", {})
    if not isinstance(source_refs, dict):
        source_refs = {}
    state = {
        "version": COMPACT_STATE_SCHEMA.version,
        "schema": runtime_memory_schema_payload(COMPACT_STATE_SCHEMA),
        "event_type": "compact_state",
        "compact_id": str(metadata.get("apply_id", "") or ""),
        "plan_id": str(metadata.get("plan_id", "") or ""),
        "compact_index": _positive_int(lineage.get("cycle_index")),
        "previous_compact_id": str(lineage.get("previous_apply_id", "") or ""),
        "previous_metadata_ref": str(lineage.get("previous_metadata_ref", "") or ""),
        "previous_handoff_summary_ref": str(previous.get("handoff_summary_ref", "") or ""),
        "handoff_summary_ref": str(request.paths["handoff_summary_md"]),
        "workspace_root": str(metadata.get("workspace_root", "") or ""),
        "scope": dict(metadata.get("scope", {}) if isinstance(metadata.get("scope"), dict) else {}),
        "source_refs": _source_refs_payload(source_refs, request.restore_refs),
        "preserved_tail_refs": _preserved_tail_refs(metadata, request.paths),
        "work": _work_payload(request.work_state),
        "artifact_refs": _artifact_refs(request.work_state),
        "continuation": _continuation_payload(request.work_state),
        "summary_is_authoritative": False,
        "facts_authority": "source_refs_and_work_state",
    }
    return state


def render_compaction_handoff_summary(state: dict[str, Any]) -> str:
    """Render a compact Markdown handoff for the next model turn."""

    work = state.get("work", {}) if isinstance(state.get("work"), dict) else {}
    source_refs = state.get("source_refs", {}) if isinstance(state.get("source_refs"), dict) else {}
    continuation = state.get("continuation", {}) if isinstance(state.get("continuation"), dict) else {}
    previous_id = str(state.get("previous_compact_id") or "")
    previous_ref = str(state.get("previous_handoff_summary_ref") or "")
    lines = _handoff_base_lines(work, source_refs, state, continuation)
    lines.extend(render_runtime_handoff_lines(work.get("runtime_handoff"), title="运行交接"))
    if previous_id or previous_ref:
        lines.extend([
            "## 上一轮压缩",
            "",
            f"- previous_compact_id: {previous_id or 'unknown'}",
            f"- previous_handoff_summary_ref: {previous_ref or 'unknown'}",
            "",
        ])
    return "\n".join(lines).rstrip() + "\n"


def _handoff_base_lines(
    work: dict[str, Any],
    source_refs: dict[str, Any],
    state: dict[str, Any],
    continuation: dict[str, Any],
) -> list[str]:
    task_source = continuation.get("task_source_recheck")
    task_source = task_source if isinstance(task_source, dict) else {}
    deferred = sequence_strings(task_source.get("deferred_fields"))
    return [
        "# Compact Handoff Summary",
        "",
        "这是一份压缩后的交接记录，只帮助模型续接；事实以 source refs、work_state、artifact registry 和 agent tree 为准。",
        "",
        "## 当前任务",
        "",
        f"- 目标: {work.get('goal') or 'unknown'}",
        f"- 当前阶段: {work.get('phase') or 'unknown'}",
        f"- 下一步: {work.get('next_step') or 'unknown'}",
        f"- 进度账本: {_progress_line(work.get('task_progress'))}",
        f"- 最近完成: {_recent_done_line(work.get('task_progress'))}",
        f"- 目标产物: {_source_value_line('desired_outputs', work, desired_outputs_line, deferred)}",
        f"- 目标覆盖: {_source_value_line('target_coverage', work, _target_coverage_line, deferred)}",
        f"- 路径意图: {run_intent_line(work.get('run_intent'))}",
        "",
        "## 用户要求和验收",
        "",
        f"- 约束: {_source_value_line('constraints', work, _inline_items, deferred)}",
        f"- 验收: {_source_value_line('acceptance', work, _inline_items, deferred)}",
        f"- 最近测试: {_source_value_line('latest_tests', work, _inline_items, deferred)}",
        "",
        "## 关键引用",
        "",
        f"- artifact_refs: {len(state.get('artifact_refs', []))}",
        f"- archive_files: {source_refs.get('archive_files_count', 0)}",
        f"- snapshot_files: {source_refs.get('snapshot_files_count', 0)}",
        f"- token_ledgers: {source_refs.get('token_ledgers_count', 0)}",
        f"- tool_outputs: {len(source_refs.get('tool_outputs', []))}",
        "",
        "## 下一步动作",
        "",
        *_bullet_items(continuation.get("next_actions")),
        *([f"- {task_source.get('error_code')}：{task_source['next_action']}"] if task_source.get("next_action") else []),
        "",
    ]


def _source_value_line(field: str, work: dict[str, Any], render, deferred: list[str]) -> str:
    if field in deferred:
        return "待核验"
    envelope = work.get(field)
    if isinstance(envelope, dict) and envelope.get("source_status") == "partial":
        return "待核验"
    return render(envelope)


def _previous_compaction_state(lineage: dict[str, Any]) -> dict[str, Any]:
    ref = str(lineage.get("previous_metadata_ref") or "")
    if not ref:
        return {}
    try:
        payload = json.loads(Path(ref).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    state = payload.get("compaction_state", {})
    return state if isinstance(state, dict) else {}


def _source_refs_payload(source_refs: dict[str, Any], restore_refs: dict[str, Any]) -> dict[str, Any]:
    counts = restore_refs_summary(restore_refs)
    tool_outputs = source_refs.get("tool_outputs", []) if isinstance(source_refs.get("tool_outputs"), list) else []
    return {
        "archive_files_count": counts["archive_files"],
        "snapshot_files_count": counts["snapshot_files"],
        "token_ledgers_count": counts["token_ledgers"],
        "tool_outputs": [_tool_output_ref(item) for item in tool_outputs if isinstance(item, dict)],
    }


def _tool_output_ref(item: dict[str, Any]) -> dict[str, Any]:
    path = str(item.get("artifact_ref") or item.get("path") or "")
    return {
        "kind": str(item.get("kind") or "tool_output"),
        "artifact_ref": path,
        "path": path,
        "tool": str(item.get("tool", "") or ""),
        "call_id": str(item.get("call_id", "") or ""),
        "scoped_call_id": str(item.get("scoped_call_id", "") or ""),
        "sha256": str(item.get("sha256", "") or ""),
        "size_bytes": int(item.get("size_bytes", 0) or 0),
    }


def _preserved_tail_refs(metadata: dict[str, Any], paths: dict[str, Path]) -> dict[str, str]:
    refs = metadata.get("refs", {}) if isinstance(metadata.get("refs"), dict) else {}
    main_context = metadata.get("main_context_bundle", {})
    main_ref = main_context.get("ref", "") if isinstance(main_context, dict) else ""
    return {
        "compact_context": str(paths["context_md"]),
        "work_state_snapshot": str(paths["work_state_snapshot_json"]),
        "restore_refs": str(paths["restore_refs_json"]),
        "main_context_bundle": str(refs.get("main_context_bundle") or main_ref or ""),
    }


def _work_payload(work_state: dict[str, Any]) -> dict[str, Any]:
    next_step = str(work_state.get("next_step") or "")
    return {
        "goal": str(work_state.get("goal") or ""),
        "phase": str(work_state.get("phase") or ""),
        "next_step": next_step,
        "next_actions": _action_first_actions(work_state),
        "acceptance": _items(work_state.get("acceptance")),
        "constraints": _items(work_state.get("constraints")),
        "latest_tests": _items(work_state.get("latest_tests"), key="items"),
        "task_progress": _task_progress_payload(work_state.get("task_progress")),
        "desired_outputs": desired_outputs_payload(work_state.get("desired_outputs")),
        "target_coverage": _target_coverage_payload(work_state.get("target_coverage")),
        "run_intent": run_intent_payload(work_state.get("run_intent")),
        "runtime_handoff": runtime_handoff_payload(work_state.get("runtime_handoff")),
        "read_files": sequence_strings(work_state.get("read_files")),
        "changed_files": sequence_strings(work_state.get("changed_files")),
        "missing_fields": sequence_strings(work_state.get("missing_fields")),
    }


def _continuation_payload(work_state: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "next_actions": _action_first_actions(work_state),
        "missing_fields": sequence_strings(work_state.get("missing_fields")),
        "continue_prompt": "继续执行当前任务；优先按下一步推进。compact 文件只是备用证据，缺事实或要核验时再读取。",
    }
    if recheck := pending_task_source_recheck(work_state):
        payload["task_source_recheck"] = recheck
    return payload


def _artifact_refs(work_state: dict[str, Any]) -> list[dict[str, Any]]:
    value = work_state.get("artifact_refs")
    return [dict(item) for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _task_progress_payload(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    return {
        "summary": str(payload.get("summary") or ""),
        "next_action": str(payload.get("next_action") or ""),
        "counts": dict(payload.get("counts", {}) if isinstance(payload.get("counts"), dict) else {}),
        "quality_hints": dict(payload.get("quality_hints", {}) if isinstance(payload.get("quality_hints"), dict) else {}),
        "coverage": dict(payload.get("coverage", {}) if isinstance(payload.get("coverage"), dict) else {}),
        "active_items": [dict(item) for item in payload.get("active_items", []) if isinstance(item, dict)]
        if isinstance(payload.get("active_items"), list)
        else [],
        "recent_done_items": [dict(item) for item in payload.get("recent_done_items", []) if isinstance(item, dict)]
        if isinstance(payload.get("recent_done_items"), list)
        else [],
        "ref": str(payload.get("ref") or ""),
    }


def _progress_line(value: Any) -> str:
    progress = _task_progress_payload(value)
    summary = progress.get("summary") or ""
    next_action = progress.get("next_action") or ""
    hint_count = int(progress.get("quality_hints", {}).get("done_without_evidence_count", 0) or 0)
    hint = f"；soft_hint: {hint_count} 个 done 条目缺 evidence" if hint_count else ""
    if summary and next_action:
        return f"{summary}；下一步：{next_action}{hint}"
    return (summary or next_action or "未记录") + hint


def _recent_done_line(value: Any) -> str:
    progress = _task_progress_payload(value)
    items = progress.get("recent_done_items", [])
    if not isinstance(items, list) or not items:
        return "未记录"
    parts: list[str] = []
    for item in items[-8:]:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or item.get("title") or "").strip()
        fact = _first_text(item, ("result", "outcome", "conclusion", "decision", "summary", "notes"))
        text = item_id if not fact else f"{item_id}: {fact}"
        if text.strip():
            parts.append(text)
    return "；".join(parts) if parts else "未记录"


def _first_text(payload: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        text = str(payload.get(key) or "").strip()
        if text:
            return text
    return ""


def _items(value: Any, *, key: str = "items") -> list[str]:
    payload = value if isinstance(value, dict) else {}
    return sequence_strings(payload.get(key))


def _target_coverage_payload(value: Any) -> dict[str, Any]:
    envelope = value if isinstance(value, dict) else {}
    if "target_count" in envelope or "target_items_preview" in envelope:
        result = {
            "source_status": str(envelope.get("source_status") or "recorded"),
            "source_paths": sequence_strings(envelope.get("source_paths")),
            "coverage_requirement": str(envelope.get("coverage_requirement") or ""),
            "enforcement": str(envelope.get("enforcement") or ""),
            "target_count": _positive_int(envelope.get("target_count")),
            "target_items_preview": [
                dict(item) for item in envelope.get("target_items_preview", []) if isinstance(item, dict)
            ]
            if isinstance(envelope.get("target_items_preview"), list)
            else [],
        }
        if "targets_omitted" in envelope:
            result["targets_omitted"] = _positive_int(envelope.get("targets_omitted"))
        return result
    payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else envelope
    targets = _coverage_targets(payload)
    preview = [dict(item) for item in targets[:8] if isinstance(item, dict)]
    result = {
        "source_status": str(envelope.get("source_status") or ("recorded" if payload else "not_recorded")),
        "source_paths": sequence_strings(envelope.get("source_paths")),
        "coverage_requirement": str(payload.get("coverage_requirement") or ""),
        "enforcement": str(payload.get("enforcement") or ""),
        "target_count": len(targets),
        "target_items_preview": preview,
    }
    if len(preview) < len(targets):
        result["targets_omitted"] = len(targets) - len(preview)
    return result


def _coverage_targets(payload: dict[str, Any]) -> list[object]:
    value = payload.get("target_items")
    return list(value) if isinstance(value, list) else []


def _target_coverage_line(value: Any) -> str:
    payload = _target_coverage_payload(value)
    if payload["source_status"] != "recorded":
        return "未记录"
    parts: list[str] = []
    if payload["coverage_requirement"]:
        parts.append(str(payload["coverage_requirement"]))
    if payload["enforcement"]:
        parts.append(f"enforcement={payload['enforcement']}")
    parts.append(f"targets={payload['target_count']}")
    if labels := _target_preview_labels(payload.get("target_items_preview")):
        parts.append("preview=" + ", ".join(labels))
    return "；".join(parts)


def _target_preview_labels(preview: object) -> list[str]:
    if not isinstance(preview, list):
        return []
    return [
        label
        for item in preview[:3]
        if isinstance(item, dict)
        if (label := str(item.get("target_id") or item.get("source_path") or item.get("source_ref") or item.get("path") or ""))
    ]


def _inline_items(value: Any) -> str:
    items = value if isinstance(value, list) else _items(value)
    normalized = sequence_strings(items)
    return "；".join(normalized) if normalized else "未记录"


def _bullet_items(value: Any) -> list[str]:
    items = sequence_strings(value)
    return [f"- {item}" for item in items] if items else ["- 按当前任务目标继续推进。"]


def _action_first_actions(work_state: dict[str, Any]) -> list[str]:
    return sequence_strings(work_state.get("next_actions"))


def _positive_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


__all__ = [
    "CompactionStateRequest",
    "build_compaction_state",
    "render_compaction_handoff_summary",
]
