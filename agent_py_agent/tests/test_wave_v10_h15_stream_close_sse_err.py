"""验证流收尾不依赖循环 GC，且 SSE 失败保留服务商诊断。"""

import gc
import json
import weakref
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.backends import BackendOptions, anthropic, gateway_helpers, openai_chat
from agent_py_agent.agent.backends.errors import (
    ProviderContextWindowError,
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.backends.http import provider_stream_scope
from agent_py_agent.agent.backends.stream_parsers import (
    anthropic_stream_events,
    openai_stream_events,
)
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallLedger, ModelCallStartedParams


@pytest.fixture
def without_cyclic_gc():
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def test_cleanup_failure_preserves_provider_error():
    class BrokenClose:
        def close(self):
            raise OSError("fixture close diagnostic")

    primary = ProviderTransientError("fixture overloaded")
    with pytest.raises(ProviderTransientError) as caught, provider_stream_scope(BrokenClose()):
        raise primary
    assert caught.value is primary
    assert caught.value.__notes__ == ["模型响应流清理失败。"]
    with pytest.raises(OSError, match="fixture close diagnostic"), provider_stream_scope(BrokenClose()):
        pass


@pytest.mark.parametrize("provider", ["anthropic", "openai_chat"])
def test_unlimited_backend_closes_suspended_stream_before_collector_error_escapes(
    monkeypatch, without_cyclic_gc, provider,
):
    closed = []

    def stream_lines():
        try:
            yield "first line"
            pytest.fail("收集器失败后仍在消费流")
        finally:
            closed.append(True)

    def broken_collector(lines, *, on_chunk, on_thinking_delta, on_tool_input_progress):
        assert next(lines) == "first line"
        assert not closed
        raise RuntimeError("collector interrupted")

    options = BackendOptions("https://example.test/v1", "fixture", "fixture", stream_enabled=True)
    stream = stream_lines()
    if provider == "anthropic":
        backend = anthropic.AnthropicCompatibleBackend(options)
        monkeypatch.setattr(anthropic, "collect_anthropic_stream_with_completion", broken_collector)

        def collect():
            return anthropic._anthropic_stream_text_once(backend, {}, {}, anthropic._StreamCallbacks())
    else:
        backend = openai_chat.OpenAICompatibleBackend(options)
        monkeypatch.setattr(openai_chat, "collect_openai_stream_with_completion", broken_collector)

        def collect():
            return backend._generate_stream({}, {}, openai_chat._StreamObservers())

    monkeypatch.setattr(backend, "request_stream", lambda path, payload, headers: stream)
    assert backend.provider_max_concurrent_requests == 0
    try:
        with pytest.raises(RuntimeError, match="collector interrupted"):
            collect()
        assert closed == [True]
    finally:
        stream.close()


@pytest.mark.parametrize("backend_type", [
    anthropic.AnthropicCompatibleBackend,
    openai_chat.OpenAICompatibleBackend,
])
@pytest.mark.parametrize("event_error", [False, True], ids=["terminal", "provider-error"])
def test_http_response_closes_when_provider_stops_before_tail(
    monkeypatch, without_cyclic_gc, backend_type, event_error,
):
    if backend_type is anthropic.AnthropicCompatibleBackend:
        first = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial"}}
        terminal = json.dumps({"type": "message_stop"})
        tail = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ignored"}}
    else:
        first = {"choices": [{"delta": {"content": "partial"}}]}
        terminal = "[DONE]"
        tail = {"choices": [{"delta": {"content": "ignored"}}]}
    if event_error:
        terminal = json.dumps({"type": "error", "error": {"type": "overloaded_error"}})
    body = "".join(f"data: {line}\n\n" for line in (json.dumps(first), terminal, json.dumps(tail))).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    opened_responses, retained_streams, chunks = [], [], []
    real_open = gateway_helpers._gateway_urlopen

    def capture_response(req, request):
        response = real_open(req, request)
        assert not response.closed
        opened_responses.append(response)
        return response

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        options = BackendOptions(
            f"http://127.0.0.1:{server.server_port}", "fixture", "fixture",
            request_timeout=5, stream_enabled=True,
        )
        backend = backend_type(options)
        real_stream = backend.request_stream_iter

        def retain_stream(path, payload, headers, *, options=None):
            stream = real_stream(path, payload, headers, options=options)
            retained_streams.append(stream)
            return stream

        monkeypatch.setattr(gateway_helpers, "_gateway_urlopen", capture_response)
        monkeypatch.setattr(backend, "request_stream_iter", retain_stream)
        assert backend.provider_max_concurrent_requests == 0

        server_thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        server_thread.start()
        try:
            if event_error:
                with pytest.raises(ProviderTransientError) as caught:
                    backend.generate("fixture", on_chunk=chunks.append)
                assert caught.value.details["provider_error"]["type"] == "overloaded_error"
            else:
                response = backend.generate("fixture", on_chunk=chunks.append)
                assert response.text == "partial"
                assert not response.truncated
            assert "".join(chunks) == "partial"
            assert len(retained_streams) == len(opened_responses) == 1
            assert opened_responses[0].closed
        finally:
            for stream in retained_streams:
                stream.close()
            server.shutdown()
            server_thread.join(timeout=5)


def _parked_steps():
    call_id = "wave-v10-stream-collector-failure"
    ledger = ModelCallLedger()
    ledger.started(ModelCallStartedParams(
        call_id=call_id, backend="fixture", model="fixture", input_tokens=0, output_tokens_estimate=0,
    ))
    state = SimpleNamespace(call_id=call_id, ledger=ledger, liveness=SimpleNamespace())
    agent = SimpleNamespace(backend=None, config=SimpleNamespace(request_timeout=3.0))
    request = SimpleNamespace(agent=agent, prompt="fixture")
    return generation._generate_through_wall_guard_steps(request, state, force_park=True)


def test_parked_generator_releases_error_result_during_exception_propagation(without_cyclic_gc):
    steps = _parked_steps()
    next(steps)
    failure = RuntimeError("collector interrupted")
    result = generation._BackendGenerateResult(exc=failure)
    result_ref = weakref.ref(result)
    try:
        with pytest.raises(RuntimeError) as caught:
            steps.send(result)
        del result
        assert caught.value is failure
        assert result_ref() is None
    finally:
        steps.close()


def test_sync_driver_releases_queue_result_and_parked_outcome_without_cyclic_gc(monkeypatch, without_cyclic_gc):
    failure = RuntimeError("collector interrupted")
    result_type = generation._BackendGenerateResult
    result_refs = []

    def track_result(response=None, exc=None):
        result = result_type(response=response, exc=exc)
        result_refs.append(weakref.ref(result))
        return result

    def deliver_failure(parked):
        parked.results.put(track_result(exc=failure))

    monkeypatch.setattr(generation, "_BackendGenerateResult", track_result)
    monkeypatch.setattr(generation._ParkedModelCall, "start", deliver_failure)
    with pytest.raises(RuntimeError) as caught:
        generation.drive_model_steps(_parked_steps())
    assert caught.value is failure
    assert len(result_refs) == 2
    assert all(result_ref() is None for result_ref in result_refs)


@pytest.mark.parametrize(
    ("parse", "first_chunk", "error_fields", "expected", "error_code"),
    [
        (
            anthropic_stream_events,
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial"}},
            {"type": "error", "error": {"type": "overloaded_error"}},
            ProviderTransientError,
            None,
        ),
        (
            openai_stream_events,
            {"choices": [{"delta": {"content": "partial"}}]},
            {"error": {"code": "rate_limit_exceeded", "type": "rate_limit_error"}},
            ProviderUsageLimitError,
            None,
        ),
        (
            openai_stream_events,
            {"choices": [{"delta": {"content": "partial"}}]},
            {"type": "error", "error": {"code": "future_provider_code", "type": "future_provider_type"}},
            ProviderResponseError,
            "MODEL_RESPONSE_FAILED",
        ),
    ],
)
def test_sse_error_preserves_provider_classification_and_redacted_details(
    parse, first_chunk, error_fields, expected, error_code,
):
    secret = "fixture-private-token"
    upstream = error_fields["error"]

    def lines():
        yield json.dumps(first_chunk)
        yield json.dumps({
            **error_fields,
            "error": {**upstream, "message": f"upstream refused Bearer {secret}", "raw": secret},
        })
        pytest.fail("收到服务商错误后仍在消费流")

    events = parse(lines())
    assert next(events).content == "partial"
    with pytest.raises(expected) as caught:
        next(events)
    error = caught.value
    assert type(error) is expected
    if error_code is not None:
        assert error.error_code == error_code
    assert error.details["provider_error"] == {**upstream, "message": "upstream refused Bearer <redacted>"}
    assert error.details["details_truncated"] is True
    assert secret not in str(error)


@pytest.mark.parametrize(
    ("provider_error", "expected"),
    [
        ({"type": "authentication_error"}, ProviderRequestRejectedError),
        ({"code": "insufficient_quota"}, ProviderQuotaExhaustedError),
        ({"code": "context_length_exceeded"}, ProviderContextWindowError),
    ],
)
@pytest.mark.parametrize("parse", [anthropic_stream_events, openai_stream_events])
def test_sse_errors_use_existing_recovery_types(parse, provider_error, expected):
    with pytest.raises(expected) as caught:
        list(parse([json.dumps({"type": "error", "error": provider_error})]))
    assert type(caught.value) is expected
    assert caught.value.details["provider_error"] == provider_error


@pytest.mark.parametrize("malformed_delta", [None, "unexpected", []])
def test_anthropic_ignores_malformed_deltas_and_keeps_stream_completion(malformed_delta):
    lines = map(json.dumps, [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": malformed_delta},
        {"type": "message_delta", "delta": malformed_delta},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "valid"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ])
    text, _, _, completion = anthropic.collect_anthropic_stream_with_completion(lines)
    assert text == "valid"
    assert completion.saw_message_stop
    assert completion.stop_reason == "end_turn"
