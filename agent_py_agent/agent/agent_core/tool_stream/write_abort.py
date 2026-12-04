
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from ...common import hot_json
from ...common.fast_dataclass import fast_frozen
from ...contracts.file_write_policy import BUILTIN_FILE_WRITE_POLICIES
from ...contracts.tool_runtime_snapshot import ToolRuntimeSnapshot
from ...tooling.content_transport_policy import streaming_inline_write_abort_limit

_JSON_TOOL_RE = re.compile(r'"tool"\s*:\s*"(?P<tool>(?:\\.|[^"\\])+)"')


@fast_frozen
@dataclass(frozen=True, slots=True)
class LongToolContentAbortPayload:
    tool: str
    path: str
    chars: int
    limit: int
    content_parameter: str = "content"


class LongToolContentStreamAbort(RuntimeError):
    def __init__(self, payload: LongToolContentAbortPayload) -> None:
        RuntimeError.__init__(
            self,
            f"{payload.tool}.{payload.content_parameter} inline content streaming exceeded "
            f"{payload.limit} chars for {payload.path or '<unknown>'}"
        )
        self.tool = payload.tool
        self.path = payload.path
        self.chars = payload.chars
        self.limit = payload.limit
        self.content_parameter = payload.content_parameter


def long_write_stream_abort(
    text: str,
    *,
    max_chars: int | None,
    start_info: tuple[int, str] | None,
    first_end_marker: Callable[[int], tuple[int, str] | None],
    runtime_snapshot: ToolRuntimeSnapshot | None = None,
) -> LongToolContentStreamAbort | None:
    if start_info is None:
        return None
    start, marker = start_info
    if first_end_marker(start + len(marker)) is not None:
        return None
    raw = text[start + len(marker) :]
    tool = _json_tool(raw)
    runtime = runtime_snapshot.runtime(tool) if runtime_snapshot is not None else None
    # 无权执行的内置调用仍需要原流式资源保护，工具执行只由本轮快照授权。
    builtin_policy = BUILTIN_FILE_WRITE_POLICIES.get(tool)
    policy = runtime.runtime_policy.file_write if runtime is not None else builtin_policy
    if policy is None or not policy.streamed_content_parameter:
        return None
    content_parameter = policy.streamed_content_parameter
    content = re.search(_json_key_pattern((content_parameter,)) + r'"', raw)
    if content is None:
        return None
    limit = streaming_inline_write_abort_limit(max_chars)
    content_chars = _streamed_json_string_chars(raw[content.end():])
    if content_chars <= limit:
        return None
    return LongToolContentStreamAbort(
        LongToolContentAbortPayload(
            tool=tool,
            path=_json_path(raw, policy.path_parameter, legacy_alias=policy is builtin_policy),
            chars=content_chars,
            limit=limit,
            content_parameter=content_parameter,
        )
    )


def _json_tool(raw: str) -> str:
    match = _JSON_TOOL_RE.search(raw)
    return _decode_json_string(match.group("tool")) if match is not None else ""


@lru_cache(maxsize=128)
def _json_key_pattern(parameters: tuple[str, ...]) -> str:
    keys = "|".join(re.escape(hot_json.dumps(name, ensure_ascii=False)) for name in parameters)
    return rf"(?:{keys})\s*:\s*"


def _streamed_json_string_chars(text: str) -> int:
    count = 0
    escaped = False
    for char in text:
        if escaped:
            count += 1
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            break
        count += 1
    return count


def _json_path(raw: str, parameter: str, *, legacy_alias: bool) -> str:
    parameters = (parameter, "target_path") if legacy_alias else (parameter,)
    match = re.search(_json_key_pattern(parameters) + r'"(?P<path>(?:\\.|[^"\\]){0,240})"', raw)
    return _decode_json_string(match.group("path")) if match is not None else ""


def _decode_json_string(value: str) -> str:
    if "\\" not in value:
        return value
    try:
        return json.loads(f'"{value}"')
    except json.JSONDecodeError:
        return value


__all__ = [
    "LongToolContentAbortPayload",
    "LongToolContentStreamAbort",
    "long_write_stream_abort",
]
