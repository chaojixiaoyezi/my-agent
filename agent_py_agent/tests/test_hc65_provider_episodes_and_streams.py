"""失败期、半开唤醒及实际流式传输的边界回归。"""

import http.client
import socket
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.agent_core.model.response_provenance import stamp_response_provenance
from agent_py_agent.agent.agent_core.tool_loop.model_turn import (
    ModelTurnRequest,
    sample_and_accept_model_response,
)
from agent_py_agent.agent.backends import ModelResponse, ProviderTimeoutError
from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends import provider_backoff as backoff
from agent_py_agent.agent.backends.http import stream_call_timeout
from agent_py_agent.agent.backends.request_scope import (
    provider_request_budget,
    provider_request_deadline,
)
from agent_py_agent.agent.concurrency.interrupt import (
    InterruptHandle,
    close_continuation_interrupt,
    continuation_interrupt_scope,
)
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFinishParams,
    ModelCallLedger,
    ModelCallStartedParams,
)


@contextmanager
def _loopback_stream(serve):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            try:
                serve(self)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        yield gateway.GatewayRequest(
            f"http://127.0.0.1:{server.server_port}", "local-test", "/sample", {}, {},
            timeout=4, first_event_timeout=1, max_retries=0,
        )
    finally:
        server.shutdown()
        server.server_close()
        worker.join(3)
        assert not worker.is_alive()


def _headers(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()


def _signed_response(response, logical_call_id):
    ledger = ModelCallLedger()
    ledger.started(ModelCallStartedParams(
        "physical", "wire", "local", 1, metadata={"logical_call_id": logical_call_id},
    ))
    ledger.finished(ModelCallFinishParams("physical"))
    stamp_response_provenance(None, ledger, "physical", response)
    return response


def _accept(response, events):
    return sample_and_accept_model_response(
        lambda: ModelTurnRequest("sample", response, None),
        retry_allowed=lambda: True,
        account_response=lambda *_: events.append("accounted"),
        restore_rejected_input=lambda _: None,
        acknowledge_input=lambda _: events.append("input"),
    )


def test_wire_success_outlives_retry_admission_then_closes_exact_episode():
    def serve(handler):
        _headers(handler)
        time.sleep(0.55)
        handler.wfile.write(b"data: accepted\n\ndata: [DONE]\n\n")

    events = []

    def acknowledge(call_id, generation):
        events.append((call_id, generation))
        return True

    with _loopback_stream(serve) as request, backoff.provider_retry_scope(
        slot_release=False, deadline_wall=time.time() + 0.35, first_failed_wall=time.time() - 5,
        budget_seconds=15, resumed=True, logical_call_id="original", episode_generation=7,
        acknowledge_episode=acknowledge, slot_release_after_success=True,
    ) as scope:
        def operation():
            assert gateway.post_stream(request) == ["accepted", "[DONE]"]
            assert scope.remaining() < 0
            logical_id = backoff.provider_logical_call_id()
            assert logical_id == "original"
            backoff.register_provider_logical_success(lambda: events.append("closed-ledger-group"))
            return ModelTurnRequest("sample", _signed_response(ModelResponse("accepted", "wire"), logical_id), None)

        sample_and_accept_model_response(
            operation, retry_allowed=lambda: True,
            account_response=lambda *_: events.append("accounted"),
            restore_rejected_input=lambda _: None,
            acknowledge_input=lambda _: events.append("input"),
        )
        assert events == ["accounted", ("original", 7), "closed-ledger-group", "input"]
        assert scope.remaining() is None and scope.slot_release
        call_id, generation = scope.begin_call()
        assert call_id != "original" and generation == 8
        scope.note_success("original", 7)
        assert scope.logical_call_id == call_id
        scope.note_failure()
        assert scope.remaining() > 10


@pytest.mark.parametrize("rejection", ["partial", "empty_final", "stale_identity", "missing_provenance"])
def test_rejected_result_cannot_acknowledge_recovered_episode(rejection):
    events = []
    with backoff.provider_retry_scope(
        slot_release=True, deadline_wall=time.time() + 5, resumed=True,
        logical_call_id="original", episode_generation=2,
        acknowledge_episode=lambda *_: events.append("cleared") or True,
    ) as scope:
        response = ModelResponse("provider text", "wire")
        if rejection == "partial":
            response.truncated = True
            response.runtime_reason = "MODEL_STREAM_INCOMPLETE"
        elif rejection == "empty_final":
            response.model_call_diagnostic = {"response_shape": "empty_final"}
        if rejection != "missing_provenance":
            _signed_response(response, "obsolete" if rejection == "stale_identity" else "original")
        _accept(response, events)
        assert events == ["accounted", "input"]
        assert scope.logical_call_id == "original" and scope.remaining() > 0


def test_half_open_waiter_parks_without_repreparing_and_reenters_after_notification(monkeypatch):
    gate = backoff.ProviderBackoff()
    monkeypatch.setattr(backoff, "SHARED_PROVIDER_BACKOFF", gate)
    endpoint = "http://127.0.0.1:65534"
    key = backoff.provider_backoff_digest((endpoint, "", ""))
    probe, _, _ = gate.reserve(key, resumed=True)
    prepared = []

    def operation():
        yield from ()
        prepared.append(True)
        backoff.note_provider_endpoint(endpoint)
        return "accepted"

    with backoff.provider_retry_scope(slot_release=True) as scope:
        work = retry.run_with_provider_transient_auto_resume_steps(operation)
        try:
            parked = next(work)
            assert len(prepared) == 1 and not parked.ready()
            assert scope.first_failed_wall == 0
            signalled = Event()
            parked.notify_when_ready(signalled.set)
            gate.finish(probe, outcome="success")
            assert signalled.wait(1) and parked.ready()
            with pytest.raises(StopIteration) as done:
                next(work)
            assert done.value.value == "accepted" and len(prepared) == 2
            assert scope.first_failed_wall == 0
        finally:
            work.close()


def test_http_total_deadline_wins_on_live_stream_without_replacing_idle():
    def serve(handler):
        _headers(handler)
        for _ in range(40):
            handler.wfile.write(b'data: {"delta":"x"}\n\n')
            time.sleep(0.02)

    with _loopback_stream(serve) as request, provider_request_budget(0.5):
        deadline = provider_request_deadline()
        assert stream_call_timeout(request.timeout, deadline) == request.timeout
        with closing(gateway.post_stream_iter(replace(request, deadline=deadline))) as stream:
            assert next(stream) == '{"delta":"x"}'
            with pytest.raises(ProviderTimeoutError) as expired:
                list(stream)
        assert expired.value.stage == "wall_clock"


def test_http_first_event_budget_includes_response_header_wait():
    def serve(handler):
        time.sleep(0.65)
        _headers(handler)
        time.sleep(0.65)
        handler.wfile.write(b"data: too late\n\n")

    with _loopback_stream(serve) as request:
        with pytest.raises(ProviderTimeoutError) as expired:
            gateway.post_stream(request)
        assert expired.value.stage == "first_event" and expired.value.wait_phase == ""


def test_http_idle_is_distinct_after_first_event():
    def serve(handler):
        _headers(handler)
        handler.wfile.write(b"data: first\n\n")
        handler.wfile.flush()
        time.sleep(1.25)
        handler.wfile.write(b"data: too late\n\n")

    with _loopback_stream(serve) as request:
        with closing(gateway.post_stream_iter(replace(request, timeout=1))) as stream:
            assert next(stream) == "first"
            with pytest.raises(ProviderTimeoutError) as expired:
                list(stream)
        assert expired.value.stage == "stream_idle"


def test_paused_waiter_cancellation_does_not_release_the_current_probe(monkeypatch):
    gate = backoff.ProviderBackoff()
    monkeypatch.setattr(backoff, "SHARED_PROVIDER_BACKOFF", gate)
    endpoint = "http://127.0.0.1:65534"
    key = backoff.provider_backoff_digest((endpoint, "", ""))
    probe, _, _ = gate.reserve(key, resumed=True)
    prepared = []

    def operation():
        yield from ()
        prepared.append(True)
        backoff.note_provider_endpoint(endpoint)

    interrupt = InterruptHandle()
    try:
        with continuation_interrupt_scope(interrupt), backoff.provider_retry_scope(slot_release=True) as scope:
            work = retry.run_with_provider_transient_auto_resume_steps(operation)
            try:
                parked = next(work)
                signalled = Event()
                parked.notify_when_ready(signalled.set)
                interrupt.cancel()
                assert signalled.wait(1) and parked.ready()
                with pytest.raises(InterruptedError):
                    next(work)
                assert gate.reserve(key)[0] is None
                assert scope.first_failed_wall == 0 and len(prepared) == 1
            finally:
                work.close()
    finally:
        gate.finish(probe, outcome="abandoned")
        close_continuation_interrupt(interrupt)
        assert interrupt.wait_cleanup_until(time.monotonic() + 2)


def test_slow_response_close_cannot_hold_the_shared_timer_or_shutdown_reused_socket():
    close_started, release_close = Event(), Event()

    class SlowResponse(http.client.HTTPResponse):
        def close(self):
            close_started.set()
            assert release_close.wait(3)
            super().close()

    client, peer = socket.socketpair()
    with client, peer:
        response = SlowResponse(client)
        guard = gateway._GatewayResponseGuard(response)
        closing_thread = Thread(target=guard.close)
        closing_thread.start()
        try:
            assert close_started.wait(1)
            timer_advanced = Event()
            from agent_py_agent.agent.concurrency.daemon_executor import DeferredCall

            gateway._STREAM_WATCHDOG_CALLS.start(DeferredCall(guard.interrupt), 0)
            gateway._STREAM_WATCHDOG_CALLS.start(DeferredCall(timer_advanced.set), 0.01)
            assert timer_advanced.wait(0.5)
            # 迟到回调没有关闭已移交的连接，即使旧响应 close 尚未返回。
            peer.sendall(b"x")
            client.settimeout(0.2)
            assert client.recv(1) == b"x"
        finally:
            release_close.set()
            closing_thread.join(3)
            assert not closing_thread.is_alive()


def test_lease_rejection_keeps_episode_and_ledger_group_open():
    events = []
    with backoff.provider_retry_scope(
        slot_release=True, resumed=True, logical_call_id="current", episode_generation=3,
        acknowledge_episode=lambda *_: events.append("rejected-lease") or False,
    ) as scope:
        def operation():
            backoff.register_provider_logical_success(lambda: events.append("closed-ledger-group"))
            response = _signed_response(ModelResponse("provider text", "wire"), "current")
            return ModelTurnRequest("sample", response, None)

        with pytest.raises(InterruptedError):
            sample_and_accept_model_response(
                operation, retry_allowed=lambda: True,
                account_response=lambda *_: events.append("accounted"),
                restore_rejected_input=lambda _: None,
                acknowledge_input=lambda _: events.append("input"),
            )
        assert scope.logical_call_id == "current" and scope.resumed
        assert events == ["accounted", "rejected-lease"]


def test_websocket_wire_keeps_content_idle_separate_from_total():
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.server import serve

    from agent_py_agent.agent.backends.responses_websocket import iter_responses_websocket

    accepted, finished = Event(), Event()

    def respond(connection):
        try:
            assert '"type": "response.create"' in connection.recv(timeout=2)
            accepted.set()
            for _ in range(120):
                connection.send('{"type":"response.in_progress"}')
                time.sleep(0.02)
        except ConnectionClosed:
            pass
        finally:
            finished.set()

    with serve(respond, "127.0.0.1", 0, close_timeout=1, ping_interval=None) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            port = server.socket.getsockname()[1]
            request = gateway.GatewayRequest(
                f"http://127.0.0.1:{port}", "local-test", "/responses", {}, {},
                timeout=4, first_event_timeout=1, max_retries=0, deadline=time.monotonic() + 1.2,
            )
            with closing(iter_responses_websocket(request)) as stream:
                assert next(stream) == '{"type":"response.in_progress"}'
                with pytest.raises(ProviderTimeoutError) as expired:
                    list(stream)
            assert expired.value.stage == "wall_clock" and accepted.is_set()
            assert finished.wait(1)
        finally:
            server.shutdown()
            worker.join(3)
            assert not worker.is_alive()
