"""解析完整的结构化响应，另提供正文中首个 JSON 对象的位置。"""
from __future__ import annotations

import json
import re
from typing import Any

_COMPLETE_JSON_FENCE = re.compile(
    r"(?P<fence>`{3,}|~{3,})[ \t]*json[ \t]*\r?\n(?P<body>[\s\S]*?)\r?\n(?P=fence)[ \t]*",
    flags=re.IGNORECASE,
)


# LLM: 仅解码整个响应的一份 JSON；可剥离唯一完整 json 围栏，不扫描嵌入对象、不接受前后说明，schema 和身份仍由调用方裁决。
# 函数用途: 兼容模型对完整 JSON 加代码围栏的展示包装，避免把合规协议误判为失败，不增加请求或改变普通正文。
def json_value_from_complete_response(text: str, *, reject_duplicates: bool = False) -> Any:
    if not isinstance(text, str):
        raise TypeError("完整 JSON 响应必须为文本")
    source = text.strip()
    fence = _COMPLETE_JSON_FENCE.fullmatch(source)
    body = fence.group("body") if fence is not None else source
    if reject_duplicates:
        return json.loads(body, object_pairs_hook=_unique_object, parse_constant=_non_json_constant)
    return json.loads(body)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _non_json_constant(_value):
    raise ValueError("non-finite JSON constant")


def parse_structured_envelope(text: str, *, expected_fields: tuple[str, ...]) -> tuple[dict | None, str]:
    """只接收整段响应的单个对象，字段集合由调用方提供。"""
    try:
        value = json_value_from_complete_response(text, reject_duplicates=True)
    except (TypeError, ValueError, RecursionError):
        return None, "STRUCTURED_ENVELOPE_INVALID"
    if not isinstance(value, dict) or set(value) != set(expected_fields):
        return None, "STRUCTURED_ENVELOPE_FIELDS_INVALID"
    return value, ""


# LLM: 只定位正文里第一个可完整解码的 JSON 对象位置，供“说明+对象”这类外层框架判定；字符串值里的
# 代码围栏、花括号都在解码器内部消化，不会被当成外层标记。不做 schema 判断，也不授予解析结果任何协议效力。
# 函数用途: 返回第一个完整 JSON 对象在正文中的 [start, end) 区间，没有时返回 None。
def first_json_object_span(text: object) -> tuple[int, int] | None:
    source = str(text or "")
    decoder = json.JSONDecoder()
    index = source.find("{")
    while index >= 0:
        try:
            # 从 "{" 起解码成功必然是对象。
            _payload, end = decoder.raw_decode(source, index)
        except (json.JSONDecodeError, RecursionError):
            index = source.find("{", index + 1)
            continue
        return index, end
    return None


__all__ = [
    "first_json_object_span",
    "json_value_from_complete_response",
    "parse_structured_envelope",
]
