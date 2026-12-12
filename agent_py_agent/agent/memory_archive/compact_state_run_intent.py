
from __future__ import annotations

from typing import Any

from ..common.value_parsing import sequence_strings


def desired_outputs_payload(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    return {
        "items": sequence_strings(payload.get("items")),
        "source_status": str(payload.get("source_status") or "not_recorded"),
        "source_paths": sequence_strings(payload.get("source_paths")),
    }


def desired_outputs_line(value: Any) -> str:
    payload = desired_outputs_payload(value)
    items = payload["items"]
    if not items:
        return "未记录"
    return "；".join(items[:3]) + ("；..." if len(items) > 3 else "")


def run_intent_payload(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    return {
        "reference_roots": desired_outputs_payload(payload.get("reference_roots")),
        "desired_outputs": desired_outputs_payload(payload.get("desired_outputs")),
        "soft_only": bool(payload.get("soft_only", True)),
    }


def run_intent_line(value: Any) -> str:
    payload = run_intent_payload(value)
    references = payload["reference_roots"]["items"]
    outputs = payload["desired_outputs"]["items"]
    parts: list[str] = []
    if references:
        parts.append("参考目录=" + "；".join(references[:2]))
    if outputs:
        parts.append("目标输出=" + "；".join(outputs[:2]))
    return "；".join(parts) if parts else "未记录"


def tests_payload(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    return {
        "status": str(payload.get("status") or "not_recorded"),
        "items": sequence_strings(payload.get("items")),
        "source_paths": sequence_strings(payload.get("source_paths")),
    }


def action_guard_payload(guard: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": str(guard.get("status", "")),
        "mode": str(guard.get("mode", "")),
        "allowed_to_continue": bool(guard.get("allowed_to_continue")),
        "allowed_next_action": str(guard.get("allowed_next_action", "")),
        "automatic_tool_execution": str(guard.get("automatic_tool_execution", "none")),
        "missing_fields": sequence_strings(guard.get("missing_fields")),
    }


def handoff_summary_payload(state_value: Any, summary: str) -> dict[str, Any]:
    state = state_value if isinstance(state_value, dict) else {}
    return {
        "ref": str(state.get("handoff_summary_ref") or ""),
        "previous_ref": str(state.get("previous_handoff_summary_ref") or ""),
        "text": str(summary or ""),
        "authoritative": False,
    }


def optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def positive_int(value: Any) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return 0
    return result if result > 0 else 0


def successful_read_ref(ref: dict[str, Any]) -> bool:
    if ref.get("ok") is not True:
        return False
    if str(ref.get("error_code") or "").strip():
        return False
    status = str(ref.get("status") or "").strip()
    return status in {"", "ok"}


def compaction_state_payload(value: Any, *, positive_only: bool = False) -> dict[str, Any]:
    state = value if isinstance(value, dict) else {}
    work = state.get("work", {}) if isinstance(state.get("work"), dict) else {}
    # 继续执行包会把无效序号归零，应用与交接沿用原来的严格转换。
    index = (positive_int(state.get("compact_index")) if positive_only
             else int(state.get("compact_index", 0) or 0))
    return {
        "compact_id": str(state.get("compact_id") or ""),
        "compact_index": index,
        "previous_compact_id": str(state.get("previous_compact_id") or ""),
        "handoff_summary_ref": str(state.get("handoff_summary_ref") or ""),
        "previous_handoff_summary_ref": str(state.get("previous_handoff_summary_ref") or ""),
        "goal": str(work.get("goal") or ""),
        "next_step": str(work.get("next_step") or ""),
    }


__all__ = [
    "action_guard_payload",
    "compaction_state_payload",
    "handoff_summary_payload",
    "optional_int",
    "positive_int",
    "successful_read_ref",
    "tests_payload",
    "desired_outputs_line",
    "desired_outputs_payload",
    "run_intent_line",
    "run_intent_payload",
]
