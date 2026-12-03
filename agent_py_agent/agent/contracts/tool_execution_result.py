"""持久工具结果的格式与有界宿主旁证校验。"""

from __future__ import annotations

import re
from typing import Any

TOOL_EXECUTION_RESULT_SCHEMA = "tool_execution_result.v1"


def host_error_facts(value: object) -> dict[str, Any]:
    """校验宿主公开错误的独立展示事实；不接收权限、重试或副作用控制字段。"""
    if not isinstance(value, dict) or not value:
        return {}
    code, status = value.get('code'), value.get('http_status')
    if (set(value) - {'source', 'code', 'http_status', 'next_action'}
            or value.get('source') != 'business_host'
            or not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code)
            or type(status) is not int or not 400 <= status <= 599
            or 'next_action' in value and (not isinstance(value['next_action'], str)
                or len(value['next_action']) > 2048)):
        return {}
    return dict(value)


def source_effect_facts(value: object) -> dict[str, Any]:
    """受信宿主回执的有界展示旁证；不授予执行、重试或副作用收敛权限。"""
    if not isinstance(value, dict) or not value:
        return {}
    try:
        valid_ids = (isinstance(value.get('request_id'), str)
                     and 0 < len(value['request_id'].encode('utf-8')) <= 128
                     and (value.get('operation_id') is None or (isinstance(value['operation_id'], str)
                          and 0 < len(value['operation_id'].encode('utf-8')) <= 128)))
    except UnicodeError:
        return {}
    if (set(value) != {'source', 'action', 'request_id', 'operation_id', 'effect_outcome'}
            or value.get('source') != 'business_host'
            or not isinstance(value.get('effect_outcome'), str)
            or value['effect_outcome'] not in {'committed', 'running'}
            or not isinstance(value.get('action'), str)
            or not re.fullmatch(r'[a-z][a-z0-9_.]{0,127}', value['action'])
            or not valid_ids):
        return {}
    return dict(value)


# LLM: 正式结果必须保留核心字段与严格类型；只检查持久协议，不能从工具正文补齐丢失事实。
# 函数用途: 拒绝截断、错误类型和相互矛盾的终态结果，同时接纳原未启动取消回执。
def matches_tool_execution_result(
    payload: object, *, tool: str, expected_ok: bool, require_unstarted: bool,
) -> bool:
    if not isinstance(payload, dict) or payload.get("schema_version") != TOOL_EXECUTION_RESULT_SCHEMA:
        return False
    required = {"tool": str, "ok": bool, "output": str, "handler_executed": bool}
    if any(type(payload.get(key)) is not kind for key, kind in required.items()):
        return False
    if payload["tool"] != tool or payload["ok"] != expected_ok:
        return False
    strings = ("result_ref", "call_id", "error_code", "reported_error_code", "error_category",
               "recommended_action", "recovery_hint", "effect_outcome", "effect_source_ref",
               "failure_stage", "next_action")
    if any(key in payload and not isinstance(payload[key], str) for key in strings):
        return False
    if "next_action" in payload and len(payload["next_action"]) > 2048:
        return False
    if "result_envelope" in payload and not isinstance(payload["result_envelope"], dict):
        return False
    if "source_effect" in payload and (not isinstance(payload["source_effect"], dict)
            or source_effect_facts(payload["source_effect"]) != payload["source_effect"]):
        return False
    if "host_error" in payload and (not isinstance(payload["host_error"], dict)
            or host_error_facts(payload["host_error"]) != payload["host_error"]):
        return False
    if "retryable" in payload and type(payload["retryable"]) is not bool:
        return False
    if "duration_ms" in payload and type(payload["duration_ms"]) not in (int, float):
        return False
    allowed_effects = (
        {"", "none", "committed"}
        if expected_ok
        else {"", "not_started", "failed"}
    )
    if payload.get("effect_outcome", "") not in allowed_effects:
        return False
    if require_unstarted and (
        payload.get("effect_outcome") != "not_started" or payload["handler_executed"]
    ):
        return False
    return True
