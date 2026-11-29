"""Item #7：可配置的流式模型首包后总墙钟守卫（model_call_max_seconds）回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_changes import ChangeOrigin, WritePaths, set_parameter
from agent_py_agent.agent.settings.parameter_registry import (
    SAFETY_FREE,
    applied_value,
    applied_value_with,
    parameter_registry,
    search_parameters,
)
from agent_py_agent.agent.settings.user_config_capability import (
    TUNABLE_KEYS,
    packaged_config_path,
)


def _openai_config(*, max_seconds: int = 10) -> AgentConfig:
    return AgentConfig(
        model_backend="openai_compatible",
        api_base="https://example.invalid/v1",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        model_call_max_seconds=max_seconds,
    )


def _anthropic_config(*, max_seconds: int = 10) -> AgentConfig:
    return AgentConfig(
        model_backend="anthropic_compatible",
        api_base="https://example.invalid",
        api_key="test-key",
        model_name="claude-test",
        stream_enabled=True,
        model_call_max_seconds=max_seconds,
    )


def _responses_config(*, max_seconds: int = 10) -> AgentConfig:
    return AgentConfig(
        model_backend="openai_responses",
        api_base="https://example.invalid/v1",
        api_key="test-key",
        model_name="gpt-test",
        stream_enabled=True,
        model_call_max_seconds=max_seconds,
    )


def test_model_call_max_seconds_wired_through_yaml_config_registry_and_tunable_keys(
    tmp_path: Path,
) -> None:
    packaged = load_config(packaged_config_path())
    assert packaged.model_call_max_seconds == 900
    assert AgentConfig().model_call_max_seconds == 900
    assert AgentConfig(model_call_max_seconds=0).model_call_max_seconds == 0

    with pytest.raises(ValueError, match="model_call_max_seconds"):
        AgentConfig(model_call_max_seconds=-1)
    with pytest.raises(ValueError, match="model_call_max_seconds"):
        AgentConfig(model_call_max_seconds=True)

    registry = parameter_registry()
    spec = registry["model_call_max_seconds"]
    assert spec.default == 900
    assert spec.value_type == "int"
    assert spec.category == "模型请求"
    assert spec.safety == SAFETY_FREE
    assert spec.writable is True and spec.user_editable is True
    assert spec.unit == "秒"
    assert spec.range == "≥0"
    assert spec.owner_module == "backends"
    assert spec.reader == "agent/backends/http"
    assert "0" in spec.description and "流式" in spec.description

    assert "model_call_max_seconds" in TUNABLE_KEYS
    tunable = TUNABLE_KEYS["model_call_max_seconds"]
    assert tunable.validate("0") == (True, "", 0)
    assert tunable.validate("1200") == (True, "", 1200)
    assert tunable.validate("-1")[0] is False
    assert tunable.validate("1.5")[0] is False
    assert tunable.validate(True)[0] is False

    assert any(item.key == "model_call_max_seconds" for item in search_parameters("model_call_max_seconds"))
    assert applied_value("model_call_max_seconds", AgentConfig(model_call_max_seconds=600))[0] == 600
    assert applied_value_with("model_call_max_seconds", "0", AgentConfig())[0] == 0

    user_cfg = tmp_path / "user.yaml"
    user_cfg.write_text("model_backend: echo\n", encoding="utf-8")
    receipt = set_parameter(
        "model_call_max_seconds",
        "600",
        paths=WritePaths(user_path=user_cfg),
        origin=ChangeOrigin("model", "adjust stream wall guard"),
    )
    assert receipt["ok"] is True
    assert load_config(user_cfg).model_call_max_seconds == 600


@pytest.mark.parametrize("use_on_chunk", [True, False])
def test_openai_stream_wall_guard_starts_post_ttft_closes_stream_and_returns_length_outcome(
    monkeypatch: pytest.MonkeyPatch, use_on_chunk: bool,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    stream_closed = [False]
    chunks_seen: list[str] = []

    def fake_post_stream_iter(_request):
        try:
            # 首包预填充耗时 25s（远超 model_call_max_seconds=10），首包后才开始计时
            clock[0] = 25.0
            yield json.dumps({"choices": [{"index": 0, "delta": {"content": "hello "}}]})
            clock[0] = 30.0
            yield json.dumps({"choices": [{"index": 0, "delta": {"content": "world"}}]})
            # 到达首包后 10s 上限（25 + 10 = 35）
            clock[0] = 36.0
            yield json.dumps({"choices": [{"index": 0, "delta": {"content": " runaway"}}]})
            clock[0] = 37.0
            yield "[DONE]"
        finally:
            stream_closed[0] = True

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_compatible", _openai_config(max_seconds=10))
    response = backend.generate("hi", on_chunk=chunks_seen.append if use_on_chunk else None)

    assert stream_closed[0] is True
    assert response.truncated is True
    assert response.stop_reason == "length"
    assert response.runtime_status == "unfinished"
    assert response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert response.turn_end_reason == "max-tokens"
    assert response.text == "hello world"
    assert response.tool_use_blocks == []
    if use_on_chunk:
        assert "".join(chunks_seen) == "hello world"


def test_openai_stream_wall_guard_discards_incomplete_tool_call_with_length_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    stream_closed = [False]

    def fake_post_stream_iter(_request):
        try:
            clock[0] = 105.0
            yield json.dumps({
                "choices": [{
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "write_file", "arguments": '{"path":'}}]},
                }]
            })
            clock[0] = 116.0
            yield json.dumps({
                "choices": [{
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"a.txt","content":"loop"'}}]},
                }]
            })
        finally:
            stream_closed[0] = True

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_compatible", _openai_config(max_seconds=10))
    response = backend.generate("write file", on_chunk=lambda _c: None)

    assert stream_closed[0] is True
    assert response.truncated is True
    assert response.stop_reason == "length"
    assert response.runtime_status == "unfinished"
    assert response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert response.turn_end_reason == "max-tokens"
    assert response.tool_use_blocks == []
    assert response.truncated_tool_names == ["write_file"]


def test_anthropic_stream_wall_guard_returns_recoverable_max_tokens_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    stream_closed = [False]

    def fake_post_stream_iter(_request):
        try:
            clock[0] = 50.0
            yield json.dumps({"type": "message_start", "message": {"usage": {"input_tokens": 100}}})
            clock[0] = 52.0
            yield json.dumps({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
            clock[0] = 55.0
            yield json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "part-1"}})
            clock[0] = 61.0
            yield json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " runaway"}})
        finally:
            stream_closed[0] = True

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("anthropic_compatible", _anthropic_config(max_seconds=10))
    response = backend.generate("hi", on_chunk=lambda _c: None)

    assert stream_closed[0] is True
    assert response.truncated is True
    assert response.stop_reason == "max_tokens"
    assert response.runtime_status == "unfinished"
    assert response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert response.turn_end_reason == "max-tokens"
    assert response.text == "part-1"


def test_responses_stream_wall_guard_returns_recoverable_max_output_tokens_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    stream_closed = [False]

    def fake_post_stream_iter(_request):
        try:
            clock[0] = 30.0
            yield json.dumps({"type": "response.output_text.delta", "delta": "alpha "})
            clock[0] = 35.0
            yield json.dumps({"type": "response.output_text.delta", "delta": "beta"})
            clock[0] = 41.0
            yield json.dumps({"type": "response.output_text.delta", "delta": " runaway"})
        finally:
            stream_closed[0] = True

    monkeypatch.setattr(http, "post_stream_iter", fake_post_stream_iter)
    backend = get_backend("openai_responses", _responses_config(max_seconds=10))
    response = backend.generate("hi", on_chunk=lambda _c: None)

    assert stream_closed[0] is True
    assert response.truncated is True
    assert response.stop_reason == "max_output_tokens"
    assert response.runtime_status == "unfinished"
    assert response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert response.turn_end_reason == "max-tokens"
    assert response.text == "alpha beta"


def test_stream_wall_guard_disabled_at_zero_and_preserves_natural_finish_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])

    def long_healthy_stream(_request):
        clock[0] = 10.0
        yield json.dumps({"choices": [{"index": 0, "delta": {"content": "ok"}}]})
        clock[0] = 5000.0
        yield json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    monkeypatch.setattr(http, "post_stream_iter", long_healthy_stream)
    disabled = get_backend("openai_compatible", _openai_config(max_seconds=0))
    res = disabled.generate("hi", on_chunk=lambda _c: None)
    assert res.truncated is False and res.stop_reason == "stop" and res.text == "ok"

    # 恰好在到期瞬间收到的自然终态帧不被误改写成 length
    def natural_terminal_at_deadline(_request):
        clock[0] = 10.0
        yield json.dumps({"choices": [{"index": 0, "delta": {"content": "done"}}]})
        clock[0] = 25.0
        yield json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    monkeypatch.setattr(http, "post_stream_iter", natural_terminal_at_deadline)
    guarded = get_backend("openai_compatible", _openai_config(max_seconds=10))
    natural = guarded.generate("hi", on_chunk=lambda _c: None)
    assert natural.truncated is False and natural.stop_reason == "stop" and natural.text == "done"

    # 真实传输异常原样传播，不伪装成 length
    def failing_stream(_request):
        clock[0] = 10.0
        yield json.dumps({"choices": [{"index": 0, "delta": {"content": "partial"}}]})
        clock[0] = 25.0
        raise ProviderTimeoutError("stream idle expired", stage="stream_idle")

    monkeypatch.setattr(http, "post_stream_iter", failing_stream)
    with pytest.raises(ProviderTimeoutError):
        guarded.generate("hi", on_chunk=lambda _c: None)
