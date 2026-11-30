"""验证明文 HTTP 超时仅用于首部和建连，使用显式授权的本机源站。"""

import base64
import select
import socket
import threading
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.attempt import egress_broker as egress
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setattr(egress, "_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS", 0.35)
    instance = egress.EgressBroker(connect_timeout=0.35, gateway_endpoint=lambda: ((), "not_applicable"))
    try:
        yield instance
    finally:
        instance.close()


@contextmanager
def _exchange(broker, *, method="GET", length=None, request_close=True):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(5)
        port = server.getsockname()[1]
        policy = NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit")
        route = broker.route_for(policy)
        auth = base64.b64encode(f"egress:{route.token}".encode())
        destination = f"127.0.0.1:{port}" if method == "CONNECT" else f"http://127.0.0.1:{port}/slow"
        fields = [f"{method} {destination} HTTP/1.1".encode(), b"Proxy-Authorization: Basic " + auth]
        if length is not None:
            fields.append(f"Content-Length: {length}".encode())
        if request_close and method != "CONNECT":
            fields.append(b"Connection: close")
        with socket.create_connection(("127.0.0.1", route.port), timeout=5) as client:
            client.sendall(b"\r\n".join(fields) + b"\r\n\r\n")
            with server.accept()[0] as origin:
                origin.settimeout(5)
                yield client, origin


def _head(stream):
    parts = []
    while line := stream.readline():
        parts.append(line)
        if line == b"\r\n":
            break
    return b"".join(parts)


def _wait_past_phase_deadline(sock):
    readable, _, _ = select.select([sock], [], [], 0.8)
    if readable:
        pytest.fail(f"合法报文停顿期间代理提前响应或断开：{sock.recv(4096, socket.MSG_PEEK)!r}")


@pytest.mark.parametrize("request_close", [True, False], ids=["close", "keepalive"])
def test_slow_first_byte_and_next_header_expiry(broker, request_close):
    with _exchange(broker, request_close=request_close) as (client, origin), origin.makefile("rb") as request:
        assert _head(request).startswith(b"GET /slow HTTP/1.1\r\n")
        _wait_past_phase_deadline(client)
        origin.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndone")
        with client.makefile("rb") as response:
            head = _head(response)
            assert head.startswith(b"HTTP/1.1 200 OK\r\n")
            assert (b"Connection: close\r\n" in head) is request_close
            assert response.read(4) == b"done"
            # 保持客户端写端开放，空闲连接必须由下一轮读头期限关闭。
            assert response.read(1) == b""
    assert broker.snapshot()["errors_total"] == 0


@pytest.mark.parametrize(("framing", "prefix", "suffix"), [
    (b"", b"first", b"second"),
    (b"Content-Length: 11\r\n", b"first", b"second"),
    (b"Transfer-Encoding: chunked\r\n", b"5\r\nfirst\r\n", b"6\r\nsecond\r\n0\r\nX-End: yes\r\n\r\n"),
], ids=["close-delimited", "fixed-length", "chunked"])
def test_response_body_gap_preserves_complete_message(broker, framing, prefix, suffix):
    with _exchange(broker) as (client, origin), origin.makefile("rb") as request, client.makefile("rb") as response:
        assert _head(request).startswith(b"GET /slow HTTP/1.1\r\n")
        origin.sendall(b"HTTP/1.1 200 OK\r\n" + framing + b"\r\n" + prefix)
        assert _head(response).startswith(b"HTTP/1.1 200 OK\r\n")
        assert response.read(len(prefix)) == prefix
        _wait_past_phase_deadline(client)
        origin.sendall(suffix)
        origin.shutdown(socket.SHUT_WR)
        assert response.read() == suffix
    assert broker.snapshot()["errors_total"] == 0


def test_content_length_upload_can_pause_after_admission(broker):
    with _exchange(broker, method="POST", length=11) as (client, origin), origin.makefile("rb") as request:
        assert _head(request).startswith(b"POST /slow HTTP/1.1\r\n")
        client.sendall(b"first")
        assert request.read(5) == b"first"
        _wait_past_phase_deadline(origin)
        client.sendall(b"second")
        assert request.read(6) == b"second"
        origin.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndone")
        with client.makefile("rb") as response:
            assert _head(response).startswith(b"HTTP/1.1 200 OK\r\n")
            assert response.read() == b"done"
    assert broker.snapshot()["errors_total"] == 0


@pytest.mark.parametrize("wait_phase", ["response", "upload"])
def test_broker_close_cancels_blocking_plain_http(broker, monkeypatch, wait_phase):
    worker_done = threading.Event()
    original = broker._serve

    def track_exit(listener, conn):
        try:
            original(listener, conn)
        finally:
            worker_done.set()

    monkeypatch.setattr(broker, "_serve", track_exit)
    options = {"method": "POST", "length": 2} if wait_phase == "upload" else {}
    with _exchange(broker, **options) as (client, origin), origin.makefile("rb") as request:
        assert _head(request).endswith(b"\r\n\r\n")
        if wait_phase == "upload":
            client.sendall(b"x")
            assert request.read(1) == b"x"
        _wait_past_phase_deadline(client)
        with broker._lock:
            sockets = tuple(broker._active)
        assert len(sockets) == 2
        upstream, = (sock for sock in sockets if sock.getpeername() == origin.getsockname())
        close_listener = broker._close_listener

        def close_upstream_first(listener):
            close_listener(listener)
            assert broker.closed
            # 关闭已发布，先用真实上游 EOF 唤醒 worker，客户端由 worker 正常收尾。
            egress._shutdown_socket(upstream)
            assert worker_done.wait(4), "上游关闭后明文 HTTP worker 未退出"
            assert listener.tunnels == 0

        monkeypatch.setattr(broker, "_close_listener", close_upstream_first)
        broker.close()
        assert client.recv(1) == b""
        assert origin.recv(1) == b""
        assert [sock.fileno() for sock in sockets] == [-1, -1]
        state = broker.snapshot()
        assert state["active_sockets"] == state["errors_total"] == 0


@pytest.mark.parametrize("wait_phase", ["response", "upload"])
@pytest.mark.parametrize("invalid_response", [False, True], ids=["eof", "malformed"])
def test_running_broker_reports_invalid_origin_response(broker, wait_phase, invalid_response):
    options = {"method": "POST", "length": 2} if wait_phase == "upload" else {}
    with _exchange(broker, **options) as (client, origin), origin.makefile("rb") as request:
        assert _head(request).endswith(b"\r\n\r\n")
        if wait_phase == "upload":
            client.sendall(b"x")
            assert request.read(1) == b"x"
        if invalid_response:
            origin.sendall(b"malformed response\r\n\r\n")
        origin.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as response:
            head = _head(response)
            assert head.startswith(b"HTTP/1.1 502 "), head
            assert b"X-My-Agent-Egress: EGRESS_UPSTREAM_CONNECT_FAILED\r\n" in head
            assert b"[EGRESS_UPSTREAM_CONNECT_FAILED]" in response.read()
        assert broker.snapshot()["errors_total"] == 1


def test_connect_half_close_is_unchanged(broker):
    with _exchange(broker, method="CONNECT") as (client, origin):
        with client.makefile("rb") as response:
            assert _head(response) == b"HTTP/1.1 200 Connection Established\r\n\r\n"
        client.sendall(b"opaque")
        client.shutdown(socket.SHUT_WR)
        with origin.makefile("rb") as request:
            assert request.read() == b"opaque"
        origin.sendall(b"received")
        origin.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as response:
            assert response.read() == b"received"
