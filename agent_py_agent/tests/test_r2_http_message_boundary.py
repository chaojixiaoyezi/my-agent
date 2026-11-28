"""HTTP 分帧及固定地址连接合同，只使用本地授权目标。"""

import base64
import json
import queue
import socket
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import egress_broker as egress
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
    current_cancellation_token,
)
from agent_py_agent.agent.contracts.gates.network_safety import EgressDecision, NetworkEgressPolicy


def _listener():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(3)
    return server


def _auth(route):
    return b"Proxy-Authorization: Basic " + base64.b64encode(f"egress:{route.token}".encode()) + b"\r\n"


def _head(stream):
    lines = []
    while line := stream.readline():
        lines.append(line)
        if line == b"\r\n":
            break
    return b"".join(lines)


def _read_all(sock):
    parts = []
    while data := sock.recv(4096):
        parts.append(data)
    return b"".join(parts)


@pytest.mark.parametrize("chunked", [False, True])
def test_one_message_per_adjudication_and_upload(chunked):
    body = b"payload!" * 12000 if not chunked else b"3\r\nabc\r\n4\r\ndefg\r\n0\r\nX-End: ok\r\n\r\n"
    framing = b"Transfer-Encoding: chunked\r\nTrailer: X-End\r\n" if chunked else (
        f"Content-Length: {len(body)}\r\n".encode())
    seen = queue.Queue()
    results = queue.Queue()

    with _listener() as server:
        port = server.getsockname()[1]

        def run_origin():
            try:
                for index in range(2):
                    with server.accept()[0] as remote:
                        remote.settimeout(3)
                        with remote.makefile("rb") as incoming:
                            headers = _head(incoming)
                            upload = incoming.read(len(body)) if index == 0 else b""
                            remote.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                            results.put((headers, upload, incoming.read()))
            except OSError as exc:
                results.put(exc)

        origin = threading.Thread(target=run_origin, daemon=True)
        origin.start()

        # 字面回环目标由显式策略独立授权，每条消息应各建一条源站连接。
        broker = egress.EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"))
        decide = broker._decide

        def observe(listener, host, destination_port):
            seen.put((host, destination_port))
            return decide(listener, host, destination_port)

        broker._decide = observe
        try:
            policy = NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit")
            route = broker.route_for(policy)
            first = (f"POST http://127.0.0.1:{port}/first HTTP/1.1\r\n".encode() + _auth(route) + framing
                     + b"Connection: X-Transient\r\nX-Transient: remove\r\nX-Regular: keep\r\n\r\n")
            second = (f"GET http://127.0.0.1:{port}/second HTTP/1.1\r\n".encode() + _auth(route)
                      + b"Connection: close\r\n\r\n")
            with socket.create_connection(("127.0.0.1", route.port), timeout=3) as client:
                client.sendall(first + body + second)
                client.shutdown(socket.SHUT_WR)
                replies = _read_all(client)
            first_head, first_body, first_tail = results.get(timeout=3)
            assert b"X-Transient:" not in first_head
            assert b"X-Regular: keep\r\n" in first_head
            assert f"Host: 127.0.0.1:{port}\r\n".encode() in first_head
            assert first_body == body
            assert first_tail == b""
            second_head, _, second_tail = results.get(timeout=3)
            assert second_tail == b""
            assert second_head.startswith(b"GET /second HTTP/1.1\r\n")
            assert replies.count(b"HTTP/1.1 200 OK") == 2
            assert seen.get_nowait() == seen.get_nowait() == ("127.0.0.1", port)
            assert seen.empty()
        finally:
            broker.close()
            origin.join(4)


@pytest.mark.parametrize("fields", [
    [("Content-Length", "2"), ("Content-Length", "2")],
    [("Content-Length", "3"), ("Transfer-Encoding", "chunked")],
    [("Content-Length", "2, 2")],
    [("Transfer-Encoding", "identity")],
])
def test_parser_rejects_ambiguous_or_unsupported_framing(fields):
    with pytest.raises(egress._ProxyError) as refusal:
        egress._message_framing(fields, "HTTP/1.1")
    assert (refusal.value.status, refusal.value.code) == (400, "EGRESS_REQUEST_INVALID")


def test_connect_half_close_keeps_reverse_direction():
    with _listener() as server:
        port = server.getsockname()[1]
        broker = egress.EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"))
        try:
            route = broker.route_for(NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit"))
            with socket.create_connection(("127.0.0.1", route.port), timeout=3) as client:
                client.sendall(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n".encode() + _auth(route) + b"\r\nopaque")
                client.shutdown(socket.SHUT_WR)
                with server.accept()[0] as target:
                    target.settimeout(3)
                    assert _read_all(target) == b"opaque"
                    target.sendall(b"received")
                assert _read_all(client) == b"HTTP/1.1 200 Connection Established\r\n\r\nreceived"
        finally:
            broker.close()


def test_connect_pinned_no_proxy_and_explicit_direct():
    with _listener() as server:
        port = server.getsockname()[1]
        env = {"HTTPS_PROXY": "http://127.0.0.1:1", "NO_PROXY": "approved.test"}
        with egress.connect_pinned("approved.test", "127.0.0.1", port, timeout=3, environ=env):
            server.accept()[0].close()
        env.pop("NO_PROXY")
        with egress.connect_pinned("approved.test", "127.0.0.1", port, timeout=3, upstream=None, environ=env):
            server.accept()[0].close()


def test_connect_pinned_sends_proxy_auth_on_proxy_handshake_only():
    connector = egress.connect_pinned
    result = queue.Queue()
    with _listener() as server:
        def upstream():
            with server.accept()[0] as peer:
                peer.settimeout(3)
                with peer.makefile("rb") as incoming:
                    result.put(_head(incoming))
                    peer.sendall(b"HTTP/1.1 200 OK\r\n\r\nhello")
                    result.put(_head(incoming))

        worker = threading.Thread(target=upstream, daemon=True)
        worker.start()
        port = server.getsockname()[1]
        env = {"HTTPS_PROXY": f"http://proxy-user:local-value@127.0.0.1:{port}"}
        try:
            with connector("approved.test", "127.0.0.1", 8080, timeout=3, environ=env) as tunnel:
                with tunnel.makefile("rb") as incoming:
                    assert incoming.read(5) == b"hello"
                tunnel.sendall(b"GET / HTTP/1.1\r\nHost: approved.test\r\n\r\n")
            request = result.get(timeout=3)
            assert request.startswith(b"CONNECT 127.0.0.1:8080 HTTP/1.1\r\n")
            assert b"Proxy-Authorization: Basic " in request
            assert b"Proxy-Authorization" not in result.get(timeout=3)
        finally:
            worker.join(4)


@pytest.mark.parametrize("upstream,code", [(None, "EGRESS_UPSTREAM_CONNECT_FAILED"),
                                           (True, "EGRESS_UPSTREAM_PROXY_UNAVAILABLE")])
def test_connect_pinned_failure_keeps_status_and_code(upstream, code):
    with socket.socket() as unlistening:
        unlistening.bind(("127.0.0.1", 0))
        port = unlistening.getsockname()[1]
        proxy = egress.UpstreamProxy("127.0.0.1", port) if upstream else None
        with pytest.raises(egress.EgressConnectError) as failure:
            egress.connect_pinned("approved.test", "127.0.0.1", port, timeout=3, upstream=proxy, environ={})
        assert isinstance(failure.value, OSError)
        assert (failure.value.status, failure.value.error_code) == (502, code)


@pytest.mark.parametrize("expect", [b"", b"Expect: 100-continue\r\n"])
def test_origin_can_return_final_response_before_client_upload(expect):
    with _listener() as server:
        port = server.getsockname()[1]
        broker = egress.EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"))
        try:
            route = broker.route_for(NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit"))
            with socket.create_connection(("127.0.0.1", route.port), timeout=3) as client:
                client.sendall(f"POST http://127.0.0.1:{port}/upload HTTP/1.1\r\n".encode()
                               + _auth(route) + expect + b"Content-Length: 100000\r\n\r\n")
                with server.accept()[0] as peer:
                    peer.settimeout(3)
                    with peer.makefile("rb") as upload:
                        assert expect in _head(upload)
                    peer.sendall(b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    with client.makefile("rb") as incoming:
                        response = _head(incoming)
                        assert response.startswith(b"HTTP/1.1 413 Content Too Large\r\n")
                        assert b"Connection: close\r\n" in response
                    client.shutdown(socket.SHUT_WR)
                assert _read_all(client) == b""
        finally:
            broker.close()


def test_origin_can_continue_upload_then_respond():
    with _listener() as server:
        port = server.getsockname()[1]
        broker = egress.EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"))
        try:
            route = broker.route_for(NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit"))
            with socket.create_connection(("127.0.0.1", route.port), timeout=3) as client:
                client.sendall(f"POST http://127.0.0.1:{port}/upload HTTP/1.1\r\n".encode()
                               + _auth(route) + b"Expect: 100-continue\r\nContent-Length: 4\r\nConnection: close\r\n\r\n")
                with server.accept()[0] as peer:
                    peer.settimeout(3)
                    with peer.makefile("rb") as upload, client.makefile("rb") as incoming:
                        assert b"Expect: 100-continue\r\n" in _head(upload)
                        peer.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                        assert _head(incoming) == b"HTTP/1.1 100 Continue\r\n\r\n"
                        client.sendall(b"data")
                        assert upload.read(4) == b"data"
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                        assert _head(incoming).startswith(b"HTTP/1.1 200 OK\r\n")
        finally:
            broker.close()


def test_idle_keepalive_expiry_is_not_an_error(monkeypatch, caplog):
    monkeypatch.setattr(egress, "_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS", 1.0)
    caplog.set_level("INFO", logger="agent_py_agent.egress")
    with _listener() as server:
        port = server.getsockname()[1]
        broker = egress.EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"))
        try:
            route = broker.route_for(NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit"))
            with socket.create_connection(("127.0.0.1", route.port), timeout=3) as client:
                client.sendall(f"GET http://127.0.0.1:{port}/idle HTTP/1.1\r\n".encode() + _auth(route) + b"\r\n")
                with server.accept()[0] as peer:
                    peer.settimeout(3)
                    with peer.makefile("rb") as request:
                        assert _head(request).startswith(b"GET /idle HTTP/1.1\r\n")
                    peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                response = _read_all(client)
                assert response.startswith(b"HTTP/1.1 200 OK\r\n")
                assert b"Connection: close" not in response
            assert broker.snapshot()["errors_total"] == 0
            records = [json.loads(record.message.split(" ", 1)[1]) for record in caplog.records
                       if record.message.startswith("egress_tunnel ")]
            route_records = [record for record in records if record["route"] == route.key]
            assert len(route_records) == 1
        finally:
            broker.close()


def test_upstream_connect_cancel_while_origin_waits_for_reply():
    token = CancellationToken()
    handshake_arrived = threading.Event()
    result = queue.Queue()

    with _listener() as server:
        proxy = egress.UpstreamProxy("127.0.0.1", server.getsockname()[1])

        def connect():
            with bind_cancellation_token(token):
                try:
                    with egress.connect_pinned("approved.test", "127.0.0.1", 8080, timeout=15,
                                               upstream=proxy, environ={}):
                        result.put("unexpected success")
                except Exception as exc:
                    result.put(exc)

        def cancel_after_connect():
            if handshake_arrived.wait(8):
                token.cancel("cancelled by test")

        worker = threading.Thread(target=connect, daemon=True)
        canceller = threading.Thread(target=cancel_after_connect, daemon=True)
        worker.start()
        canceller.start()
        try:
            with server.accept()[0] as peer, peer.makefile("rb") as incoming:
                peer.settimeout(2)
                assert _head(incoming).startswith(b"CONNECT 127.0.0.1:8080 HTTP/1.1\r\n")
                handshake_arrived.set()
                assert token.wait(4)
                outcome = result.get(timeout=5)
                assert isinstance(outcome, ToolCancelled)
                assert str(outcome) == "cancelled by test"
                assert peer.recv(1) == b""
        finally:
            worker.join(6)
            canceller.join(4)
        assert not worker.is_alive() and not canceller.is_alive()


@pytest.mark.parametrize("expire", [False, True])
def test_upstream_connect_uses_one_deadline_and_restores_timeout(monkeypatch, expire):
    token = CancellationToken()
    result = queue.Queue()
    # 建连、发送和部分响应消耗同一个预算。第六次读时钟位于第二个 peek 之前。
    ticks = iter([0.0, 0.1, 0.3, 0.5, 0.6, 1.1] if expire else
                 [0.0, 0.1, 0.3, 0.5, 0.6, 0.7, 0.8, 0.9])
    monkeypatch.setattr(egress, "time", SimpleNamespace(monotonic=lambda: next(ticks, 0.9)))

    with _listener() as server:
        proxy = egress.UpstreamProxy("127.0.0.1", server.getsockname()[1])

        def cooperate():
            with server.accept()[0] as peer, peer.makefile("rb") as incoming:
                peer.settimeout(3)
                result.put(_head(incoming))
                if expire:
                    peer.sendall(b"HTTP/1.1 200 OK\r\n")
                else:
                    peer.sendall(b"HTTP/1.1 200 OK\r\n\r\nready")
                result.put(peer.recv(1))

        worker = threading.Thread(target=cooperate, daemon=True)
        worker.start()
        try:
            with bind_cancellation_token(token):
                if expire:
                    with pytest.raises(egress.EgressConnectError) as failure:
                        egress.connect_pinned("approved.test", "127.0.0.1", 8080, timeout=1,
                                              upstream=proxy, environ={})
                    assert failure.value.error_code == "EGRESS_UPSTREAM_PROXY_UNAVAILABLE"
                    assert isinstance(failure.value.__cause__, TimeoutError)
                    assert str(failure.value.__cause__) == "upstream CONNECT deadline reached"
                else:
                    with egress.connect_pinned("approved.test", "127.0.0.1", 8080, timeout=1,
                                               upstream=proxy, environ={}) as tunnel:
                        assert tunnel.gettimeout() == 1
                        token.cancel("caller now owns socket")
                        with tunnel.makefile("rb") as incoming:
                            assert incoming.read(5) == b"ready"
                        tunnel.sendall(b"!")
            assert result.get(timeout=2).startswith(b"CONNECT 127.0.0.1:8080 HTTP/1.1\r\n")
            assert result.get(timeout=2) == (b"" if expire else b"!")
        finally:
            worker.join(4)
        assert not worker.is_alive()


def test_broker_connector_uses_route_lifetime_after_creator_cancellation(monkeypatch):
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    token = CancellationToken()
    token.cancel("route creator cancelled")
    result = queue.Queue()

    with _listener() as server:
        proxy = egress.UpstreamProxy("127.0.0.1", server.getsockname()[1])
        broker = egress.EgressBroker(upstream=proxy)
        decision = EgressDecision(True, "EGRESS_ALLOWLISTED", "approved.test", 8080, "allowlist",
                                  pinned_ip="127.0.0.1")

        def cooperate():
            with server.accept()[0] as peer, peer.makefile("rb") as incoming:
                peer.settimeout(3)
                result.put(_head(incoming))
                peer.sendall(b"HTTP/1.1 200 OK\r\n\r\nready")

        worker = threading.Thread(target=cooperate, daemon=True)
        worker.start()
        try:
            # 在两个解释器上确定性覆盖可由 worker 继承的已取消工具上下文。
            with bind_cancellation_token(token), broker._connect(decision) as tunnel, tunnel.makefile("rb") as incoming:
                assert incoming.read(5) == b"ready"
                assert current_cancellation_token() is token
            assert result.get(timeout=2).startswith(b"CONNECT 127.0.0.1:8080 HTTP/1.1\r\n")
        finally:
            worker.join(4)
            broker.close()
        assert not worker.is_alive()
