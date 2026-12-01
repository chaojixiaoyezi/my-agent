"""WB-P5 #4：流式进度回执与无用量时的输出估算。

锁定：
- 墙钟守卫开启时，每条流在自然终态 / EOF / 墙钟截断三个时点经供应商尝试观察通道发布进度回执（只有计数与毫秒偏移）；
- 记账收下回执，不当作物理 HTTP 尝试；收尾时挂到 ModelResponse.model_call_diagnostic["stream_progress"]；
- 供应商没报输出用量时，估算＝response.text 的估算＋思考与工具参数增量的估算（正文不算两遍）；报了就以供应商为准；
- 思考与工具参数增量补记进 output_tokens_seen（每条流一次）；
- 截断日志行带同一份回执字段；正文重复行只输出计数；
- Chat 流的每一行只解码一次（守卫解析后交给解析器复用）。
只替换网络读取（http.post_stream_iter）和时钟，其余走真实后端、观察通道与账本。
"""
from __future__ import annotations

import json
import logging
import math

import pytest

from agent_py_agent.agent.agent_core.model import call_runtime
from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.backends.gateway_helpers import provider_attempt_observer
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallLedger, ModelCallStartedParams
from agent_py_agent.agent.memory_archive import estimate_tokens
from agent_py_agent.agent.settings.config import AgentConfig


def _config(backend: str, api_base: str, model: str) -> AgentConfig:
    return AgentConfig(model_backend=backend, api_base=api_base, api_key="test-key", model_name=model,
                       stream_enabled=True, model_call_max_seconds=10)


def _ledger(call_id: str = "call-1") -> ModelCallLedger:
    ledger = ModelCallLedger()
    ledger.started(ModelCallStartedParams(call_id, "fake", "model", 10))
    return ledger


# 函数用途: 在真实观察通道下跑一次生成并按生产收尾函数落账，返回响应、账本记录与观察到的全部事件。
def _generate_and_finish(backend, ledger: ModelCallLedger, call_id: str = "call-1"):
    events: list[dict] = []

    def observe(event: dict) -> None:
        events.append(event)
        call_runtime.record_model_provider_attempt(ledger, call_id, event)

    with provider_attempt_observer(observe):
        response = backend.generate("write file", on_chunk=lambda _chunk: None)
    call_runtime.record_model_call_finished(ledger, call_id, response)
    return response, ledger.record(call_id), events


def _expected_tokens(chars: int, utf8_bytes: int) -> int:
    return max(1, math.ceil(utf8_bytes / 3), math.ceil(chars / 3))


def test_wall_clock_capped_tool_argument_stream_reports_receipt_and_estimated_tokens(monkeypatch, caplog):
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    pieces = ['{"path":"notes.md","content":"'] + [f"第{index}段内容 line text, repeated body; " * 4
                                                   for index in range(1, 30)]
    times = [5.0 + 0.5 * index for index in range(len(pieces))]

    def fake_post_stream_iter(_request):
        for index, (at, piece) in enumerate(zip(times, pieces, strict=True)):
            clock[0] = at
            call = {"index": 0, "function": {"arguments": piece}}
            if index == 0:
                call.update(id="call_1", function={"name": "write_file", "arguments": piece})
            yield json.dumps({"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]})

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_compatible", _config("openai_compatible", "https://example.invalid/v1", "qwen-test"))
    ledger = _ledger()
    with caplog.at_level(logging.WARNING, logger=http.__name__):
        response, record, events = _generate_and_finish(backend, ledger)

    # 首事件在 5.0 s，上限 10 s：15.0 s 那一行被截断丢弃，之前 20 行放行。
    delivered = pieces[:20]
    chars = sum(len(piece) for piece in delivered)
    utf8_bytes = sum(len(piece.encode("utf-8")) for piece in delivered)
    assert response.truncated is True and response.stop_reason == "length" and response.text == ""
    receipt = response.model_call_diagnostic["stream_progress"]
    assert receipt["end"] == "wall_clock" and receipt["protocol"] == "openai_compatible"
    assert receipt["events"] == 20 and receipt["streams"] == 1
    assert receipt["first_event_ms"] == 5000.0 and receipt["last_event_ms"] == 14500.0
    assert receipt["max_gap_ms"] == 500.0
    assert (receipt["tool_argument_chars"], receipt["tool_argument_bytes"]) == (chars, utf8_bytes)
    assert receipt["tool_argument_bytes"] > receipt["tool_argument_chars"]
    assert receipt["text_chars"] == receipt["reasoning_chars"] == 0
    # 回执不是物理尝试：不进 provider_attempts；观察通道恰好收到一条回执事件。
    assert [event["status"] for event in events].count("stream_receipt") == 1
    assert record.provider_attempt_count == 0
    # 无用量：估算＝空正文的估算＋工具参数增量的估算，而不是只有空正文的 1。
    argument_tokens = _expected_tokens(chars, utf8_bytes)
    assert argument_tokens > 1000
    assert record.output_tokens == estimate_tokens("") + argument_tokens
    assert record.output_tokens_seen == argument_tokens
    truncated = [entry.getMessage() for entry in caplog.records if "MODEL_STREAM_WALL_CLOCK_TRUNCATED" in entry.getMessage()]
    assert len(truncated) == 1
    assert f"tool_argument_bytes={utf8_bytes}" in truncated[0] and "events=20" in truncated[0]
    assert "end=wall_clock" in truncated[0] and "max_gap_ms=500.0" in truncated[0]


@pytest.mark.parametrize("usage", [{"prompt_tokens": 5, "completion_tokens": 7}, None])
def test_text_stream_is_not_counted_twice_and_provider_usage_wins(monkeypatch, usage):
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    words = ["hello ", "streamed ", "world"]

    def fake_post_stream_iter(_request):
        for index, word in enumerate(words):
            clock[0] = 1.0 + index
            yield json.dumps({"choices": [{"index": 0, "delta": {"content": word}, "finish_reason": None}]})
        clock[0] = 4.0
        final = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        if usage is not None:
            final["usage"] = usage
        yield json.dumps(final)
        yield "[DONE]"

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_compatible", _config("openai_compatible", "https://example.invalid/v1", "qwen-test"))
    response, record, _events = _generate_and_finish(backend, _ledger())

    assert response.truncated is False and response.text == "hello streamed world"
    receipt = response.model_call_diagnostic["stream_progress"]
    assert receipt["end"] == "natural" and receipt["events"] == 4
    assert receipt["text_chars"] == receipt["text_bytes"] == len("hello streamed world")
    assert receipt["reasoning_chars"] == receipt["tool_argument_chars"] == 0
    expected = 7 if usage is not None else estimate_tokens(response.text)
    assert record.output_tokens == expected
    # 只有正文时回执不再补记 output_tokens_seen（正文由可见文本回调计）。
    assert record.output_tokens_seen == 0


def test_anthropic_thinking_and_tool_input_deltas_are_counted(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    thinking = ["先想一想", "，再写文件。"]
    partial = ['{"path":', '"a.txt",', '"content":"内容"}']

    def frames():
        yield {"type": "message_start", "message": {"usage": {"input_tokens": 10}}}
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}
        for piece in thinking:
            yield {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": piece}}
        yield {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}}
        yield {"type": "content_block_stop", "index": 0}
        yield {"type": "content_block_start", "index": 1,
               "content_block": {"type": "tool_use", "id": "toolu_1", "name": "write_file", "input": {}}}
        for piece in partial:
            yield {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": piece}}
        yield {"type": "content_block_stop", "index": 1}
        yield {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}
        yield {"type": "message_stop"}

    def fake_post_stream_iter(_request):
        for index, frame in enumerate(frames()):
            clock[0] = 2.0 + 0.5 * index
            yield json.dumps(frame)

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("anthropic_compatible", _config("anthropic_compatible", "https://example.invalid", "claude-test"))
    response, record, _events = _generate_and_finish(backend, _ledger())

    assert [block["name"] for block in response.tool_use_blocks] == ["write_file"]
    receipt = response.model_call_diagnostic["stream_progress"]
    reasoning_chars = sum(len(piece) for piece in thinking)
    reasoning_bytes = sum(len(piece.encode("utf-8")) for piece in thinking)
    argument_chars = sum(len(piece) for piece in partial)
    argument_bytes = sum(len(piece.encode("utf-8")) for piece in partial)
    assert receipt["end"] == "natural"
    assert (receipt["reasoning_chars"], receipt["reasoning_bytes"]) == (reasoning_chars, reasoning_bytes)
    assert (receipt["tool_argument_chars"], receipt["tool_argument_bytes"]) == (argument_chars, argument_bytes)
    assert receipt["text_chars"] == 0
    assert record.output_tokens_seen == _expected_tokens(reasoning_chars + argument_chars, reasoning_bytes + argument_bytes)


def test_responses_reasoning_and_function_argument_deltas_are_counted_at_eof(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    frames = [
        {"type": "response.reasoning_summary_text.delta", "delta": "plan the edit"},
        {"type": "response.output_item.added", "item": {"type": "function_call", "name": "write_file"}},
        {"type": "response.function_call_arguments.delta", "delta": '{"path":"a.txt"'},
        {"type": "response.function_call_arguments.delta", "delta": ',"content":"x"}'},
        {"type": "response.output_text.delta", "delta": "done"},
    ]

    def fake_post_stream_iter(_request):
        for index, frame in enumerate(frames):
            clock[0] = 3.0 + index
            yield json.dumps(frame)

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_responses", _config("openai_responses", "https://example.invalid/v1", "gpt-test"))
    response, record, events = _generate_and_finish(backend, _ledger())

    # 没有 response.completed：适配器按断流收口，回执在源流 EOF 时发出。
    assert response.truncated is True and response.stop_reason == "stream_eof" and response.text == "done"
    assert [event["status"] for event in events].count("stream_receipt") == 1
    receipt = response.model_call_diagnostic["stream_progress"]
    assert receipt["end"] == "eof" and receipt["events"] == len(frames)
    assert receipt["reasoning_chars"] == len("plan the edit")
    assert receipt["tool_argument_chars"] == len('{"path":"a.txt"') + len(',"content":"x"}')
    assert receipt["text_chars"] == len("done")
    assert receipt["first_event_ms"] == 3000.0 and receipt["max_gap_ms"] == 1000.0
    non_text = _expected_tokens(receipt["reasoning_chars"] + receipt["tool_argument_chars"],
                                receipt["reasoning_bytes"] + receipt["tool_argument_bytes"])
    assert record.output_tokens == estimate_tokens("done") + non_text


def test_repeated_prose_lines_are_counted_and_chat_lines_are_decoded_once(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    cycle = ["## 重复的标题", "- 列表项甲", "- 列表项乙"]
    # 同一行按不同块边界送达：指纹只看行内容，不看分块。
    pieces = []
    for round_index in range(10):
        for line in cycle:
            cut = 1 + round_index % 3
            pieces.extend([line[:cut], line[cut:] + "\n"])
    lines = [json.dumps({"choices": [{"index": 0, "delta": {"content": piece}}]}) for piece in pieces]
    lines.append(json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
    lines.append("[DONE]")
    stream_lines = {id(line) for line in lines}
    decoded: list[int] = []
    real_loads = json.loads

    def counting_loads(value, *args, **kwargs):
        if id(value) in stream_lines:
            decoded.append(id(value))
        return real_loads(value, *args, **kwargs)

    def fake_post_stream_iter(_request):
        for index, line in enumerate(lines):
            clock[0] = 1.0 + 0.1 * index
            yield line

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_compatible", _config("openai_compatible", "https://example.invalid/v1", "qwen-test"))
    monkeypatch.setattr(json, "loads", counting_loads)
    response, _record, _events = _generate_and_finish(backend, _ledger())
    monkeypatch.setattr(json, "loads", real_loads)

    assert response.text == "".join(pieces)
    receipt = response.model_call_diagnostic["stream_progress"]
    assert receipt["prose_lines"] == 30
    assert receipt["repeated_prose_lines"] == 27
    assert receipt["recent_distinct_prose_lines"] == 3
    # 每个 JSON 行恰好解码一次（守卫解析，解析器复用）；[DONE] 不解码。
    assert len(decoded) == len(lines) - 1 and len(set(decoded)) == len(lines) - 1
    assert "## 重复的标题" not in json.dumps(receipt, ensure_ascii=False)
