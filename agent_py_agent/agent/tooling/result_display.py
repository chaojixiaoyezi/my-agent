"""结构化结果的简短展示投影；原结果、逻辑引用与归档正文保持完整。"""


from collections.abc import Mapping

from ..common.log_redaction import redact_sensitive_value
from ..common.person_ref import shown_people
from ..contracts.errors import error_summary_for_display
from ..conversation.channels import requested_urgent_kinds, urgent_names


def short_tool_invocation(value: str, limit: int = 100) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return f"{text[: limit - 3]}..."



def tool_invocation_summary(tool_name, payload):
    """为前台实时卡和授权后台回放提取同一份有界、脱敏的调用摘要。"""
    if not isinstance(payload, Mapping):
        return ""
    if tool_name == 'notify_people':
        # 加急方式放在最前面：审批的人要先看到会不会给对方发短信、打电话。
        parts = (urgent_names(requested_urgent_kinds(payload.get('urgent'))), shown_people(payload.get('people')))
        return short_tool_invocation('，'.join(part for part in parts if part))
    if tool_name == 'read_artifact':
        return '读取归档内容' + (f"，偏移 {payload['offset']}" if type(payload.get('offset')) is int else '')
    for key in ("path", "url", "query", "artifact_ref", "root_id", "run_id", "status", "scope"):
        value = str(payload.get(key) or "").strip()
        if value:
            return short_tool_invocation(redact_sensitive_value(value))
    command = str(payload.get("command") or "").strip()
    if command:
        return short_tool_invocation(redact_sensitive_value(command))
    items = payload.get("items")
    if isinstance(items, list):
        return f"items={len(items)}"
    urls = payload.get("urls")
    if isinstance(urls, list):
        return f"urls={len(urls)}"
    return ""


def _text(value):
    return ' '.join(str(value or '').split())[:160]


def _failure_reason(code, detail):
    """有界展示失败原因；超长时只截断说明正文，末尾稳定错误码必须完整保留供排障引用。"""
    text = ' '.join(error_summary_for_display(code, fallback_detail=detail).split())
    suffix = '（' + code.strip().upper() + '）'
    if len(text) <= 160 or len(suffix) >= 80 or not text.endswith(suffix):
        return text[:160]
    return text[:159 - len(suffix)] + '…' + suffix


def artifact_read_display(payload):
    """只展示归档读取窗口和完整性，call_id 等机器引用留在原结果中。"""
    if payload.get('ok') is not True:
        code = str(payload.get('error_code') or 'TOOL_RUNTIME_ERROR').strip()
        return {
            'kind': 'summary',
            'summary': '归档读取失败：' + _failure_reason(code, _text(payload.get('error') or payload.get('message'))),
            **{key: payload[key] for key in ('index_state', 'retry_after_ms') if key in payload},
        }
    lines = [f"已读取归档：{payload.get('content_chars', 0)} 字符"]
    if payload.get('tool'):
        lines.append('来源工具：' + _text(payload['tool']))
    if type(payload.get('window_start')) is int and type(payload.get('window_end')) is int:
        lines.append(f"内容窗口：{payload['window_start']}–{payload['window_end']} / {payload.get('total_chars', '?')} 字符")
    if payload.get('has_more_after'):
        lines.append('后面还有内容，可继续分页读取')
    lines.append('按 Ctrl+E 查看本次原文')
    return {'kind': 'summary', 'summary': '\n'.join(lines)}
