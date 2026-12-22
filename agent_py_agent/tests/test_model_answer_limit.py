"""一次模型答案再长也只收到上限为止：停止读取、关闭连接、保留收到的部分、不再叫模型。"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent_py_agent.agent.backends import gateway_helpers, gateway_request_limits, http
from agent_py_agent.agent.backends.errors import ProviderResponseError
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
from agent_py_agent.agent.settings.config import AgentConfig

_CHUNK = "abcdefg " * 512


def _chat(delta: dict) -> bytes:
    return b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}).encode() + b"\n\n"


def _event(value: dict) -> bytes:
    return b"data: " + json.dumps(value).encode() + b"\n\n"


_ENDLESS = {
    "chat-text": ("openai_compatible", _chat({"content": "前文 "}), _chat({"content": _CHUNK})),
    "chat-reasoning": ("openai_compatible", _chat({"content": "前文 "}), _chat({"reasoning_content": _CHUNK})),
    "chat-tool-arguments": (
        "openai_compatible",
        _chat({"content": "前文 "}) + _chat({"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "write_file", "arguments": '{"path": "a.txt", "content": "'}}]}),
        _chat({"tool_calls": [{"index": 0, "function": {"arguments": _CHUNK}}]}),
    ),
    "chat-one-line": ("openai_compatible", _chat({"content": "前文 "}) + b'data: {"choices": [', b"x" * 65536),
    "chat-after-the-end": (
        "openai_compatible",
        _chat({"content": "前文 "}) + _event({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        _chat({"content": _CHUNK}),
    ),
    "messages-text": (
        "anthropic_compatible",
        _event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        + _event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "前文 "}}),
        _event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": _CHUNK}}),
    ),
    "responses-text": (
        "openai_responses",
        _event({"type": "response.output_text.delta", "delta": "前文 "}),
        _event({"type": "response.output_text.delta", "delta": _CHUNK}),
    ),
}


class _Endless:
    """Loopback provider: writes `block` until the client hangs up, counts requests."""

    def __init__(self, status: int, head: bytes, block: bytes) -> None:
        self.requests, self.hung_up = [], threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                owner.requests.append(self.path)
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
                self.end_headers()
                try:
                    self.wfile.write(head)
                    while True:
                        self.wfile.write(block)
                except OSError:
                    owner.hung_up.set()
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self) -> _Endless:
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def _backend(kind: str, base: str, *, stream: bool = True, max_seconds: int = 60):
    return get_backend(kind, AgentConfig(
        model_backend=kind, api_base=base + ("" if kind == "anthropic_compatible" else "/v1"), api_key="test-key",
        model_name="endless", stream_enabled=stream, model_call_max_seconds=max_seconds))


@pytest.fixture(autouse=True)
def small_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http, "MODEL_ANSWER_MAX_CHARS", 200_000)
    monkeypatch.setattr(gateway_helpers, "MODEL_EVENT_MAX_BYTES", 300_000)
    monkeypatch.setattr(gateway_request_limits, "MODEL_EVENT_MAX_BYTES", 300_000)
    monkeypatch.setattr(gateway_request_limits, "PROVIDER_ERROR_MAX_BYTES", 100_000)


@pytest.mark.parametrize("live", [True, False], ids=["live", "collected"])
@pytest.mark.parametrize("case", list(_ENDLESS))
def test_endless_answer_is_cut_once_and_keeps_what_fits(case: str, live: bool) -> None:
    kind, head, block = _ENDLESS[case]
    shown: list[str] = []
    with _Endless(200, head, block) as provider:
        response = _backend(kind, provider.base, max_seconds=60 if live else 0).generate(
            "hi", on_chunk=shown.append if live else None)
        assert provider.hung_up.wait(10), "the connection must be closed, not read to the end"
    assert len(provider.requests) == 1
    assert (response.runtime_status, response.runtime_reason) == ("error", "MODEL_ANSWER_TOO_LONG")
    assert response.text.startswith("前文 ") and len(response.text) <= 200_000
    assert response.truncated is True and response.tool_use_blocks == []
    if live:
        assert "".join(shown) == response.text


def test_whole_answer_without_streaming_is_refused_at_the_limit() -> None:
    with _Endless(200, b'{"choices": [{"message": {"content": "', b"x" * 65536) as provider:
        with pytest.raises(ProviderResponseError) as caught:
            _backend("openai_compatible", provider.base, stream=False).generate("hi")
        assert provider.hung_up.wait(10)
    assert caught.value.error_code == "PROVIDER_RESPONSE_TOO_LARGE" and len(provider.requests) == 1


def test_endless_error_page_keeps_the_status_and_only_its_beginning() -> None:
    with _Endless(400, b'{"error": {"message": "bad request"', b"x" * 65536) as provider:
        with pytest.raises(Exception) as caught:
            _backend("openai_compatible", provider.base).generate("hi")
        assert provider.hung_up.wait(10)
    assert "400" in str(caught.value)
    assert max(len(str(error)) for error in (caught.value, caught.value.__cause__)) < 200_000


@pytest.mark.parametrize("code", ["MODEL_ANSWER_TOO_LONG", "PROVIDER_RESPONSE_TOO_LARGE"])
def test_the_user_reads_what_happened_and_what_to_do(code: str) -> None:
    message = gateway_client_error_message(code)
    assert "停止接收" in message and "继续" in message
