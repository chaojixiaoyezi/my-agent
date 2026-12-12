"""错误正文在生产消费入口有独立的停止与文件描述符生命周期。"""

import http.client
import socket
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends import model_metadata, provider_backoff, request_scope
from agent_py_agent.agent.backends.errors import ProviderResponseError
from agent_py_agent.agent.concurrency.interrupt import set_interrupt


@pytest.mark.parametrize(
    ("operation", "code", "limit", "strict", "close_delimited"),
    [
        (gateway.post_json, 429, 0, False, False),
        (gateway.post_stream, 503, 0, False, False),
        (gateway.get_json, 401, 0, False, True),
        (gateway.post_json, 503, 0, True, False),
        (gateway.post_json, 429, 1, False, False),
        (gateway.post_stream, 503, 1, True, False),
        (gateway.get_json, 401, 1, False, True),
    ],
)
def test_stopped_live_http_error_closes_without_more_peer_bytes(
    monkeypatch, operation, code, limit, strict, close_delimited,
):
    request = gateway.GatewayRequest(
        "http://127.0.0.1:1", "local-fixture", "/sample", {}, {}, timeout=240,
        provider_max_concurrent_requests=limit,
        max_response_bytes=20 if strict else None,
    )
    backoff = provider_backoff.ProviderBackoff(jitter=lambda: 0.5)
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", backoff)
    fd_at_release = []
    reader_entered = threading.Event()

    client, peer = socket.socketpair()
    with client, peer, http.client.HTTPResponse(client) as response:
        headers = b"Connection: close" if close_delimited else b"Content-Length: 9"
        peer.sendall(f"HTTP/1.1 {code} Fixture\r\n".encode() + headers + b"\r\n\r\n")
        response.begin()
        client.close()  # 此后只有响应正文持有底层描述符。
        error = urllib.error.HTTPError(request.url, code, "Fixture", response.headers, response)
        tid = []
        read_calls = []

        def witness_read(read):
            def read_body(*args):
                read_calls.append(1)
                reader_entered.set()
                return read(*args)
            return read_body

        monkeypatch.setattr(response, "read", witness_read(response.read))
        monkeypatch.setattr(response, "read1", witness_read(response.read1))

        def open_error(_req, *, timeout):
            raise error

        release = request_scope.ProviderLease.release

        def release_slot(lease):
            fd_at_release.append(client.fileno())
            release(lease)

        monkeypatch.setattr(request_scope.ProviderLease, "release", release_slot)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_error))

        def run():
            tid.append(threading.get_ident())
            try:
                with provider_backoff.provider_retry_scope(slot_release=True) as retry:
                    try:
                        operation(request)
                    except Exception as exc:
                        return exc, retry.first_failed_wall
            finally:
                set_interrupt(False)

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(run)
            try:
                assert reader_entered.wait(10)
                assert request_scope.provider_endpoint_counts(request) == (limit, 0)
                set_interrupt(True, tid[0])
                assert backoff.acquire(request.url)[1] == 0.0
                exc, first_failed = job.result(timeout=2)
                assert isinstance(exc, InterruptedError)
                assert first_failed == 0
                assert client.fileno() == -1
                assert fd_at_release == [-1] * limit
                assert request_scope.provider_endpoint_counts(request) == (0, 0)
                assert len(read_calls) == 1
            finally:
                peer.close()  # 基线失败也必须回收 worker 和套接字。


@pytest.mark.parametrize("stop", [False, True])
def test_metadata_only_probes_the_second_endpoint_after_an_ordinary_failure(monkeypatch, stop):
    options = model_metadata.ProviderMetadataOptions("http://127.0.0.1:1", "fixture", "test", 3, 1, {})
    paths = []

    def fetch(request):
        paths.append(request.path)
        if len(paths) == 1:
            if stop:
                raise InterruptedError("fixture stop")
            raise OSError("fixture discovery failure")
        return {"id": "test", "context_window": 1234}

    monkeypatch.setattr(model_metadata, "get_json", fetch)
    if stop:
        with pytest.raises(InterruptedError, match="fixture stop"):
            model_metadata.discover_provider_model_metadata(options)
        assert paths == ["/v1/models"]
    else:
        result = model_metadata.discover_provider_model_metadata(options)
        assert result.context_window_tokens == 1234
        assert paths == ["/v1/models", "/v1/models/test"]


@pytest.mark.parametrize("stop", [False, True])
def test_stop_precedes_error_body_size_limit_when_buffered_bytes_arrive(monkeypatch, stop):
    request = gateway.GatewayRequest(
        "http://127.0.0.1:1", "local-fixture", "/sample", {}, {}, timeout=4, max_response_bytes=2,
    )
    backoff = provider_backoff.ProviderBackoff(jitter=lambda: 0.5)
    monkeypatch.setattr(provider_backoff, "SHARED_PROVIDER_BACKOFF", backoff)
    body_read = threading.Event()
    return_body = threading.Event()
    client, peer = socket.socketpair()
    with client, peer, http.client.HTTPResponse(client) as response:
        peer.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 6\r\n\r\nbusy!!")
        response.begin()
        client.close()
        error = urllib.error.HTTPError(request.url, 503, "Busy", response.headers, response)
        read = response.read1
        worker_tid = []

        def read_body(size):
            chunk = read(size)
            assert len(chunk) > request.max_response_bytes
            body_read.set()
            assert return_body.wait(5)
            return chunk

        def open_error(_req, *, timeout):
            raise error

        def run():
            worker_tid.append(threading.get_ident())
            try:
                with provider_backoff.provider_retry_scope(slot_release=True):
                    gateway.post_json(request)
            finally:
                set_interrupt(False)

        monkeypatch.setattr(response, "read1", read_body)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_error))
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(run)
            try:
                assert body_read.wait(5)
                if stop:
                    set_interrupt(True, worker_tid[0])
            finally:
                return_body.set()
            with pytest.raises(InterruptedError if stop else ProviderResponseError) as caught:
                job.result(timeout=5)
        if not stop:
            assert caught.value.error_code == "PROVIDER_RESPONSE_TOO_LARGE"
        assert backoff.acquire(request.url)[1] == 0.0
        assert client.fileno() == -1
