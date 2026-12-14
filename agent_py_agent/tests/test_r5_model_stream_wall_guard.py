"""Item #7：可配置的流式模型首包后总墙钟守卫（model_call_max_seconds）回归测试。"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.errors import ProviderTimeoutError, ProviderTransientError
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.backends.gateway_helpers import GatewayRequest
from agent_py_agent.agent.backends.provider_backoff import provider_shared_backoff_open_seconds
from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, register_interruptible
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

    # 在截止前到达的自然终态帧原样保留，不被误改写成 length
    def natural_terminal_before_deadline(_request):
        clock[0] = 10.0
        yield json.dumps({"choices": [{"index": 0, "delta": {"content": "done"}}]})
        clock[0] = 19.0
        yield json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    monkeypatch.setattr(http, "post_stream_iter", natural_terminal_before_deadline)
    guarded = get_backend("openai_compatible", _openai_config(max_seconds=10))
    natural = guarded.generate("hi", on_chunk=lambda _c: None)
    assert natural.truncated is False and natural.stop_reason == "stop" and natural.text == "done"

    # ASTRA-A01: 超过首包后截止时间才到达的自然 stop 帧不得按自然完成收口，必须走可恢复 length
    late_closed = [False]

    def late_terminal_after_deadline(_request):
        try:
            clock[0] = 10.0
            yield json.dumps({"choices": [{"index": 0, "delta": {"content": "done"}}]})
            clock[0] = 25.0
            yield json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            yield "[DONE]"
        finally:
            late_closed[0] = True

    monkeypatch.setattr(http, "post_stream_iter", late_terminal_after_deadline)
    late = guarded.generate("hi", on_chunk=lambda _c: None)
    assert late_closed[0] is True
    assert late.truncated is True
    assert late.stop_reason == "length"
    assert late.runtime_status == "unfinished"
    assert late.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert late.text == "done"

    # 真实传输异常原样传播，不伪装成 length
    def failing_stream(_request):
        clock[0] = 10.0
        yield json.dumps({"choices": [{"index": 0, "delta": {"content": "partial"}}]})
        clock[0] = 25.0
        raise ProviderTimeoutError("stream idle expired", stage="stream_idle")

    monkeypatch.setattr(http, "post_stream_iter", failing_stream)
    with pytest.raises(ProviderTimeoutError):
        guarded.generate("hi", on_chunk=lambda _c: None)


class _RealWallGuardServer:
    """本地真实 loopback SSE 测试服务器，记录首帧送出与对端断连观测。"""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.first_frame_sent = threading.Event()
        self.peer_disconnected = threading.Event()
        self.request_count = 0
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                with owner._lock:
                    owner.request_count += 1
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length:
                    self.rfile.read(length)
                if self.path == "/v1/reset-after-first/chat/completions":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    chunk = f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": "half"}}]})}\n\n'.encode()
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                    # 不发送 0\r\n\r\n 结束块直接断开，触发真实 IncompleteRead -> ProviderTransientError
                    # HTTP/1.1 复用时，仅从 do_POST 返回会等待下一请求，并不会断开连接。
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                if self.path == "/v1/healthy/chat/completions":
                    self._send_sse({"choices": [{"index": 0, "delta": {"content": "ok"}}]})
                    self._send_sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                    self._send_raw(b"data: [DONE]\n\n")
                    return
                if self.path == "/v1/silence/chat/completions":
                    self._send_sse({"choices": [{"index": 0, "delta": {"content": "first"}}]})
                    owner.first_frame_sent.set()
                    self._wait_and_probe_disconnect(max_seconds=2.5)
                    return
                if self.path == "/v1/late-stop/chat/completions":
                    self._send_sse({"choices": [{"index": 0, "delta": {"content": "hello"}}]})
                    owner.first_frame_sent.set()
                    if not owner.stop_event.wait(0.22):
                        try:
                            self._send_sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                            self._send_raw(b"data: [DONE]\n\n")
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            owner.peer_disconnected.set()
                    return
                if self.path == "/v1/slow-prefill/chat/completions":
                    if owner.stop_event.wait(0.18):
                        return
                    self._send_sse({"choices": [{"index": 0, "delta": {"content": "after-prefill"}}]})
                    self._send_sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                    self._send_raw(b"data: [DONE]\n\n")
                    return
                if self.path == "/v1/tool-silence/chat/completions":
                    self._send_sse({
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "write_file", "arguments": '{"path":'},
                                }]
                            },
                        }]
                    })
                    owner.first_frame_sent.set()
                    self._wait_and_probe_disconnect(max_seconds=2.0)
                    return
                if self.path == "/v1/anthropic-silence/v1/messages":
                    self._send_sse({"type": "message_start", "message": {"usage": {"input_tokens": 12}}})
                    self._send_sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
                    self._send_sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ant-1"}})
                    owner.first_frame_sent.set()
                    self._wait_and_probe_disconnect(max_seconds=2.0)
                    return
                if self.path == "/v1/responses-silence/responses":
                    self._send_sse({"type": "response.output_text.delta", "delta": "resp-1"})
                    owner.first_frame_sent.set()
                    self._wait_and_probe_disconnect(max_seconds=2.0)
                    return

            def _send_sse(self, payload: dict) -> None:
                self._send_raw(f"data: {json.dumps(payload)}\n\n".encode())

            def _send_raw(self, raw: bytes) -> None:
                self.wfile.write(raw)
                self.wfile.flush()

            def _wait_and_probe_disconnect(self, *, max_seconds: float) -> None:
                deadline = time.monotonic() + max_seconds
                while time.monotonic() < deadline and not owner.stop_event.is_set():
                    try:
                        # 仅用短间隔探测对端是否已关连接（不发数据帧）
                        self.connection.settimeout(0.05)
                        peek = self.connection.recv(1)
                        if peek == b"":
                            owner.peer_disconnected.set()
                            return
                    except TimeoutError:
                        continue
                    except OSError:
                        owner.peer_disconnected.set()
                        return

            def log_message(self, *_args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def reset_events(self) -> None:
        self.first_frame_sent.clear()
        self.peer_disconnected.clear()

    def close(self) -> None:
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)


@pytest.fixture
def real_wall_guard_server():
    srv = _RealWallGuardServer()
    try:
        yield srv
    finally:
        srv.close()


def _set_subsecond_wall_limit(backend, seconds: float) -> None:
    backend.config = SimpleNamespace(
        model_call_max_seconds=seconds,
        model_retry_backoff_seconds=(),
    )


def test_gateway_request_validates_post_ttft_max_seconds() -> None:
    for invalid in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="post_ttft_max_seconds"):
            GatewayRequest(
                api_base="http://127.0.0.1:9",
                api_key="test-key",
                path="/v1/chat/completions",
                payload={},
                headers={},
                timeout=10.0,
                post_ttft_max_seconds=invalid,
            )


def test_real_socket_post_ttft_silence_wakes_watchdog_closes_connection_and_returns_length(
    real_wall_guard_server: _RealWallGuardServer,
) -> None:
    # 先热身一次健康调用，确保常驻 stream-idle-watchdog 线程已懒启动，后续多次触发不再新增线程。
    healthy_cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/healthy",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=10,
        provider_max_concurrent_requests=1,
    )
    warm = get_backend("openai_compatible", healthy_cfg).generate("warm", on_chunk=lambda _c: None)
    assert warm.truncated is False and warm.text == "ok"

    threads_after_warmup = {t.ident for t in threading.enumerate() if t.is_alive()}

    silence_cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/silence",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=1,
        provider_max_concurrent_requests=1,
        model_http_max_idle_connections=2,
    )
    backend = get_backend("openai_compatible", silence_cfg)
    _set_subsecond_wall_limit(backend, 0.08)

    for use_on_chunk in (True, False, True):
        real_wall_guard_server.reset_events()
        chunks: list[str] = []
        started = time.monotonic()
        res = backend.generate("hi", on_chunk=chunks.append if use_on_chunk else None)
        elapsed = time.monotonic() - started

        assert real_wall_guard_server.first_frame_sent.is_set()
        assert elapsed < 0.75, f"blocking post-TTFT read outlived wall limit: elapsed={elapsed:.3f}s"
        assert res.truncated is True
        assert res.stop_reason == "length"
        assert res.runtime_status == "unfinished"
        assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
        assert res.turn_end_reason == "max-tokens"
        assert res.text == "first"
        if use_on_chunk:
            assert "".join(chunks) == "first"
        assert real_wall_guard_server.peer_disconnected.wait(0.5), "server did not observe socket close"

    # 无额外每流计时线程（仅复用了同一条常驻 stream-idle-watchdog）
    live_watchdog_threads = [t for t in threading.enumerate() if t.is_alive() and t.name == "stream-idle-watchdog"]
    assert len(live_watchdog_threads) == 1
    new_threads = {
        t.name
        for t in threading.enumerate()
        if t.is_alive() and t.ident not in threads_after_warmup and not t.name.startswith("Thread-")
    }
    assert new_threads == set()

    # 物理并发槽（limit=1）与共享退避窗口未被卡死或污染
    follow_up = get_backend("openai_compatible", healthy_cfg).generate("after", on_chunk=lambda _c: None)
    assert follow_up.truncated is False and follow_up.text == "ok"
    assert provider_shared_backoff_open_seconds() == 0.0


def test_real_socket_late_stop_frame_past_deadline_returns_length_not_stop(
    real_wall_guard_server: _RealWallGuardServer,
) -> None:
    cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/late-stop",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=1,
    )
    backend = get_backend("openai_compatible", cfg)
    _set_subsecond_wall_limit(backend, 0.05)

    started = time.monotonic()
    res = backend.generate("hi", on_chunk=lambda _c: None)
    elapsed = time.monotonic() - started

    assert real_wall_guard_server.first_frame_sent.is_set()
    assert elapsed < 0.20, f"watchdog should cut before 220ms late stop frame, got {elapsed:.3f}s"
    assert res.truncated is True
    assert res.stop_reason == "length"
    assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert res.text == "hello"

    # 直接调用 _iter_post_ttft_guarded_stream（Astra 复现形态：首帧立即，第二帧 120ms 后带 finish_reason=stop）
    source_closed = [False]

    def delayed_stop_source():
        try:
            yield json.dumps({"choices": [{"index": 0, "delta": {"content": "hello"}}]})
            time.sleep(0.12)
            yield json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            yield "[DONE]"
        finally:
            source_closed[0] = True

    _set_subsecond_wall_limit(backend, 0.03)
    guarded_lines = list(backend._iter_post_ttft_guarded_stream(delayed_stop_source(), path="/chat/completions"))
    assert source_closed[0] is True
    assert any('"finish_reason":"length"' in line for line in guarded_lines)
    assert not any('"finish_reason": "stop"' in line or '"finish_reason":"stop"' in line for line in guarded_lines)


def test_real_socket_pre_ttft_prefill_exceeding_max_seconds_still_succeeds(
    real_wall_guard_server: _RealWallGuardServer,
) -> None:
    cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/slow-prefill",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=5,
        model_call_max_seconds=1,
    )
    backend = get_backend("openai_compatible", cfg)
    # 首包等待 180ms > post_ttft 80ms，但首包到达后立即收口 -> 必须自然成功
    _set_subsecond_wall_limit(backend, 0.08)

    res = backend.generate("hi", on_chunk=lambda _c: None)
    assert res.truncated is False
    assert res.stop_reason == "stop"
    assert res.text == "after-prefill"


def test_real_socket_incomplete_tool_call_discarded_on_post_ttft_blocking_cutoff(
    real_wall_guard_server: _RealWallGuardServer,
) -> None:
    cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/tool-silence",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=1,
    )
    backend = get_backend("openai_compatible", cfg)
    _set_subsecond_wall_limit(backend, 0.06)

    started = time.monotonic()
    res = backend.generate("write file", on_chunk=lambda _c: None)
    elapsed = time.monotonic() - started

    assert elapsed < 0.75
    assert res.truncated is True
    assert res.stop_reason == "length"
    assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert res.tool_use_blocks == []
    assert res.truncated_tool_names == ["write_file"]


def test_real_socket_preserves_stop_idle_wall_clock_and_transport_error_contracts(
    real_wall_guard_server: _RealWallGuardServer,
) -> None:
    # 1) /stop 中断优先于 post_ttft 墙钟上限
    stop_cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/silence",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=10,
    )
    stop_backend = get_backend("openai_compatible", stop_cfg)
    _set_subsecond_wall_limit(stop_backend, 0.8)
    real_wall_guard_server.reset_events()
    interrupt_name = "test-r5-wall-guard-stop"
    with register_interruptible(interrupt_name):
        def trigger_stop() -> None:
            if real_wall_guard_server.first_frame_sent.wait(2.0):
                time.sleep(0.03)
                interrupt_by_name(interrupt_name)

        stopper = threading.Thread(target=trigger_stop, daemon=True)
        stopper.start()
        with pytest.raises(InterruptedError):
            stop_backend.generate("hi", on_chunk=lambda _c: None)
        stopper.join(timeout=2.0)

    # 2) 调用方显式 total_deadline_seconds（wall_clock）短于 post_ttft 上限时，保持 wall_clock 超时
    wall_backend = get_backend("openai_compatible", stop_cfg)
    _set_subsecond_wall_limit(wall_backend, 10.0)
    real_wall_guard_server.reset_events()
    with pytest.raises(ProviderTimeoutError) as wall_exc:
        list(
            wall_backend.request_stream_iter(
                "/chat/completions",
                {"model": "qwen-test", "messages": [{"role": "user", "content": "hi"}]},
                {"Authorization": "Bearer test-key", "Content-Type": "application/json"},
                options=http.StreamCallOptions(total_deadline_seconds=0.10),
            )
        )
    assert wall_exc.value.stage == "wall_clock"

    # 3) 空闲超时短于 post_ttft 上限时，保持 stream_idle 超时（不伪装成 length）
    idle_cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/silence",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=1,
        model_call_max_seconds=10,
    )
    idle_backend = get_backend("openai_compatible", idle_cfg)
    real_wall_guard_server.reset_events()
    with pytest.raises(ProviderTimeoutError) as idle_exc:
        idle_backend.generate("hi", on_chunk=lambda _c: None)
    assert idle_exc.value.stage == "stream_idle"

    # 4) 真实连接在期限前提前截断（未到 Content-Length），保持传输错误（不伪装成 length）
    reset_cfg = AgentConfig(
        model_backend="openai_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/reset-after-first",
        api_key="test-key",
        model_name="qwen-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=10,
    )
    reset_backend = get_backend("openai_compatible", reset_cfg)
    with pytest.raises(ProviderTransientError):
        reset_backend.generate("hi", on_chunk=lambda _c: None)


def test_real_socket_anthropic_and_responses_post_ttft_blocking_cutoff(
    real_wall_guard_server: _RealWallGuardServer,
) -> None:
    ant_cfg = AgentConfig(
        model_backend="anthropic_compatible",
        api_base=f"{real_wall_guard_server.base_url}/v1/anthropic-silence",
        api_key="test-key",
        model_name="claude-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=1,
    )
    ant_backend = get_backend("anthropic_compatible", ant_cfg)
    _set_subsecond_wall_limit(ant_backend, 0.06)
    started = time.monotonic()
    ant_res = ant_backend.generate("hi", on_chunk=lambda _c: None)
    assert time.monotonic() - started < 0.75
    assert ant_res.truncated is True
    assert ant_res.stop_reason == "max_tokens"
    assert ant_res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert ant_res.text == "ant-1"

    resp_cfg = AgentConfig(
        model_backend="openai_responses",
        api_base=f"{real_wall_guard_server.base_url}/v1/responses-silence",
        api_key="test-key",
        model_name="gpt-test",
        stream_enabled=True,
        request_timeout=10,
        model_call_max_seconds=1,
    )
    resp_backend = get_backend("openai_responses", resp_cfg)
    _set_subsecond_wall_limit(resp_backend, 0.06)
    started = time.monotonic()
    resp_res = resp_backend.generate("hi", on_chunk=lambda _c: None)
    assert time.monotonic() - started < 0.75
    assert resp_res.truncated is True
    assert resp_res.stop_reason == "max_output_tokens"
    assert resp_res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert resp_res.text == "resp-1"
