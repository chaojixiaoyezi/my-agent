"""验证 HTTP 错误移交时套接字、准入名额和共享退避的归属。"""

import http.client
import socket
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends import provider_backoff, request_scope
from agent_py_agent.agent.concurrency.interrupt import set_interrupt


def _request(limit=0):
    return gateway.GatewayRequest(
        "http://127.0.0.1:1", "local-fixture", "/sample", {}, {},
        timeout=2, max_retries=1, provider_max_concurrent_requests=limit,
    )


@contextmanager
def _socket_error(request):
    client, peer = socket.socketpair()
    with client, peer, http.client.HTTPResponse(client) as response:
        peer.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 4\r\n\r\nbusy")
        response.begin()
        # urllib 与保活传输的错误响应均由正文文件独占底层描述符。
        client.close()
        assert client.fileno() >= 0
        error = urllib.error.HTTPError(request.url, 503, "Busy", response.headers, response)
        yield client, error


def _observe_stop_callback(monkeypatch):
    completed = threading.Event()
    register = gateway._provider_interrupt_callback

    def observe(callback):
        def notify():
            callback()
            completed.set()

        return register(notify)

    monkeypatch.setattr(gateway, "_provider_interrupt_callback", observe)
    return completed


@pytest.mark.parametrize("limit", [0, 1])
@pytest.mark.parametrize("keep_thread_flag", [False, True])
def test_cancelled_http_error_closes_fd_before_stop_and_skips_shared_backoff(
    monkeypatch, limit, keep_thread_flag,
):
    request = _request(limit)
    stopped = _observe_stop_callback(monkeypatch)
    backoff = provider_backoff.ProviderBackoff(jitter=lambda: 0.5)
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", backoff)
    released_with_fd = []
    release = request_scope.ProviderLease.release

    with _socket_error(request) as (client, error):
        def release_slot(lease):
            released_with_fd.append(client.fileno())
            release(lease)

        def open_error(_req, *, timeout):
            assert request_scope.provider_endpoint_counts(request) == (limit, 0)
            set_interrupt(True)
            assert stopped.wait(5)
            if not keep_thread_flag:
                set_interrupt(False)
            raise error

        monkeypatch.setattr(request_scope.ProviderLease, "release", release_slot)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_error))
        try:
            with provider_backoff.provider_retry_scope(slot_release=True) as retry:
                with pytest.raises(InterruptedError) as stop:
                    gateway.post_json(request)

            assert stop.value.__cause__ is error
            assert client.fileno() == -1
            assert released_with_fd == [-1] * limit
            assert request_scope.provider_endpoint_counts(request) == (0, 0)
            assert retry.first_failed_wall == 0
            assert backoff.acquire(request.url)[1] == 0.0
        finally:
            set_interrupt(False)


def test_ordinary_unlimited_http_error_hands_off_one_readable_body(monkeypatch):
    request = _request()
    with _socket_error(request) as (client, error):
        def open_error(_req, *, timeout):
            raise error

        monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_error))
        with pytest.raises(urllib.error.HTTPError) as caught:
            gateway._gateway_urlopen(gateway._urllib_request(request), request)

        assert caught.value is error
        assert client.fileno() >= 0
        assert caught.value.read() == b"busy"
        assert caught.value.read() == b""
        assert client.fileno() == -1


def test_ordinary_admitted_http_error_caches_one_read_and_releases_once(monkeypatch):
    request = _request(limit=1)
    reads = []
    released_with_fd = []
    release = request_scope.ProviderLease.release

    with _socket_error(request) as (client, error):
        read_response = error.fp.read

        def read(*args):
            reads.append(request_scope.provider_endpoint_counts(request))
            return read_response(*args)

        def release_slot(lease):
            released_with_fd.append(client.fileno())
            release(lease)

        def open_error(_req, *, timeout):
            raise error

        monkeypatch.setattr(error.fp, "read", read)
        monkeypatch.setattr(request_scope.ProviderLease, "release", release_slot)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_error))
        with pytest.raises(urllib.error.HTTPError) as caught:
            with provider_backoff.provider_attempt_scope(provider_backoff.ProviderRetryScope()):
                gateway._open_gateway_request(request)

        assert caught.value is error
        assert gateway._http_error_detail(caught.value) == "busy"
        assert reads == [(1, 0)]
        assert released_with_fd == [-1]
        assert request_scope.provider_endpoint_counts(request) == (0, 0)


def test_stop_during_admitted_error_read_discards_body_without_backoff(monkeypatch):
    request = _request(limit=1)
    stopped = _observe_stop_callback(monkeypatch)
    backoff = provider_backoff.ProviderBackoff(jitter=lambda: 0.5)
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", backoff)

    with _socket_error(request) as (client, error):
        read_response = error.fp.read

        def read(*args):
            assert request_scope.provider_endpoint_counts(request) == (1, 0)
            set_interrupt(True)
            assert stopped.wait(5)
            set_interrupt(False)
            # 已缓冲的错误正文仍可能读全，必须采用本响应的停止证明。
            return read_response(*args)

        def open_error(_req, *, timeout):
            raise error

        monkeypatch.setattr(error.fp, "read", read)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_error))
        try:
            with provider_backoff.provider_retry_scope(slot_release=True) as retry:
                with pytest.raises(InterruptedError):
                    gateway.post_json(request)

            assert client.fileno() == -1
            assert request_scope.provider_endpoint_counts(request) == (0, 0)
            assert retry.first_failed_wall == 0
            assert backoff.acquire(request.url)[1] == 0.0
        finally:
            set_interrupt(False)
