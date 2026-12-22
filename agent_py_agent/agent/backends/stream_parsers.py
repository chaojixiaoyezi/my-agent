# LLM: 解析供应商流为 typed delta/completion，保留原生字段存在性，不做正文去重或任务控制。
# 模块用途: 将 SSE 分为正文、思考、工具参数和用量；修改时检查流式结束与下轮历史回放。
from __future__ import annotations

import json
import threading
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from ..common import hot_json
from ..common.fast_dataclass import fast_frozen
from ..contracts.diagnostics import redact_diagnostic_text
from ..conversation.tool_input_progress import TOOL_INPUT_PROGRESS_SCHEMA
from .errors import (
    ProviderContextWindowError,
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from .response_completion import ANSWER_TOO_LONG_STOP
from .think_prefix import ThinkPrefixSplitter


# LLM: 流事件同时承载用户可见文本、规范化工具调用和仅供下一轮回放的厂商原生 assistant 块；三类消费者必须彼此隔离。
# 类用途: 表示一条解析后的模型流事件，供文本展示、工具执行和内部历史分别读取。
@fast_frozen
@dataclass(frozen=True, slots=True)
class StreamEvent:
    """One normalized stream event with optional visible text and usage metadata.

    ``tool_use_block`` is populated on native Anthropic/OpenAI tool-call paths,
    once a tool_use content block has finished accumulating its input JSON; it
    holds ``{"id","name","input"}``. Text/usage consumers ignore it.
    ``thinking_content`` carries live thinking deltas for rich transcript sinks;
    text/usage consumers ignore it.
    ``tool_input_progress`` contains counters only; partial tool JSON never leaves
    this parser through the display callback.
    """

    content: str = ""
    usage: dict[str, Any] | None = None
    tool_use_block: dict[str, Any] | None = None
    assistant_content_block: dict[str, Any] | None = None
    thinking_content: str = ""
    tool_input_progress: dict[str, Any] | None = None


# LLM: 这是流结束的结构化事实；assistant_content_blocks 不直接作为可见 chunk，显式 rich transcript 只能由上层收尾筛出 type=thinking 正文。
# 类用途: 汇总一条流是否完整、停止原因，以及下一轮请求需要原样续接的有序 assistant 块。
@fast_frozen
@dataclass(frozen=True, slots=True)
class StreamCompletion:
    """流结束事实；参数错误与缺失终态分开，长度/过滤继续保留供应商 stop_reason。"""

    saw_message_stop: bool = False
    stop_reason: str = ""
    open_tool_buffer: bool = False
    assistant_content_blocks: tuple[dict[str, Any], ...] = ()
    # 本帧出现过的工具名（去重保序）。只是供应商事实，用于未完成响应指认被丢弃的工具，
    # 不授权执行、不参与 JSON 合法性判断。
    tool_names: tuple[str, ...] = ()

    # LLM: 只检查供应商结构事实；不把坏 JSON 或断流猜成 token 上限。
    # 函数用途: 返回供应商停止原因之外的完整性错误，供公共响应合同分类。
    @property
    def incomplete_reason(self) -> str:
        if self.open_tool_buffer:
            return "invalid_tool_arguments"
        return "" if self.saw_message_stop or self.stop_reason else "stream_eof"

    # LLM: 布尔仅决定零工具执行，不决定续跑类型；真实原因由 incomplete_reason/stop_reason 保留。
    # 函数用途: 供既有消费者查询本次响应是否不完整。
    @property
    def truncated(self) -> bool:
        return bool(self.incomplete_reason
                    or self.stop_reason in {"length", "max_tokens", "content_filter", ANSWER_TOO_LONG_STOP})


# 思考原文的字段名：reasoning_content 是 DeepSeek 等沿用的旧名，vLLM（0.9 起，含 0.34）与 OpenRouter
# 改名为 reasoning（2026-11-27 实测 vLLM 0.34：非流式 message 与流式 delta 都只有 reasoning）。两个都认。
_OPENAI_REASONING_FIELDS = ("reasoning_content", "reasoning")


# LLM: 只读结构化字段名，不解析正文；两个字段同时出现时取第一个非空字符串（旧名优先），避免同一段思考拼两遍；
#   任一字段出现即算"返回了思考字段"（值可为 null/空串），与原 reasoning_content 的存在性语义一致。
# 函数用途: 从 OpenAI-compatible 的 message 或 delta 里取出思考原文，返回 (字段是否出现, 文本或 None)。
def openai_reasoning_field(container: dict[str, Any]) -> tuple[bool, str | None]:
    present = False
    for field in _OPENAI_REASONING_FIELDS:
        if field not in container:
            continue
        present = True
        value = container.get(field)
        if isinstance(value, str) and value:
            return True, value
    return present, None


_SSE_ERROR_FIELDS = {"code": 64, "type": 64, "param": 128, "message": 500, "request_id": 128}
_SSE_ERROR_TYPES = {
    code: error_type
    for error_type, codes in (
        (ProviderRequestRejectedError, (
            "authentication_error", "invalid_api_key", "invalid_token", "permission_denied", "permission_error",
        )),
        (ProviderContextWindowError, (
            "context_length_exceeded", "context_window_exceeded", "context_length_error", "prompt_too_long",
        )),
        (ProviderQuotaExhaustedError, (
            "billing_hard_limit_reached", "credits_depleted", "insufficient_quota", "quota_exceeded",
            "token_plan_exhausted", "usage_limit_reached", "usage_not_included",
        )),
        (ProviderUsageLimitError, (
            "rate_limit_exceeded", "rate_limit_error", "too_many_requests", "subscription_sharing_usage_limit_exceeded",
        )),
        (ProviderTransientError, (
            "api_error", "server_error", "internal_error", "internal_server_error", "server_is_overloaded",
            "overloaded", "overloaded_error", "service_unavailable", "slow_down", "timeout",
            "websocket_connection_limit_reached", "subscription_sharing_usage_unavailable",
            "subscription_sharing_user_unavailable",
        )),
    )
    for code in codes
}
_SSE_CONTEXT_WINDOW_MARKERS = (
    "context length", "context window", "maximum context", "max context", "available context size",
    "context size", "input too long", "prompt too long", "too many tokens", "token limit",
)


def _stream_error_details(event: dict[str, Any]) -> tuple[dict[str, str], bool]:
    raw = event.get("error")
    top = {key: event[key] for key in ("code", "message", "param") if key in event}
    if event.get("object") == "error" and "type" in event:
        top["type"] = event["type"]
    truncated = False
    if isinstance(raw, str):
        raw = {**top, "message": raw}
    elif not isinstance(raw, dict):
        truncated = raw is not None
        raw = top

    provider_error: dict[str, str] = {}
    truncated = truncated or len(raw) != sum(key in raw for key in _SSE_ERROR_FIELDS)
    for key, limit in _SSE_ERROR_FIELDS.items():
        value = raw.get(key)
        if key == "request_id" and not isinstance(value, str):
            truncated = truncated or value is not None
            value = event.get(key)
        if isinstance(value, str) and value:
            # 先脱敏再按字节裁剪，避免在可能的秘密中间截断。
            safe = redact_diagnostic_text(value).encode("utf-8", errors="replace")[:limit]
            provider_error[key] = safe.decode("utf-8", errors="ignore")
            truncated = truncated or provider_error[key] != value
        elif key == "code" and type(value) is int and value.bit_length() <= 64:
            provider_error[key] = str(value)
        elif value is not None and not isinstance(value, str):
            truncated = True
    return provider_error, truncated


def _stream_error(event: dict[str, Any]) -> Exception:
    provider_error, truncated = _stream_error_details(event)
    details = {"event_type": "error", "provider_error": provider_error, "details_truncated": truncated}
    message = "模型供应商在流中返回错误。"
    if provider_error:
        diagnostic = hot_json.dumps(provider_error, ensure_ascii=False, sort_keys=True)
        message += f" 诊断：{diagnostic}"
    # 代理可能同时返回通用 code 和可识别的供应商 type，按字段优先级分别判断。
    for field in ("code", "type"):
        code = provider_error.get(field, "").strip().lower()
        error_type = _SSE_ERROR_TYPES.get(code)
        if error_type is ProviderRequestRejectedError:
            return ProviderRequestRejectedError(message + " 请检查凭据与供应商访问权限。", details=details)
        if error_type is not None:
            return error_type(message, details=details)
    diagnostic_message = provider_error.get("message", "").lower().replace("_", " ")
    if any(marker in diagnostic_message for marker in _SSE_CONTEXT_WINDOW_MARKERS):
        return ProviderContextWindowError(message, details=details)
    return ProviderResponseError(message, error_code="MODEL_RESPONSE_FAILED", details=details)


def _is_stream_error(obj: dict[str, Any]) -> bool:
    error = obj.get("error")
    return (
        obj.get("object") == "error" or obj.get("type") == "error"
        or isinstance(error, dict) or (isinstance(error, str) and bool(error))
    )


# LLM: SSE delta 是增量；工具参数过程只投影计数，完整工具仍在流结束解析，不能据进度提前执行。
# 函数用途: 分离正文、思考和工具准备进度，保持空 thinking 字段及多工具独立序号。
def openai_stream_events(lines: Iterable[str]) -> Iterator[StreamEvent]:
    tool_acc = _OpenAIToolCallAccumulator()
    content_splitter = ThinkPrefixSplitter()
    reasoning_parts: list[str] = []
    reasoning_present = False
    saw_done = False
    finish_reason = ""
    for line in lines:
        if line == "[DONE]":
            saw_done = True
            break
        obj = json_object_or_none(line)
        if obj is None:
            continue
        if _is_stream_error(obj):
            raise _stream_error(obj)
        choices = obj.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        raw_delta = choice.get("delta")
        delta = raw_delta if isinstance(raw_delta, dict) else {}
        field_present, reasoning = openai_reasoning_field(delta)
        reasoning_present = reasoning_present or field_present
        finish_reason = str(choice.get("finish_reason") or "") or finish_reason
        usage = _usage_dict(obj.get("usage"))
        if isinstance(reasoning, str) and reasoning:
            reasoning_parts.append(reasoning)
            yield StreamEvent(thinking_content=reasoning)
        content = delta.get("content")
        if content:
            thinking, content = content_splitter.split(str(content))
            if thinking:
                reasoning_present = True
                reasoning_parts.append(thinking)
                yield StreamEvent(thinking_content=thinking)
        for progress in tool_acc.consume(delta.get("tool_calls")):
            yield StreamEvent(tool_input_progress=progress)
        if content or usage:
            yield StreamEvent(content=str(content or ""), usage=usage or None)
    thinking, content = content_splitter.finish_split()
    if thinking:
        reasoning_present = True
        reasoning_parts.append(thinking)
        yield StreamEvent(thinking_content=thinking)
    if content:
        yield StreamEvent(content=content)
    for progress in tool_acc.completed_progress():
        yield StreamEvent(tool_input_progress=progress)
    blocks, parse_failed = tool_acc.finish()
    for block in blocks:
        yield StreamEvent(tool_use_block=block)
    return StreamCompletion(
        saw_message_stop=saw_done,
        stop_reason=finish_reason,
        open_tool_buffer=parse_failed,
        assistant_content_blocks=(
            ({"type": "thinking", "thinking": "".join(reasoning_parts)},)
            if reasoning_present
            else ()
        ),
        tool_names=tool_acc.tool_names(),
    )


class _OpenAIToolCallAccumulator:
    # LLM: 每个响应独立实例，禁止跨模型调用复用工具缓冲或序号。
    # 函数用途: 初始化单次响应的工具参数缓冲。
    def __init__(self) -> None:
        self._calls: dict[int, dict[str, str]] = {}
        self._indexed_slots: dict[int, int] = {}
        self._unindexed_slots: set[int] = set()
        self._id_slots: dict[str, int] = {}
        self._next_slot = 0

    def _free_slot(self) -> int:
        while self._next_slot in self._calls:
            self._next_slot += 1
        return self._next_slot

    def _slot(self, index: int | None, call_id: str) -> int:
        known_id = self._id_slots.get(call_id)
        if index is not None:
            if index in self._indexed_slots:
                return self._indexed_slots[index]
            if known_id is not None and known_id in self._unindexed_slots:
                slot = known_id
                self._unindexed_slots.remove(slot)
            else:
                slot = index if index not in self._calls else self._free_slot()
            self._indexed_slots[index] = slot
            return slot
        if known_id is not None:
            return known_id
        if len(self._calls) == 1:
            slot = next(iter(self._calls))
            if not call_id or not self._calls[slot]["id"]:
                return slot
        if not call_id and self._calls:
            raise ProviderResponseError(
                "模型供应商的并行工具参数片段缺少工具序号和调用 ID，无法确定归属。"
                "本轮未执行工具，可以重试。",
                error_code="MODEL_TOOL_ARGUMENTS_INVALID",
                details={"stage": "openai_tool_delta_identity"},
            )
        slot = self._free_slot()
        self._unindexed_slots.add(slot)
        return slot

    def _ordered_slots(self) -> list[int]:
        indexed = [self._indexed_slots[index] for index in sorted(self._indexed_slots)]
        return indexed + sorted(self._unindexed_slots)

    # LLM: 这里只接受供应商结构化 index/name/arguments；返回计数不代表 JSON 合法或调用已执行。
    # 函数用途: 收集本帧各工具的增量，并返回开始或进行中的脱敏快照。
    def consume(self, raw_calls: object) -> list[dict[str, Any]]:
        progress = []
        if not isinstance(raw_calls, list):
            return progress
        for raw in raw_calls:
            if not isinstance(raw, dict):
                continue
            raw_index = raw.get("index")
            try:
                index = int(raw_index or 0) if raw_index is not None else None
            except (TypeError, ValueError):
                continue
            call_id = str(raw.get("id") or "")
            slot = self._slot(index, call_id)
            new = slot not in self._calls
            call = self._calls.setdefault(slot, {"id": "", "name": "", "arguments": ""})
            if call_id and call_id != call["id"]:
                old_id = call["id"]
                if self._id_slots.get(old_id) == slot:
                    del self._id_slots[old_id]
                call["id"] += call_id
                self._id_slots[call["id"]] = slot
            function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
            name = str(function.get("name") or "")
            if name != call["name"]:
                call["name"] += name
            call["arguments"] += str(function.get("arguments") or "")
            progress.append(self._progress(slot, call, "started" if new else "streaming"))
        return progress

    # LLM: ready 仅关闭临时展示；finish 仍独立检查完整 JSON，截断不能通过此事件获得执行许可。
    # 函数用途: 在流收尾时关闭每个已开始工具的准备进度。
    def completed_progress(self) -> list[dict[str, Any]]:
        return [self._progress(slot, self._calls[slot], "ready") for slot in self._ordered_slots()]

    # LLM: 白名单与 Anthropic 共用，不暴露 call id、路径、JSON 或正文，也不建立新工具账。
    # 函数用途: 生成可供界面节流器使用的工具名、序号及累计字符数。
    @staticmethod
    def _progress(index: int, call: dict[str, str], phase: str) -> dict[str, Any]:
        return {"schema": TOOL_INPUT_PROGRESS_SCHEMA, "phase": phase, "stream_index": index,
                "tool": call["name"] or "Tool", "received_chars": len(call["arguments"])}

    # LLM: 工具名在流里独立于参数到达，可安全外发；它只说明"这一轮尝试调用了哪些工具"。
    # 函数用途: 按流内 index 顺序返回已见工具名，供未完成响应识别被丢弃的工具。
    def tool_names(self) -> tuple[str, ...]:
        return tuple(
            self._calls[slot]["name"].strip()
            for slot in self._ordered_slots()
            if self._calls[slot]["name"].strip()
        )

    # LLM: 参数必须是完整 JSON 对象；坏块不能猜成空对象，整轮失败由响应边界统一处理。
    # 函数用途: 将各工具 JSON 转为标准调用块，保持原 index 顺序和不完整信号。
    def finish(self) -> tuple[list[dict[str, Any]], bool]:
        blocks: list[dict[str, Any]] = []
        parse_failed = False
        for slot in self._ordered_slots():
            call = self._calls[slot]
            try:
                parsed = json.loads(call["arguments"])
            except (json.JSONDecodeError, TypeError):
                parse_failed = True
                continue
            if not isinstance(parsed, dict):
                parse_failed = True
                continue
            blocks.append({"id": call["id"], "name": call["name"], "input": parsed})
        return blocks, parse_failed


# LLM: 解析器必须按 content_block 的真实顺序保存 thinking/text/tool_use，同时只把 text_delta 放进用户可见 content。
# 函数用途: 逐条解析 Anthropic SSE，并在结束时返回完整性与可回放 assistant 历史。
def anthropic_stream_events(lines: Iterable[str]) -> Iterator[StreamEvent]:
    """Yield normalized Anthropic SSE events; return a ``StreamCompletion`` health check.

    The generator return value (captured via ``StopIteration.value`` / ``yield from``)
    reports whether the stream reached ``message_stop``, the final ``stop_reason``, and
    whether a tool_use input-JSON buffer was still open at the end. Native callers use it
    to flag truncation; text callers ignore it (unchanged behavior).
    """
    tool_acc = _AnthropicToolUseAccumulator()
    assistant_acc = _AnthropicAssistantContentAccumulator()
    saw_message_stop = False
    stop_reason = ""
    for line in lines:
        obj = json_object_or_none(line)
        if obj is None:
            continue
        if _is_stream_error(obj):
            raise _stream_error(obj)
        event_type = obj.get("type", "")
        if event_type == "message_stop":
            saw_message_stop = True
            break
        raw_delta = obj.get("delta")
        delta = raw_delta if isinstance(raw_delta, dict) else {}
        if event_type == "message_delta":
            stop_reason = str(delta.get("stop_reason", "") or "") or stop_reason
        block, tool_input_progress = tool_acc.consume(event_type, obj)
        assistant_block = assistant_acc.consume(event_type, obj)
        if (
            block is not None
            or assistant_block is not None
            or tool_input_progress is not None
        ):
            yield StreamEvent(
                tool_use_block=block,
                assistant_content_block=assistant_block,
                tool_input_progress=tool_input_progress,
            )
            continue
        text = delta.get("text", "") if event_type == "content_block_delta" else ""
        thinking = (
            delta.get("thinking", "")
            if event_type == "content_block_delta"
            and delta.get("type") == "thinking_delta"
            else ""
        )
        usage = _anthropic_usage(obj, event_type)
        if text or usage:
            yield StreamEvent(content=str(text or ""), usage=usage or None)
        elif thinking:
            yield StreamEvent(thinking_content=str(thinking or ""))
    return StreamCompletion(
        saw_message_stop=saw_message_stop,
        stop_reason=stop_reason,
        open_tool_buffer=tool_acc.has_open_buffer(),
        assistant_content_blocks=assistant_acc.completed_blocks(),
        tool_names=tool_acc.tool_names(),
    )


# LLM: 单响应累积器必须保留所有已见错误，后续好块不能清掉坏块事实；不外发半截输入。
# 类用途: 拼接 Anthropic 工具块，仅完整对象生成工具候选，整轮由响应边界统一判定。
class _AnthropicToolUseAccumulator:
    """Accumulates Anthropic streamed tool_use blocks across SSE events.

    A tool_use block arrives as ``content_block_start`` (carries id/name),
    one or more ``content_block_delta`` with ``input_json_delta.partial_json``
    fragments, then ``content_block_stop``. We buffer the partial JSON and
    parse it on stop, returning the finished ``{"id","name","input"}`` block.
    """

    # LLM: 每次请求独立创建，错误标记在这一整个响应内保持单调。
    # 函数用途: 初始化当前工具与本轮失败事实。
    def __init__(self) -> None:
        self._index: int | None = None
        self._id: str = ""
        self._name: str = ""
        self._buffer: str = ""
        self._last_parse_failed: bool = False
        self._initial_input: dict[str, Any] = {}
        self._seen_names: list[str] = []

    # LLM: 工具名来自 content_block_start 的结构字段，与参数增量是否合法无关。
    # 函数用途: 返回本响应出现过的工具名（去重保序），供未完成响应指认被丢弃工具。
    def tool_names(self) -> tuple[str, ...]:
        names: list[str] = []
        for name in self._seen_names:
            cleaned = str(name or "").strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
        return tuple(names)

    def has_open_buffer(self) -> bool:
        """流结束时是否仍有半截的 tool_use 参数缓冲。

        两种残缺都算未闭合：①最后一个 tool_use 块开了头但没等到 content_block_stop
        （``_index`` 仍非 None）；②收到了 content_block_stop，但缓冲里是不合法/半截 JSON
        （``json.loads`` 失败）。任一成立 → 该工具调用的参数 JSON 被截断。
        """
        if self._index is not None:
            return True
        return self._last_parse_failed

    # LLM: 返回的 progress 只能含累计字符数等结构化计数；partial_json 必须始终
    # 留在该累积器内部，直到 stop 后解析成真正 tool_use block。
    # 函数用途: 吃入一条 Anthropic 工具块事件，同时给展示层提供不含参数正文的进度。
    def consume(
        self,
        event_type: str,
        obj: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if event_type == "content_block_start":
            self._on_start(obj)
            return None, self._progress_payload("started")
        if event_type == "content_block_delta":
            before = len(self._buffer)
            self._on_delta(obj)
            progress = (
                self._progress_payload("streaming")
                if len(self._buffer) > before
                else None
            )
            return None, progress
        if event_type == "content_block_stop":
            progress = (
                self._progress_payload("ready")
                if self._index is not None and obj.get("index") == self._index
                else None
            )
            return self._on_stop(obj), progress
        return None, None

    # LLM: stream_index、tool 和 buffer 长度是唯一允许外发的 provider 事实；
    # tool_use id 与缓冲正文都不进入 payload，避免意外形成第二份工具调用合同。
    # 函数用途: 为当前尚未闭合的工具块生成一条脱敏进度快照。
    def _progress_payload(self, phase: str) -> dict[str, Any] | None:
        if self._index is None:
            return None
        try:
            stream_index = max(0, int(self._index))
        except (TypeError, ValueError):
            return None
        return {
            "schema": TOOL_INPUT_PROGRESS_SCHEMA,
            "phase": phase,
            "stream_index": stream_index,
            "tool": self._name or "Tool",
            "received_chars": len(self._buffer),
        }

    # LLM: 后续块不能清除前块错误；未闭合块被新块覆盖同样记为协议损坏。
    # 函数用途: 记录新工具原始身份和初始对象，不猜补非对象输入。
    def _on_start(self, obj: dict[str, Any]) -> None:
        self._last_parse_failed = self._last_parse_failed or self._index is not None
        block = obj.get("content_block")
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            self._index = None
            return
        self._index = obj.get("index")
        self._id = str(block.get("id", "") or "")
        self._name = str(block.get("name", "") or "")
        if self._name.strip():
            self._seen_names.append(self._name)
        self._buffer = ""
        initial = block.get("input", {})
        self._initial_input = initial if isinstance(initial, dict) else {}
        self._last_parse_failed = self._last_parse_failed or not isinstance(initial, dict)

    # LLM: 参数增量必须属于同一 block index，防止其它内容块污染工具输入。
    # 函数用途: 追加当前工具的原始 JSON 增量，不执行或发布参数内容。
    def _on_delta(self, obj: dict[str, Any]) -> None:
        if self._index is None or obj.get("index") != self._index:
            return
        delta = obj.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
            self._buffer += str(delta.get("partial_json", "") or "")

    # LLM: 任意坏块只返回失败标记；空增量沿用 start 的真实对象，不猜补残缺 JSON。
    # 函数用途: 关闭一个工具候选并保留整个响应的损坏事实。
    def _on_stop(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        if self._index is None or obj.get("index") != self._index:
            return None
        parsed, parse_failed = _parse_tool_input(self._buffer) if self._buffer else (self._initial_input, False)
        self._last_parse_failed = self._last_parse_failed or parse_failed
        block = {"id": self._id, "name": self._name, "input": parsed}
        self._index = None
        self._buffer = ""
        return None if parse_failed else block


# LLM: 该累积器是 Anthropic 流式响应块进入下一轮请求的白名单边界；只接受协议允许回放的四类块并保留到达顺序。
# 类用途: 把分散的 thinking、签名、文本和工具参数增量还原成完整 content blocks。
class _AnthropicAssistantContentAccumulator:
    def __init__(self) -> None:
        self._index: int | None = None
        self._block: dict[str, Any] | None = None
        self._input_buffer = ""
        self._completed: list[dict[str, Any]] = []

    # LLM: 返回值要与已完成顺序一致，并复制外层 dict，避免调用方改写解析器内部账本。
    # 函数用途: 取得当前流已经完整闭合、可以用于下一轮回放的所有 assistant 块。
    def completed_blocks(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(block) for block in self._completed)

    # LLM: 每个 content_block_stop 至多产出一个白名单块；未知类型必须静默丢弃，不能透传输出专用字段。
    # 函数用途: 吃入一条 SSE 事件，并在某个内容块闭合时返回整理后的完整块。
    def consume(self, event_type: str, obj: dict[str, Any]) -> dict[str, Any] | None:
        if event_type == "content_block_start":
            self._on_start(obj)
            return None
        if event_type == "content_block_delta":
            self._on_delta(obj)
            return None
        if event_type == "content_block_stop":
            return self._on_stop(obj)
        return None

    # LLM: start 事件只建立受支持块的最小输入形态，任何响应侧附加字段都不能进入历史。
    # 函数用途: 根据 content_block_start 初始化当前块及其增量缓冲。
    def _on_start(self, obj: dict[str, Any]) -> None:
        raw = obj.get("content_block")
        self._index = None
        self._block = None
        self._input_buffer = ""
        if not isinstance(raw, dict):
            return
        block_type = str(raw.get("type") or "")
        if block_type == "text":
            block = {"type": "text", "text": str(raw.get("text") or "")}
        elif block_type == "thinking":
            block = {"type": "thinking", "thinking": str(raw.get("thinking") or "")}
            signature = raw.get("signature")
            if isinstance(signature, str) and signature:
                block["signature"] = signature
        elif block_type == "redacted_thinking":
            data = raw.get("data")
            if not isinstance(data, str) or not data:
                return
            block = {"type": "redacted_thinking", "data": data}
        elif block_type == "tool_use":
            tool_input = raw.get("input")
            block = {
                "type": "tool_use",
                "id": str(raw.get("id") or ""),
                "name": str(raw.get("name") or ""),
                "input": tool_input if isinstance(tool_input, dict) else {},
            }
        else:
            return
        try:
            self._index = int(obj.get("index"))
        except (TypeError, ValueError):
            return
        self._block = block

    # LLM: thinking/signature 仅写内部块，text_delta 仍由主解析器单独发给 on_chunk，工具参数保持 JSON 字符串直到 stop。
    # 函数用途: 把当前块对应的增量内容追加到缓冲中。
    def _on_delta(self, obj: dict[str, Any]) -> None:
        if self._block is None or obj.get("index") != self._index:
            return
        delta = obj.get("delta")
        if not isinstance(delta, dict):
            return
        delta_type = str(delta.get("type") or "")
        block_type = self._block.get("type")
        if block_type == "text" and delta_type == "text_delta":
            self._block["text"] += str(delta.get("text") or "")
        elif block_type == "thinking" and delta_type == "thinking_delta":
            self._block["thinking"] += str(delta.get("thinking") or "")
        elif block_type == "thinking" and delta_type == "signature_delta":
            self._block["signature"] = str(self._block.get("signature") or "") + str(
                delta.get("signature") or ""
            )
        elif block_type == "tool_use" and delta_type == "input_json_delta":
            self._input_buffer += str(delta.get("partial_json") or "")

# LLM: tool_use 的 input 必须以已解析 dict 回放；损坏 JSON 不生成工具块，整轮终态由工具累积器保留。
    # 函数用途: 在 content_block_stop 时闭合当前块、记录顺序并返回它。
    def _on_stop(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        if self._block is None or obj.get("index") != self._index:
            return None
        block = self._block
        if block.get("type") == "tool_use" and self._input_buffer.strip():
            parsed, parse_failed = _parse_tool_input(self._input_buffer)
            if parse_failed:
                self._index, self._block, self._input_buffer = None, None, ""
                return None
            block["input"] = parsed
        self._completed.append(block)
        self._index = None
        self._block = None
        self._input_buffer = ""
        return block


# LLM: 调用方必须检查失败标记；空增量合法，但损坏 JSON/数组/标量绝不是空对象调用。
# 函数用途: 校验工具 JSON 的对象形态，不修复或推测参数。
def _parse_tool_input(buffer: str) -> tuple[dict[str, Any], bool]:
    text = buffer.strip()
    if not text:
        return {}, False
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}, True
    return (parsed, False) if isinstance(parsed, dict) else ({}, True)


# LLM: 墙钟守卫与 Chat/Anthropic 解析器在同一线程按行拉取：守卫为计数解析过的行，在放行前登记（行对象, 解析结果），
#   解析器拿到同一个行对象（按身份比较）时直接取用并清除登记，同一行不解析两遍。只登记解析成功的 JSON 对象；
#   身份不符（行被改写、守卫没登记、整条流先收集成列表）时照常解析，结果与重新解析一致。守卫读完对象才放行，
#   之后不再持有它。
_DECODED_LINE = threading.local()


# 函数用途: 登记守卫刚解析、即将放行的一行，供同线程解析器复用；任一参数为 None 时清除登记。
def remember_decoded_line(line: str | None, obj: dict[str, Any] | None) -> None:
    _DECODED_LINE.entry = None if line is None or obj is None else (line, obj)


def json_object_or_none(line: str) -> dict[str, Any] | None:
    """Parse one SSE data line as a JSON object, ignoring malformed keepalives."""
    entry = getattr(_DECODED_LINE, "entry", None)
    if entry is not None and entry[0] is line:
        _DECODED_LINE.entry = None
        return entry[1]
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


# 流进度回执里正文重复行的比较窗口（行）：只和最近这么多个已完成的非空行比较，内存有界。
_STREAM_REPEAT_WINDOW_LINE_COUNT = 64
# 正文重复行指纹只取每行前这么多字符（再加整行字符数）求哈希，超长行不整行留存。
_STREAM_REPEAT_LINE_PREFIX_CHARS = 256
# 流进度回执经供应商尝试观察通道上报时的状态名；它不是一次物理 HTTP 尝试，记账方单独处理。
STREAM_RECEIPT_STATUS = "stream_receipt"
_RESPONSES_REASONING_DELTA_TYPES = frozenset({"response.reasoning_summary_text.delta", "response.reasoning_text.delta"})


# LLM: 墙钟守卫逐行喂入（已解析的对象或 None）；只累计计数与单调时刻，不保存正文。增量字段口径与解析器一致：
#   Chat 取 choices[0].delta 的 content、reasoning_content/reasoning 与 tool_calls[].function.arguments；
#   Anthropic 取 content_block_delta 的 text、thinking_delta 与 input_json_delta.partial_json；
#   Responses 取 output_text、reasoning(_summary)_text 与 function_call_arguments 的 delta。
#   重复指纹：正文与思考按换行切行，每个非空行取（整行字符数，前若干字符）的进程内哈希，与最近一个有界窗口比较；
#   回执只输出行数、重复行数和窗口内不同行数，不输出哈希或正文。字节数按 UTF-8 计（孤立代理码元按 surrogatepass）。
#   改动同步 test_wb_p5_stream_receipt。
# 类用途: 为一次流式响应累计事件数、首末事件时刻、最大事件间隔、各类增量的字符/字节数与正文重复行计数。
class StreamProgress:
    __slots__ = (
        "protocol", "started_at", "first_at", "last_at", "max_gap", "events",
        "text_chars", "text_bytes", "reasoning_chars", "reasoning_bytes", "tool_argument_chars", "tool_argument_bytes",
        "prose_lines", "repeated_prose_lines", "_line_parts", "_line_chars", "_line_kept", "_recent_lines",
        "_recent_counts",
    )

    # 函数用途: 以守卫开始拉流的单调时刻为基准，建立一次流的空计数。
    def __init__(self, protocol: str, started_at: float) -> None:
        self.protocol = protocol
        self.started_at = started_at
        self.first_at: float | None = None
        self.last_at: float | None = None
        self.max_gap = 0.0
        self.events = 0
        self.text_chars = self.text_bytes = 0
        self.reasoning_chars = self.reasoning_bytes = 0
        self.tool_argument_chars = self.tool_argument_bytes = 0
        self.prose_lines = self.repeated_prose_lines = 0
        self._line_parts: list[str] = []
        self._line_chars = 0
        self._line_kept = 0
        self._recent_lines: deque[int] = deque()
        self._recent_counts: dict[int, int] = {}

    # 函数用途: 返回这次答案已收到的字符数：正文、思考与工具参数合计。
    @property
    def answer_chars(self) -> int:
        return self.text_chars + self.reasoning_chars + self.tool_argument_chars

    # 函数用途: 记一条流事件的时刻，并按协议累计其中的正文、思考与工具参数增量。
    def observe(self, obj: dict[str, Any] | None, now: float) -> None:
        last = self.last_at
        if last is None:
            self.first_at = now
        elif now - last > self.max_gap:
            self.max_gap = now - last
        self.last_at = now
        self.events += 1
        if obj is None:
            return
        if self.protocol == "anthropic_compatible":
            self._anthropic(obj)
        elif self.protocol == "openai_responses":
            self._responses(obj)
        else:
            self._chat(obj)

    # 函数用途: 累计 Chat 帧 choices[0].delta 里的正文、思考与各工具参数增量。
    def _chat(self, obj: dict[str, Any]) -> None:
        choices = obj.get("choices")
        if type(choices) is not list or not choices or type(choices[0]) is not dict:
            return
        delta = choices[0].get("delta")
        if type(delta) is not dict:
            return
        self._prose(delta.get("content"), reasoning=False)
        _present, reasoning = openai_reasoning_field(delta)
        self._prose(reasoning, reasoning=True)
        calls = delta.get("tool_calls")
        if type(calls) is list:
            for raw in calls:
                function = raw.get("function") if type(raw) is dict else None
                if type(function) is dict:
                    self._arguments(function.get("arguments"))

    # 函数用途: 累计 Anthropic content_block_delta 里的正文、思考或工具输入增量。
    def _anthropic(self, obj: dict[str, Any]) -> None:
        if obj.get("type") != "content_block_delta":
            return
        delta = obj.get("delta")
        if type(delta) is not dict:
            return
        kind = delta.get("type")
        if kind == "input_json_delta":
            self._arguments(delta.get("partial_json"))
        elif kind == "thinking_delta":
            self._prose(delta.get("thinking"), reasoning=True)
        else:
            self._prose(delta.get("text"), reasoning=False)

    # 函数用途: 累计 Responses 正文、思考与函数参数的 delta 事件。
    def _responses(self, obj: dict[str, Any]) -> None:
        kind = obj.get("type")
        if type(kind) is not str:
            return
        if kind == "response.output_text.delta":
            self._prose(obj.get("delta"), reasoning=False)
        elif kind in _RESPONSES_REASONING_DELTA_TYPES:
            self._prose(obj.get("delta"), reasoning=True)
        elif kind == "response.function_call_arguments.delta":
            self._arguments(obj.get("delta"))

    # 函数用途: 累计一段正文或思考增量的字符/字节数，并按换行推进重复行指纹。
    def _prose(self, value: object, *, reasoning: bool) -> None:
        if type(value) is not str or not value:
            return
        size = len(value)
        width = size if value.isascii() else len(value.encode("utf-8", "surrogatepass"))
        if reasoning:
            self.reasoning_chars += size
            self.reasoning_bytes += width
        else:
            self.text_chars += size
            self.text_bytes += width
        if "\n" not in value:
            self._extend_line(value)
            return
        pieces = value.split("\n")
        for piece in pieces[:-1]:
            self._extend_line(piece)
            self._close_line()
        self._extend_line(pieces[-1])

    # 函数用途: 累计一段工具参数增量的字符/字节数。
    def _arguments(self, value: object) -> None:
        if type(value) is not str or not value:
            return
        size = len(value)
        self.tool_argument_chars += size
        self.tool_argument_bytes += size if value.isascii() else len(value.encode("utf-8", "surrogatepass"))

    # 函数用途: 把一段同行文字计入当前行长度，只留存行首有界前缀。
    def _extend_line(self, piece: str) -> None:
        if not piece:
            return
        self._line_chars += len(piece)
        if self._line_kept < _STREAM_REPEAT_LINE_PREFIX_CHARS:
            self._line_parts.append(piece)
            self._line_kept += len(piece)

    # 函数用途: 结束当前行：非空行按（行长, 前缀）哈希与最近窗口比较，更新行数与重复行数。
    def _close_line(self) -> None:
        chars, parts = self._line_chars, self._line_parts
        if not chars:
            return
        self._line_parts, self._line_chars, self._line_kept = [], 0, 0
        head = "".join(parts)[:_STREAM_REPEAT_LINE_PREFIX_CHARS]
        if head.isspace():
            return
        key = hash((chars, head))
        counts = self._recent_counts
        self.prose_lines += 1
        if key in counts:
            self.repeated_prose_lines += 1
        counts[key] = counts.get(key, 0) + 1
        recent = self._recent_lines
        recent.append(key)
        if len(recent) > _STREAM_REPEAT_WINDOW_LINE_COUNT:
            oldest = recent.popleft()
            left = counts[oldest] - 1
            if left:
                counts[oldest] = left
            else:
                del counts[oldest]

    # 函数用途: 把单调时刻换算成相对守卫开始的毫秒偏移；没有时刻时返回 None。
    def _offset_ms(self, at: float | None) -> float | None:
        return None if at is None else round(max(0.0, at - self.started_at) * 1000.0, 3)

    # 函数用途: 生成只含计数与毫秒偏移的回执；end 说明流以自然终态（natural）、EOF（eof）、墙钟截断（wall_clock）
    #   还是超过答案长度上限（answer_too_long）结束。
    def receipt(self, end: str) -> dict[str, Any]:
        return {
            "protocol": self.protocol, "end": end, "events": self.events,
            "first_event_ms": self._offset_ms(self.first_at), "last_event_ms": self._offset_ms(self.last_at),
            "max_gap_ms": round(self.max_gap * 1000.0, 3),
            "text_chars": self.text_chars, "text_bytes": self.text_bytes,
            "reasoning_chars": self.reasoning_chars, "reasoning_bytes": self.reasoning_bytes,
            "tool_argument_chars": self.tool_argument_chars, "tool_argument_bytes": self.tool_argument_bytes,
            "prose_lines": self.prose_lines, "repeated_prose_lines": self.repeated_prose_lines,
            "recent_distinct_prose_lines": len(self._recent_counts),
        }


def _anthropic_usage(obj: dict[str, Any], event_type: str) -> dict[str, Any]:
    if event_type == "message_start":
        message = obj.get("message", {})
        return _usage_dict(message.get("usage")) if isinstance(message, dict) else {}
    return _usage_dict(obj.get("usage"))


def _usage_dict(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


__all__ = [
    "STREAM_RECEIPT_STATUS",
    "StreamCompletion",
    "StreamEvent",
    "StreamProgress",
    "anthropic_stream_events",
    "json_object_or_none",
    "openai_stream_events",
    "remember_decoded_line",
]
