"""LLM: 主动取消与传输失败的区分（2026-11-27 60 路压测：节点 1 客户端 cancel 后 20 s 出现 consecutive_failures=2 的共享退避）。

停止回调关闭当前响应时在 guard 上留下停止证明；读线程即使自己的中断标记为假（标记已被消费，或停止投递在另一
线程/续体），随后的断流也必须判为用户停止（InterruptedError → abandoned，不计入端点熔断），而不是传输失败。
没有停止证明的真实断流仍按原分类进入网络恢复。
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from threading import Event, Timer

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.tests.test_hc65_provider_episodes_and_streams import _loopback_stream


# 函数用途: 截获本次请求登记的停止回调，并让读线程自己的中断标记恒为假（模拟停止投递在别处）。
def _capture_stop_callbacks(monkeypatch):
    callbacks = []

    @contextmanager
    def capture(callback):
        callbacks.append(callback)
        yield

    monkeypatch.setattr(gateway, "_provider_interrupt_callback", capture)
    monkeypatch.setattr(gateway, "_provider_is_interrupted", lambda: False)
    return callbacks


# 函数用途: 以 chunked 编码发出一条 SSE data 后挂住连接，直到测试放行。
def _chunked_first_event_then_hold(released):
    def serve(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        body = b'data: {"delta":"x"}\n\n'
        handler.wfile.write(b"%x\r\n%s\r\n" % (len(body), body))
        handler.wfile.flush()
        released.wait(5)

    return serve


def test_stream_teardown_after_stop_callback_is_a_user_stop(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)
    released = Event()
    with _loopback_stream(_chunked_first_event_then_hold(released)) as request:
        try:
            with closing(gateway.post_stream_iter(request)) as stream:
                assert next(stream) == '{"delta":"x"}'
                Timer(0.2, callbacks[-1]).start()
                with pytest.raises(InterruptedError):
                    list(stream)
        finally:
            released.set()


def test_json_body_teardown_after_stop_callback_is_a_user_stop(monkeypatch):
    callbacks = _capture_stop_callbacks(monkeypatch)
    released = Event()

    def serve(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b'{"partial":')
        handler.wfile.flush()
        released.wait(5)

    with _loopback_stream(serve) as request:
        try:
            Timer(0.3, lambda: callbacks[-1]()).start()
            with pytest.raises(InterruptedError):
                gateway.post_json(request)
        finally:
            released.set()


def test_real_mid_stream_drop_without_stop_proof_stays_a_transport_failure(monkeypatch):
    _capture_stop_callbacks(monkeypatch)

    def serve(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        body = b'data: {"delta":"x"}\n\n'
        handler.wfile.write(b"%x\r\n%s\r\n" % (len(body), body))
        handler.wfile.write(b"ff\r\ndata: trunc")
        handler.wfile.flush()

    with _loopback_stream(serve) as request:
        with closing(gateway.post_stream_iter(request)) as stream:
            assert next(stream) == '{"delta":"x"}'
            with pytest.raises(ProviderTransientError) as caught:
                list(stream)
    assert not isinstance(caught.value, InterruptedError)


def test_guard_cancel_records_proof_but_timeout_interrupt_does_not():
    class _Response:
        closed = 0

        def close(self):
            self.closed += 1

    timeout_guard = gateway._GatewayResponseGuard(_Response())
    timeout_guard.interrupt()
    assert timeout_guard.aborted and not timeout_guard.cancelled
    stop_guard = gateway._GatewayResponseGuard(_Response())
    stop_guard.cancel()
    assert stop_guard.aborted and stop_guard.cancelled
