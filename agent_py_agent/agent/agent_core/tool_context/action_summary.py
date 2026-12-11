
from __future__ import annotations

import json
from typing import Any

from ...common import hot_json

# 实时摘要中内联 JSON 的最大字符数，超长改为引用不塞正文。
_MAX_INLINE_JSON_CHARS = 1600
_TOP_LEVEL_KEYS = (
    "action",
    "status",
    "session_id",
    "target_path",
    "manifest_path",
    "code",
    "message",
    "error",
    "reason",
    "hint",
    "next_action",
    "effect_outcome",
    "failure_stage",
    "error_code",
    "recommended_action",
    "retryable",
)
_TOOL_CALL_SUFFIX = "_tool_call"


def actionable_tool_result_summary(result: object, archive_record: dict[str, object]) -> str:
    payload = _json_object(str(getattr(result, "output", "") or ""))
    if not payload:
        return ""
    action_fields = _action_fields(payload)
    if not action_fields and not _has_error_fact(result, payload):
        return ""
    lines = [
        f"[tool={getattr(result, 'tool_name', '')}; status={'ok' if getattr(result, 'ok', False) else 'error'}]",
        "actionable_tool_result:",
        "- policy: full tool output is archived; live prompt keeps structured recovery facts.",
    ]
    lines.extend(_top_level_lines(payload, result))
    lines.extend(_artifact_integrity_lines(payload.get("artifact_integrity")))
    lines.extend(_tool_call_lines(action_fields))
    lines.extend(_archive_lines(archive_record))
    return "\n".join(lines)


def _action_fields(payload: dict[str, Any]) -> dict[str, object]:
    return {
        key: value
        for key, value in payload.items()
        if key.endswith(_TOOL_CALL_SUFFIX) and isinstance(value, dict)
    }


def _has_error_fact(result: object, payload: dict[str, Any]) -> bool:
    return bool(
        not getattr(result, "ok", True)
        or payload.get("error_code")
        or payload.get("error")
        or payload.get("reason")
        or payload.get("hint")
        or payload.get("next_action")
        or payload.get("recommended_action")
        or payload.get("artifact_integrity")
    )


def _top_level_lines(payload: dict[str, Any], result: object) -> list[str]:
    lines: list[str] = []
    for key in _TOP_LEVEL_KEYS:
        value = payload.get(key)
        if value not in (None, "", [], {}):
            lines.append(f"- {key}: {_json_inline(value)}")
    meta = getattr(result, "metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    for attr_key, fallback_val in (
        ("error_code", str(getattr(result, "error_code", "") or "")),
        ("recommended_action", str(getattr(result, "recommended_action", "") or "")),
        ("effect_outcome", str(getattr(result, "effect_outcome", "") or "")),
        ("failure_stage", str(getattr(result, "failure_stage", "") or "")),
        ("next_action", str(getattr(result, "next_action", "") or meta.get("next_action") or "")),
    ):
        if fallback_val and not payload.get(attr_key):
            lines.append(f"- {attr_key}: {_json_inline(fallback_val)}")
    error_details = meta.get("error_details")
    if isinstance(error_details, dict) and error_details:
        lines.append(f"- error_details: {_json_inline(error_details)}")
    return lines


def _artifact_integrity_lines(value: object) -> list[str]:
    if not isinstance(value, dict):
        return []
    lines = ["- artifact_integrity: available"]
    for key in ("blocker_codes", "warning_codes", "ok"):
        if key in value:
            lines.append(f"- artifact_integrity_{key}: {_json_inline(value.get(key))}")
    issue_codes = _issue_codes(value.get("issues"))
    if issue_codes:
        lines.append(f"- artifact_integrity_issue_codes: {_json_inline(issue_codes)}")
    return lines


def _issue_codes(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    codes: list[str] = []
    for item in value[:8]:
        if isinstance(item, dict) and item.get("code"):
            codes.append(str(item.get("code")))
    return codes


def _tool_call_lines(fields: dict[str, object]) -> list[str]:
    lines: list[str] = []
    for key in sorted(fields):
        lines.append(f"- {key}: {_json_inline(fields[key])}")
    return lines


# 和外置摘要同一规则：宿主的 blob 路径只用于归档，不给模型（MiniMax 第 7 轮：模型照抄 output_path 去 read_artifact）。
def _archive_lines(record: dict[str, object]) -> list[str]:
    return [
        f"- output_call_id: {record.get('id', '')}",
        f"- output_scoped_call_id: {record.get('scoped_call_id', '')}",
        "- artifact_ref_policy: use output_scoped_call_id for read_artifact; absolute blob paths are archival only.",
        f"- output_hash: {record.get('output_hash', '')}",
    ]


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _json_inline(value: object) -> str:
    try:
        text = hot_json.dumps(value, ensure_ascii=False, sort_keys=True)
    except TypeError:
        text = repr(value)
    return text if len(text) <= _MAX_INLINE_JSON_CHARS else text[:_MAX_INLINE_JSON_CHARS].rstrip() + "...[truncated]"
