"""R8 P2 regression tests: strip leading empty <think>\\s*</think> without harming real content or broken tags."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.errors import ProviderResponseError
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.reasoning_control import (
    EmptyThinkPrefixStripper,
    strip_empty_think_prefix,
)

_OPTIONS = BackendOptions(
    api_base="https://vllm.example/v1",
    api_key="key",
    model_name="qwen3.6-35b-a3b",
    max_tokens=1024,
    stream_enabled=False,
    reasoning_control="none",
)

_TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    }
]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>\n\n</think>\n\nOK", "OK"),
        ("<think></think>OK", "OK"),
        ("  \n\t<think>\n  \t\r\n</think> \n OK", "OK"),
        ("<think>\n\n</think>", ""),
        ("<think>\n\n</think>\n\n  ", ""),
        ("", ""),
        ("   \n  ", "   \n  "),
        ("   \n  Hello", "   \n  Hello"),
        ("<think>real thought</think>\nHello", "<think>real thought</think>\nHello"),
        ("<think>\n  step 1\n</think>\nHello", "<think>\n  step 1\n</think>\nHello"),
        ("Here is an example: <think>\n\n</think>\nDone.", "Here is an example: <think>\n\n</think>\nDone."),
        ("```xml\n<think>\n\n</think>\n```", "```xml\n<think>\n\n</think>\n```"),
        ("<think>\n\n", "<think>\n\n"),
        ("<think", "<think"),
        ("<thinking>\n\n</thinking>\nOK", "<thinking>\n\n</thinking>\nOK"),
        ("<think>\n</other>\nOK", "<think>\n</other>\nOK"),
        ("</think>\n\nOK", "</think>\n\nOK"),
    ],
)
@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 100])
def test_empty_think_prefix_stripper_matches_non_stream_across_chunk_splits(
    raw: str, expected: str, chunk_size: int
) -> None:
    assert strip_empty_think_prefix(raw) == expected
    stripper = EmptyThinkPrefixStripper()
    emitted: list[str] = []
    for idx in range(0, len(raw), chunk_size):
        out = stripper.feed(raw[idx : idx + chunk_size])
        if out:
            emitted.append(out)
    tail = stripper.finish()
    if tail:
        emitted.append(tail)
    assert "".join(emitted) == expected


def test_empty_think_prefix_stripper_bounds_buffer_on_large_whitespace_stream() -> None:
    stripper = EmptyThinkPrefixStripper()
    limit = EmptyThinkPrefixStripper._MAX_BUFFER_CHARS
    emitted: list[str] = []
    for _ in range(10):
        out = stripper.feed(" " * 1000)
        assert len(stripper._buf) <= limit
        if out:
            emitted.append(out)
    out = stripper.feed("Hello")
    if out:
        emitted.append(out)
    tail = stripper.finish()
    if tail:
        emitted.append(tail)
    assert "".join(emitted) == (" " * 10000) + "Hello"


@pytest.mark.parametrize("stream", [False, True])
def test_openai_backend_strips_empty_think_prefix_stream_and_non_stream(stream: bool) -> None:
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=stream))
    chunks_seen: list[str] = []

    def non_stream(*_args, **_kwargs):
        return {
            "choices": [{"message": {"role": "assistant", "content": "\n<think>\n\n</think>\n\nFinal answer."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8},
        }

    def events(*_args, **_kwargs):
        for piece in ("\n<th", "ink>", "\n", "\n</th", "ink>\n", "\nFinal ", "answer."):
            yield json.dumps({"choices": [{"delta": {"content": piece}}]})
        yield json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 8}})
        yield "[DONE]"

    backend.request_json = non_stream
    backend.request_stream = events
    backend.request_stream_iter = events

    resp = backend.generate("Say hi", on_chunk=chunks_seen.append if stream else None)
    assert resp.text == "Final answer."
    assert resp.assistant_content_blocks == [{"type": "text", "text": "Final answer."}]
    assert resp.model_call_diagnostic["response_shape"] == "visible_text"
    assert resp.model_call_diagnostic["text_chars"] == len("Final answer.")
    if stream:
        assert "".join(chunks_seen) == "Final answer."
        assert all("<think>" not in c and "</think>" not in c for c in chunks_seen)


def test_openai_backend_stream_without_on_chunk_strips_empty_think_prefix() -> None:
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=True))

    def events(*_args, **_kwargs):
        for piece in ("<think>", "\n\n", "</think>", "\n\nOK"):
            yield json.dumps({"choices": [{"delta": {"content": piece}}]})
        yield json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    backend.request_stream = events
    resp = backend.generate("Say OK")
    assert resp.text == "OK"
    assert resp.assistant_content_blocks == [{"type": "text", "text": "OK"}]


@pytest.mark.parametrize("stream", [False, True])
def test_openai_backend_strips_empty_think_prefix_before_tool_call(stream: bool) -> None:
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=stream))
    chunks_seen: list[str] = []

    def non_stream(*_args, **_kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "<think>\n\n</think>\n\n",
                        "tool_calls": [
                            {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }

    def events(*_args, **_kwargs):
        yield json.dumps({"choices": [{"delta": {"content": "<think>\n"}}]})
        yield json.dumps({"choices": [{"delta": {"content": "\n</think>\n\n"}}]})
        yield json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "call_1", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        )
        yield "[DONE]"

    backend.request_json = non_stream
    backend.request_stream = events
    backend.request_stream_iter = events

    resp = backend.generate("Read a.py", tools=_TOOLS, on_chunk=chunks_seen.append if stream else None)
    assert resp.text == ""
    assert resp.tool_use_blocks == [{"id": "call_1", "name": "read_file", "input": {"path": "a.py"}}]
    assert resp.assistant_content_blocks == [{"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "a.py"}}]
    assert resp.model_call_diagnostic["response_shape"] == "complete_tool_block"
    assert chunks_seen == []


@pytest.mark.parametrize("stream", [False, True])
def test_openai_backend_only_empty_think_with_tools_reports_empty_response(stream: bool) -> None:
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=stream))
    backend.request_json = lambda *_args, **_kwargs: {
        "choices": [{"message": {"role": "assistant", "content": "<think>\n\n</think>\n"}, "finish_reason": "stop"}]
    }

    def events(*_args, **_kwargs):
        yield json.dumps({"choices": [{"delta": {"content": "<think>\n\n</think>"}}]})
        yield json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    backend.request_stream = events
    with pytest.raises(ProviderResponseError, match="没有文本或工具调用"):
        backend.generate("继续", tools=_TOOLS)


def test_openai_backend_preserves_reasoning_field_and_legitimate_content_tags() -> None:
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=True))
    thinking_seen: list[str] = []
    chunks_seen: list[str] = []

    def events(*_args, **_kwargs):
        yield json.dumps({"choices": [{"delta": {"reasoning": "真实思考"}}]})
        yield json.dumps({"choices": [{"delta": {"content": "<think>\n\n</think>\n\nShow: <think>\n\n</think>"}}]})
        yield json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    backend.request_stream_iter = events
    resp = backend.generate(
        "Explain tag",
        on_chunk=chunks_seen.append,
        on_thinking_delta=thinking_seen.append,
    )
    assert "".join(thinking_seen) == "真实思考"
    assert resp.text == "Show: <think>\n\n</think>"
    assert "".join(chunks_seen) == "Show: <think>\n\n</think>"
    assert resp.assistant_content_blocks[0] == {"type": "thinking", "thinking": "真实思考"}
