# LLM: Test native HTTP/WS request leases without relaxing cancellation, queue limits or close-failure cleanup; B5 releases at terminal.
# 模块用途: 核对物理请求排队、终态归还及异常资源回收，不让闲置socket占名额。
from __future__ import annotations

import gc
import io
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import gateway_helpers as http
from agent_py_agent.agent.backends import gateway_request_limits as limits
from agent_py_agent.agent.backends import request_scope as scope
from agent_py_agent.agent.backends.errors import (
    ProviderConnectionError,
    ProviderQueueTimeoutError,
    ProviderTimeoutError,
    ProviderTransientError,
)
from agent_py_agent.tests.test_provider_queue import wait_until


def request(limit=1, **options):
    req = http.GatewayRequest(api_base="http://transport.invalid", path="/v1/chat", api_key="fake",
                              payload={}, headers={}, timeout=2, **options)
    object.__setattr__(req, "provider_max_concurrent_requests", limit)
    return req


def opener(monkeypatch, operation):
    monkeypatch.setattr(http.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=operation))


def test_physical_json_requests_are_limited_through_body_read(monkeypatch):
    lock = threading.Lock()
    active = peak = 0

    class Body(io.BytesIO):
        def read(self, *args):
            nonlocal active
            time.sleep(0.06)
            result = super().read(*args)
            with lock:
                active -= 1
            return result

    def send(*args, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        return Body(b'{"ok":true}')

    opener(monkeypatch, send)
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda i: http.post_json(request(2)), range(10)))
    assert results == [{"ok": True}] * 10
    assert peak == 2
    assert scope.provider_endpoint_counts(request()) == (0, 0)


@pytest.mark.parametrize("discard", ["close", "gc"])
def test_partial_stream_discard_returns_slot(monkeypatch, discard):
    opener(monkeypatch, lambda *a, **k: io.BytesIO(b"data: first\n\ndata: second\n\n"))
    req = request()
    stream = http.post_stream_iter(req)
    assert next(stream) == "first"
    assert scope.provider_endpoint_counts(req) == (1, 0)
    if discard == "close":
        stream.close()
    else:
        del stream
        gc.collect()
    wait_until(lambda: scope.provider_endpoint_counts(req) == (0, 0))


@pytest.mark.parametrize("failure", [ValueError("parser"), TimeoutError("timeout"), InterruptedError("stop")])
def test_body_failures_return_slot(monkeypatch, failure):
    class Body(io.BytesIO):
        def read(self, *args):
            assert scope.provider_endpoint_counts(req) == (1, 0)
            raise failure

    req = request()
    opener(monkeypatch, lambda *a, **k: Body())
    with pytest.raises(ProviderTimeoutError if isinstance(failure, TimeoutError) else type(failure)):
        http.post_json(req)
    assert scope.provider_endpoint_counts(req) == (0, 0)


def test_open_failure_returns_slot(monkeypatch):
    def send(*a, **k):
        assert scope.provider_endpoint_counts(req) == (1, 0)
        raise ValueError("open failed")

    req = request(max_retries=0)
    opener(monkeypatch, send)
    with pytest.raises(ValueError):
        http.post_json(req)
    assert scope.provider_endpoint_counts(req) == (0, 0)


def test_429_releases_before_backoff_and_requeues_each_attempt(monkeypatch):
    req = request()
    attempts = []
    waits = []

    def send(*a, **k):
        assert scope.provider_endpoint_counts(req) == (1, 0)
        attempts.append(1)
        raise urllib.error.HTTPError(req.url, 429, "busy", {}, io.BytesIO(b'{"code":2062}'))

    def backoff(*a):
        waits.append(scope.provider_endpoint_counts(req))
        assert waits[-1] == (0, 0)
        # 模拟工具/子调用：退避阶段必须允许同一端点另一物理请求获得名额。
        scope.acquire_provider_request(req).release()

    opener(monkeypatch, send)
    monkeypatch.setattr(http, "_provider_retry_wait", backoff)
    with pytest.raises(ProviderTransientError):
        http.post_json(req)
    assert len(attempts) == 4 and waits == [(0, 0)] * 3
    assert scope.provider_endpoint_counts(req) == (0, 0)


def test_queue_does_not_spend_first_event_or_idle_timeout(monkeypatch):
    req = request(first_event_timeout=1)
    held = scope.acquire_provider_request(req)
    opener(monkeypatch, lambda *a, **k: io.BytesIO(b"data: first\n\n"))
    events = []

    def run():
        with http.provider_attempt_observer(events.append):
            return list(http.post_stream_iter(req))

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(run)
        try:
            wait_until(lambda: scope.provider_endpoint_counts(req)[1] == 1)
            time.sleep(1.05)
        finally:
            held.release()
        assert job.result(timeout=2) == ["first"]


def test_configuration_reaches_backend_envelope():
    from agent_py_agent.agent.backends.factory import get_backend
    from agent_py_agent.agent.settings.config import AgentConfig

    config = AgentConfig(model_backend="openai_compatible", api_base="http://transport.invalid", api_key="fake", model_name="fake")
    config.provider_max_concurrent_requests = 2
    backend = get_backend(config.model_backend, config)
    envelope = backend._gateway_request("/chat/completions", {}, {})
    assert getattr(envelope, "provider_max_concurrent_requests", None) == 2


# LLM: B5 decouples response leases from retained generators/sockets; terminal observation must already release the request slot.
# 函数用途: 钉住WebSocket终态即归还及握手失败归还名额，不再等待调用方关闭流。
def test_websocket_slot_releases_at_terminal_and_on_failed_handshake(monkeypatch):
    from agent_py_agent.agent.backends import responses_websocket as ws

    req = request(max_retries=0)
    connection = SimpleNamespace(close=lambda: None, close_socket=lambda: None, send=lambda x: None)
    monkeypatch.setattr(ws, "_connect", lambda request: connection)
    monkeypatch.setattr(
        ws, "_events", lambda _connection, _sending, *, first_event_deadline: iter(['{"type":"response.completed"}']),
    )
    stream = ws.iter_responses_websocket(req)
    assert next(stream) == '{"type":"response.completed"}'
    assert scope.provider_endpoint_counts(req) == (0, 0)
    stream.close()
    assert scope.provider_endpoint_counts(req) == (0, 0)

    def fail(request):
        assert scope.provider_endpoint_counts(req) == (1, 0)
        raise TimeoutError("handshake")

    monkeypatch.setattr(ws, "_connect", fail)
    with pytest.raises(ProviderTimeoutError):
        list(ws.iter_responses_websocket(req))
    assert scope.provider_endpoint_counts(req) == (0, 0)


@pytest.fixture
def queue_clock(monkeypatch):
    clock = [0.0]
    tickets = scope._QueueTicket

    class ClockEvent:
        def set(self):
            pass

        def clear(self):
            pass

        def wait(self, seconds):
            clock[0] += seconds

    clock_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(scope, "time", clock_time)
    monkeypatch.setattr(limits, "time", clock_time)
    monkeypatch.setattr(scope, "_QueueTicket", lambda owner: tickets(owner, wake=ClockEvent()))
    monkeypatch.setattr(scope, "PROVIDER_QUEUE_TIMEOUT_SECONDS", 0.125)
    return clock, clock_time


def test_queue_respects_absolute_budget_across_model_turn_retries(monkeypatch, queue_clock):
    from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry

    req = request()
    held = scope.acquire_provider_request(req)
    clock, clock_time = queue_clock
    sleeps = []
    sends = []

    def wait(seconds):
        sleeps.append(seconds)
        assert scope.provider_endpoint_counts(req) == (1, 0)
        clock[0] += seconds

    monkeypatch.setattr(retry, "time", clock_time)
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _: (0.03125,) * 3)
    monkeypatch.setattr(retry, "apply_retry_jitter", lambda delay: delay)
    monkeypatch.setattr(retry, "wait_interruptibly", wait)
    opener(monkeypatch, lambda *a, **k: sends.append(1))
    with ExitStack() as stack:
        stack.callback(held.release)
        with scope.provider_request_budget(0.375):
            original_deadline = scope._DEADLINE.get()
            with pytest.raises(ProviderTimeoutError) as caught:
                retry.run_with_provider_transient_auto_resume(lambda: http.post_json(req))
            assert caught.value.stage == "wall_clock"
            assert scope._DEADLINE.get() == original_deadline
        assert sleeps == [0.03125, 0.03125]
        assert sends == []
        # 前两次触发队列窗口并重试，第三次被同一请求总期限截断。
        assert clock[0] == original_deadline == 0.375
        assert scope.provider_endpoint_counts(req) == (1, 0)
    assert scope._DEADLINE.get() is None
    assert scope.provider_endpoint_counts(req) == (0, 0)


@pytest.mark.parametrize("deadline, expected, elapsed", [
    (0.0625, ProviderTimeoutError, 0.0625),
    (0.375, ProviderQueueTimeoutError, 0.125),
])
def test_explicit_envelope_deadline_queue_expiry_never_sends(monkeypatch, queue_clock, deadline, expected, elapsed):
    clock, _ = queue_clock
    req = request(deadline=deadline)
    held = scope.acquire_provider_request(request())
    sends = []
    opener(monkeypatch, lambda *a, **k: sends.append(1))
    try:
        with pytest.raises(expected) as caught:
            http.post_json(req)
        if expected is ProviderTimeoutError:
            assert caught.value.stage == "wall_clock"
        assert clock[0] == elapsed
        assert sends == []
        assert scope.provider_endpoint_counts(req) == (1, 0)
    finally:
        held.release()


def test_stream_close_failure_releases_once_without_gc(monkeypatch):
    req = request()
    bodies = []

    class Body(io.BytesIO):
        def close(self):
            super().close()
            raise ValueError("fixture close failure")

    body = Body(b"data: first\n\ndata: second\n\n")
    bodies.append(body)
    opener(monkeypatch, lambda *a, **k: body)
    stream = http.post_stream_iter(req)
    assert next(stream) == "first"
    assert scope.provider_endpoint_counts(req) == (1, 0)
    with pytest.raises(ProviderConnectionError) as raised:
        stream.close()
    assert isinstance(raised.value.__cause__, ValueError)
    assert scope.provider_endpoint_counts(req) == (0, 0)
    stream.close()
    assert scope.provider_endpoint_counts(req) == (0, 0)
    assert bodies[0].closed


@pytest.mark.parametrize("failure", [False, True])
def test_zero_matches_old_physical_path_requests_exceptions_events_and_no_lock(monkeypatch, failure):
    class ForbiddenLock:
        def __enter__(self):
            pytest.fail("zero acquired limiter lock")

        def __exit__(self, *args):
            pass

    req = request(0, max_retries=0)
    sends = []
    events = []

    def send(*a, **k):
        sends.append(1)
        if failure:
            raise ValueError("fixture rejection")
        return io.BytesIO(b'{"ok":true}')

    def execute():
        try:
            with http.provider_attempt_observer(events.append):
                return http.post_json(req)
        except ValueError as exc:
            return type(exc), str(exc)

    opener(monkeypatch, send)
    monkeypatch.setattr(scope, "_LOCK", ForbiddenLock())
    actual = execute()
    actual_events = [{k: v for k, v in row.items() if k != "attempt_id"} for row in events]
    assert all(row.get("status") != "queued" for row in events)
    events.clear()
    # _gateway_urlopen_unlimited 是保留的旧物理发送路径；比较整个 post_json 的真实入口，而非只比较结果成功。
    monkeypatch.setattr(http, "_gateway_urlopen", http._gateway_urlopen_unlimited)
    old = execute()
    assert old == actual
    assert len(sends) == 2
    assert [{k: v for k, v in row.items() if k != "attempt_id"} for row in events] == actual_events


@pytest.mark.parametrize("limit", [0, 1])
@pytest.mark.parametrize("bound", ["deadline", "max_response_bytes"])
@pytest.mark.parametrize("cached", [False, True])
def test_strict_http_error_consumer_uses_cache_independently_of_admission(monkeypatch, limit, bound, cached):
    options = {bound: time.monotonic() + 2 if bound == "deadline" else 2048}
    req = request(limit, max_retries=1, **options)
    body = io.BytesIO(b"{}")
    exc = urllib.error.HTTPError(req.url, 503, "busy", {}, body)
    if cached:
        body.close()
        setattr(exc, http._HTTP_ERROR_DETAIL_ATTR, "cached-body")
    reads = []
    monkeypatch.setattr(http, "read_response_body", lambda response, envelope: reads.append(envelope) or b"{}")
    monkeypatch.setattr(http, "_should_retry_http_error", lambda *a: True)
    assert http._request_http_retry(exc, req, 0, 1)
    assert reads == ([] if cached else [req])
    assert body.closed
    assert http._http_error_detail(exc) == ("cached-body" if cached else "{}")


# 只替换两条传输的最后一步；仍经过真实请求排队、流式读取和终态清理。
def _retained_stream_backend(monkeypatch, protocol, capacity, limit, body):
    from agent_py_agent.agent.backends.factory import get_backend
    from agent_py_agent.agent.settings import AgentConfig

    config = AgentConfig(model_backend=protocol, api_base="http://127.0.0.1", api_key="fake", model_name="fake")
    config.provider_max_concurrent_requests = limit
    if capacity == 0:
        config.model_http_max_idle_connections = 0
    opened = []

    def direct(*args, **kwargs):
        opened.append(0)
        return body

    def pooled(target, req, options):
        opened.append(target.pool.max_idle_per_key)
        return body

    opener(monkeypatch, direct)
    monkeypatch.setattr(http, "pooled_urlopen", pooled)
    return get_backend(protocol, config), opened


@pytest.mark.parametrize("capacity", [0, 64])
@pytest.mark.parametrize("protocol", ["openai_compatible", "anthropic_compatible"])
def test_model_completion_closes_retained_real_stream_before_tool_or_child_wait(monkeypatch, protocol, capacity):
    data = (b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            if protocol == "openai_compatible" else
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
            b'data: {"type":"message_stop"}\n\n')
    body = io.BytesIO(data + b'data: tail-not-consumed\n\n')
    backend, opened = _retained_stream_backend(monkeypatch, protocol, capacity, 1, body)
    retained = []
    original = backend.request_stream_iter

    def lines(*args, **kwargs):
        stream = original(*args, **kwargs)
        retained.append(stream)
        return stream

    monkeypatch.setattr(backend, "request_stream_iter", lines)
    try:
        response = backend.generate("hello", on_chunk=lambda _: None)
        assert response.text == "ok"
        assert retained  # 外部仍持有生成器：不能靠引用计数或 GC 归还。
        assert body.closed
        assert scope.provider_endpoint_counts(backend) == (0, 0)
        # 与父回合 _FOREGROUND 区分：即使仍在整轮内，工具/子等待期间也能马上发送下一请求。
        with scope.foreground_model_scope(backend):
            assert scope.foreground_model_active(backend)
            scope.acquire_provider_request(backend).release()
        assert opened == [capacity]
    finally:
        for stream in retained:
            stream.close()


@pytest.mark.parametrize("transport", ["http", "websocket"])
def test_queue_timeout_never_starts_a_physical_attempt_or_transport_timing(monkeypatch, transport):
    from agent_py_agent.agent.backends import responses_websocket as ws

    req = request(max_retries=0)
    held = scope.acquire_provider_request(req)
    sends, events, timings = [], [], []
    monkeypatch.setattr(scope, "PROVIDER_QUEUE_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(scope, "PROVIDER_QUEUE_NOTICE_SECONDS", 0.005)
    monkeypatch.setattr(http, "_attempt_timing", lambda *args: timings.append(args))
    opener(monkeypatch, lambda *args, **kwargs: sends.append("http"))
    monkeypatch.setattr(ws, "_connect", lambda *args: sends.append("websocket"))
    try:
        with http.provider_attempt_observer(events.append, transport_timing=True):
            with pytest.raises(ProviderQueueTimeoutError):
                if transport == "http":
                    http.post_json(req)
                else:
                    list(ws.iter_responses_websocket(req))
        assert events and all(event["status"] == "queued" for event in events)
        assert [event["provider_queue"]["phase"] for event in events] == ["waiting", "cancelled"]
        assert not sends and not timings
        assert scope.provider_endpoint_counts(req) == (1, 0)
    finally:
        held.release()


@pytest.mark.parametrize("transport", ["http", "websocket"])
def test_queue_notice_survives_one_wake_crossing_notice_and_deadline(monkeypatch, transport):
    from agent_py_agent.agent.backends import responses_websocket as ws

    req = request(max_retries=0)
    held = scope.acquire_provider_request(req)
    tickets = scope._QueueTicket
    clock = [100.0]
    waits, sends, events, timings = [], [], [], []

    class LateWake(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            assert scope.provider_endpoint_counts(req) == (1, 1)
            clock[0] += 0.025
            return False

    monkeypatch.setattr(scope, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(scope, "_QueueTicket", lambda owner: tickets(owner, wake=LateWake()))
    monkeypatch.setattr(scope, "PROVIDER_QUEUE_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(scope, "PROVIDER_QUEUE_NOTICE_SECONDS", 0.005)
    monkeypatch.setattr(http, "_attempt_timing", lambda *args: timings.append(args))
    opener(monkeypatch, lambda *args, **kwargs: sends.append("http"))
    monkeypatch.setattr(ws, "_connect", lambda *args: sends.append("websocket"))
    try:
        with http.provider_attempt_observer(events.append, transport_timing=True):
            with pytest.raises(ProviderQueueTimeoutError):
                if transport == "http":
                    http.post_json(req)
                else:
                    list(ws.iter_responses_websocket(req))
        assert waits == [pytest.approx(0.005)]
        assert not sends and not timings
        assert scope.provider_endpoint_counts(req) == (1, 0)
        assert all(event["status"] == "queued" for event in events)
        assert [event["provider_queue"]["phase"] for event in events] == ["waiting", "cancelled"]
    finally:
        held.release()


def test_queue_admission_precedes_attempt_timing_and_started_event(monkeypatch):
    req = request(max_retries=0)
    held = scope.acquire_provider_request(req)
    events, timing_counts = [], []
    monkeypatch.setattr(scope, "PROVIDER_QUEUE_NOTICE_SECONDS", 0.005)
    original_timing = http._attempt_timing

    def timing(*args):
        timing_counts.append(scope.provider_endpoint_counts(req))
        return original_timing(*args)

    def execute():
        with http.provider_attempt_observer(events.append, transport_timing=True):
            return http.post_json(req)

    monkeypatch.setattr(http, "_attempt_timing", timing)
    opener(monkeypatch, lambda *args, **kwargs: io.BytesIO(b'{"ok":true}'))
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(execute)
        try:
            wait_until(lambda: bool(events))
            assert [event["status"] for event in events] == ["queued"]
            assert not timing_counts
        finally:
            held.release()
        assert job.result(timeout=2) == {"ok": True}
    assert timing_counts == [(1, 0)]
    assert [(event["status"], event.get("provider_queue", {}).get("phase")) for event in events] == [
        ("queued", "waiting"), ("queued", "admitted"), ("started", None), ("response_opened", None)]
    assert scope.provider_endpoint_counts(req) == (0, 0)


def test_local_preparation_failure_after_admission_returns_slot(monkeypatch):
    req = request(max_retries=0)

    def fail(_request):
        assert scope.provider_endpoint_counts(req) == (1, 0)
        raise ValueError("fixture request preparation failed")

    monkeypatch.setattr(http, "_urllib_request", fail)
    with pytest.raises(ValueError, match="fixture request preparation"):
        http.post_json(req)
    assert scope.provider_endpoint_counts(req) == (0, 0)


@pytest.mark.parametrize("http_error", [False, True])
def test_late_open_response_is_closed_and_slot_released(monkeypatch, http_error):
    req = request(max_retries=0, deadline=time.monotonic() + 0.15)
    body = io.BytesIO(b"{}")

    def send(*args, **kwargs):
        time.sleep(max(0.0, req.deadline - time.monotonic() + 0.02))
        if http_error:
            raise urllib.error.HTTPError(req.url, 503, "fixture late error", {}, body)
        return body

    opener(monkeypatch, send)
    with pytest.raises(ProviderTimeoutError):
        http.post_json(req)
    assert body.closed
    assert scope.provider_endpoint_counts(req) == (0, 0)


@pytest.mark.parametrize("capacity", [0, 64])
@pytest.mark.parametrize("protocol", ["openai_compatible", "anthropic_compatible"])
def test_disabled_limiter_preserves_retained_stream_lifecycle(monkeypatch, protocol, capacity):
    data = (b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            if protocol == "openai_compatible" else
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
            b'data: {"type":"message_stop"}\n\n')
    body = io.BytesIO(data + b'data: retained-tail\n\n')
    backend, opened = _retained_stream_backend(monkeypatch, protocol, capacity, 0, body)
    retained = []
    original = backend.request_stream_iter

    def lines(*args, **kwargs):
        stream = original(*args, **kwargs)
        retained.append(stream)
        return stream

    monkeypatch.setattr(backend, "request_stream_iter", lines)
    try:
        assert backend.generate("hello", on_chunk=lambda _: None).text == "ok"
        # 对齐 responses.py，关闭流与并发限流无关，收集完成后立即释放底层响应。
        assert retained and body.closed
        assert scope.provider_endpoint_counts(backend) == (0, 0)
        assert opened == [capacity]
    finally:
        for stream in retained:
            stream.close()


# LLM: Cleanup now runs before terminal yield; a legacy close failure remains visible but may never retain its request lease.
# 函数用途: 即使关闭失败也必须及时归还名额，不依赖GC或后续generator.close。
def test_websocket_close_failure_releases_retained_slot_without_gc(monkeypatch):
    from agent_py_agent.agent.backends import responses_websocket as ws

    req = request(max_retries=0)

    def close():
        raise RuntimeError("fixture websocket close failure")

    connection = SimpleNamespace(close=close, close_socket=close, send=lambda _: None)
    monkeypatch.setattr(ws, "_connect", lambda _: connection)
    monkeypatch.setattr(ws, "_events", lambda *args: iter(['{"type":"response.completed"}']))
    stream = ws.iter_responses_websocket(req)
    with pytest.raises(RuntimeError, match="fixture websocket close"):
        next(stream)
    assert scope.provider_endpoint_counts(req) == (0, 0)
    stream.close()
    assert scope.provider_endpoint_counts(req) == (0, 0)
