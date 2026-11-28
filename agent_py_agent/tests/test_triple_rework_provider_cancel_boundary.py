"""LLM: 三方复审 H13 / Neon P1-6 / Neon P1-4 回归。

- H13：停止回调关闭当前响应时，读取可能以“正常 EOF”返回（无长度、按连接关闭定界的响应）。JSON POST/GET 必须在解码前、
  SSE 必须在宣布流结束前，按响应自己的停止证明判为用户停止；停止前已完整读完的响应不因迟到的停止被改判。
- Neon P1-6：open 阶段（connect/TLS/等待响应头含长预填）的停止回调也要留下停止证明，传输异常按用户停止返回，
  不计入端点熔断。
- Neon P1-4：确认探针被放弃（/stop 或非瞬时错误）后，同代次任一完整成功都要清掉暂存的连击数。
"""

from __future__ import annotations

import json
import urllib.request
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread, Timer

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends.errors import ProviderResponseError
from agent_py_agent.agent.backends.provider_backoff import ProviderBackoff


# 函数用途: 截获本次请求登记的停止回调，并让读线程自己的中断标记恒为假（模拟停止投递在别处或标记已被消费）。
def _capture_stop_callbacks(monkeypatch):
    callbacks = []

    @contextmanager
    def capture(callback):
        callbacks.append(callback)
        yield

    monkeypatch.setattr(gateway, "_provider_interrupt_callback", capture)
    monkeypatch.setattr(gateway, "_provider_is_interrupted", lambda: False)
    return callbacks


# 函数用途: 起一个本机回环 HTTP/1.0 服务（GET/POST 同一处理），响应按连接关闭定界，结束后确认工作线程退出。
@contextmanager
def _loopback(serve):
    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                serve(self)
            except (BrokenPipeError, ConnectionResetError):
                pass

        do_GET = do_POST = _handle

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        yield gateway.GatewayRequest(
            f"http://127.0.0.1:{server.server_port}", "local-test", "/sample", {}, {},
            timeout=4, first_event_timeout=2, max_retries=0,
        )
    finally:
        server.shutdown()
        server.server_close()
        worker.join(3)
        assert not worker.is_alive()


# 函数用途: 发出无长度（按连接关闭定界）的部分正文后挂住连接，直到测试放行。
def _close_delimited_then_hold(body, released, content_type="application/json"):
    def serve(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()
        released.wait(5)

    return serve


def test_json_post_close_delimited_eof_after_stop_is_a_user_stop(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)
    released = Event()
    with _loopback(_close_delimited_then_hold(b'{"partial":', released)) as request:
        try:
            Timer(0.3, lambda: callbacks[-1]()).start()
            with pytest.raises(InterruptedError):
                gateway.post_json(request)
        finally:
            released.set()


def test_json_get_close_delimited_eof_after_stop_is_a_user_stop(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)
    released = Event()
    with _loopback(_close_delimited_then_hold(b'{"data": [', released)) as request:
        try:
            Timer(0.3, lambda: callbacks[-1]()).start()
            with pytest.raises(InterruptedError):
                gateway.get_json(request)
        finally:
            released.set()


def test_sse_close_delimited_eof_after_stop_is_not_a_silent_end(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)
    released = Event()
    serve = _close_delimited_then_hold(b'data: {"delta":"x"}\n\n', released, "text/event-stream")
    with _loopback(serve) as request:
        try:
            with closing(gateway.post_stream_iter(request)) as stream:
                assert next(stream) == '{"delta":"x"}'
                Timer(0.2, callbacks[-1]).start()
                with pytest.raises(InterruptedError):
                    list(stream)
        finally:
            released.set()


def test_completed_responses_and_genuine_errors_keep_their_classification(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)

    def complete(body, content_type="application/json"):
        def serve(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", content_type)
            handler.end_headers()
            handler.wfile.write(body)

        return serve

    with _loopback(complete(b'{"ok": true}')) as request:
        assert gateway.post_json(request) == {"ok": True}
    with _loopback(complete(b'{"models": []}')) as request:
        assert gateway.get_json(request) == {"models": []}
    with _loopback(complete(b'data: {"a":1}\n\ndata: [DONE]\n\n', "text/event-stream")) as request:
        assert gateway.post_stream(request) == ['{"a":1}', "[DONE]"]
    # 真实坏正文（无停止证明）仍是响应解析错误，不改判为用户停止。
    with _loopback(complete(b'{"broken":')) as request:
        with pytest.raises(ProviderResponseError) as caught:
            gateway.post_json(request)
    assert not isinstance(caught.value, InterruptedError)

    # 完整读完之后才到达的停止（解码阶段）不改判已完成的响应。
    real_decode = gateway.decode_response_json

    def decode_after_late_stop(raw, request_):
        callbacks[-1]()
        return real_decode(raw, request_)

    monkeypatch.setattr(gateway, "decode_response_json", decode_after_late_stop)
    with _loopback(complete(b'{"ok": 1}')) as request:
        assert gateway.post_json(request) == {"ok": 1}


def test_response_guard_settles_completion_once_and_ignores_late_stop():
    class _Response:
        def close(self):
            pass

    early = gateway._GatewayResponseGuard(_Response())
    early.cancel()
    assert early.settle_completion() is True
    late = gateway._GatewayResponseGuard(_Response())
    assert late.settle_completion() is False
    late.cancel()
    assert not late.cancelled and not late.aborted


def test_open_guard_cancel_records_proof_and_late_cancel_is_ignored():
    guard = gateway._GatewayOpenGuard()
    guard.cancel()
    assert guard.cancelled and guard.aborted
    released = gateway._GatewayOpenGuard()
    released.release()
    released.cancel()
    assert not released.cancelled and not released.aborted
    timeout = gateway._GatewayOpenGuard()
    timeout.abort()
    assert timeout.aborted and not timeout.cancelled
    with pytest.raises(InterruptedError):
        gateway._close_failed_provider_open(None, ConnectionResetError(), cancelled=True)


def test_stop_during_open_phase_is_a_user_stop_not_a_transport_failure(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)

    class _Opener:
        def open(self, _req, timeout=None):
            # 停止在等待响应头（长预填/排队）期间到达：回调中断连接后，打开以普通传输异常结束。
            callbacks[-1]()
            raise ConnectionResetError("reset by stop")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _Opener())
    request = gateway.GatewayRequest("http://127.0.0.1:9", "local-test", "/sample", {"stream": True}, {},
                                     timeout=4, first_event_timeout=2, max_retries=0)
    req = urllib.request.Request(request.url, data=json.dumps({}).encode(), method="POST")
    with pytest.raises(InterruptedError):
        gateway._gateway_urlopen_unlimited(req, request)

    class _PlainFailure:
        def open(self, _req, timeout=None):
            raise ConnectionResetError("reset by peer")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _PlainFailure())
    with pytest.raises(ConnectionResetError):
        gateway._gateway_urlopen_unlimited(req, request)


def test_abandoned_confirmed_probe_streak_is_cleared_by_next_success():
    now = [1000.0]
    backoff = ProviderBackoff(clock=lambda: now[0], jitter=lambda: 0.5)
    key = "provider-a"
    for _ in range(3):
        permit, _wait = backoff.acquire(key)
        assert permit is not None
        backoff.finish(permit, outcome="failed")
        now[0] += 10_000.0
    probe, _wait = backoff.acquire(key)
    assert probe is not None and probe.probe
    confirmed = backoff.confirm_probe(probe)
    other, _wait = backoff.acquire(key)
    assert other is not None and not other.probe
    backoff.finish(confirmed, outcome="abandoned")
    backoff.finish(other, outcome="success")
    # 线路仍有活跃请求（不被回收）：再来一次瞬时失败只应回到首级窗口，不能沿用被放弃探针暂存的连击数。
    holder, _wait = backoff.acquire(key)
    failing, _wait = backoff.acquire(key)
    assert holder is not None and failing is not None
    wait = backoff.finish(failing, outcome="failed")
    first_tier = _first_tier_window()
    assert 0 < wait <= first_tier
    backoff.finish(holder, outcome="success")


# 函数用途: 返回首级共享退避窗口在抖动系数 1.0 下的秒数（与 ProviderBackoff.finish 同一公式）。
def _first_tier_window() -> float:
    from agent_py_agent.agent.backends.provider_backoff import PROVIDER_SHARED_BACKOFF_BASE_SECONDS

    return PROVIDER_SHARED_BACKOFF_BASE_SECONDS * 1.0
