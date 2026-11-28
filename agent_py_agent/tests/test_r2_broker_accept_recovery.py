"""在同一真实监听上注入一次系统错误，再用原租约和端点验证服务。"""

import base64
import errno
import socket
import threading

import pytest

from agent_py_agent.agent.attempt import egress_broker as egress
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy


def _broker():
    return egress.EgressBroker(gateway_endpoint=lambda: ((), "not_applicable"), route_max_tunnels=1,
                               max_tunnels=1)


class _AcceptOnce:
    def __init__(self, listener, error):
        self.listener = listener
        self.error = error
        self.entered = threading.Event()

    def accept(self):
        if not self.entered.is_set():
            self.entered.set()
            raise OSError(self.error, "injected listener error")
        return self.listener.accept()

    def __getattr__(self, name):
        return getattr(self.listener, name)


def _wrap_listener(broker, monkeypatch, wrapper):
    original = broker._open_listener

    def open_listener(*args):
        listener = original(*args)
        listener.sock = wrapper(listener.sock)
        return listener

    monkeypatch.setattr(broker, "_open_listener", open_listener)


def _serve_one(route, origin):
    port = origin.getsockname()[1]
    auth = base64.b64encode(f"egress:{route.token}".encode())
    with socket.create_connection(("127.0.0.1", route.port), timeout=3) as client:
        client.sendall(f"GET http://127.0.0.1:{port}/verify HTTP/1.1\r\n".encode()
                       + b"Proxy-Authorization: Basic " + auth + b"\r\nConnection: close\r\n\r\n")
        client.shutdown(socket.SHUT_WR)
        with origin.accept()[0] as peer:
            peer.settimeout(3)
            with peer.makefile("rb") as incoming:
                assert incoming.readline() == b"GET /verify HTTP/1.1\r\n"
                while line := incoming.readline():
                    if line == b"\r\n":
                        break
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        with client.makefile("rb") as response:
            assert response.read().endswith(b"\r\n\r\nok")


@pytest.fixture
def origin():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        sock.settimeout(3)
        port = sock.getsockname()[1]
        policy = NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit")
        yield sock, policy


@pytest.mark.parametrize("error", [errno.ECONNABORTED, errno.EMFILE])
def test_accept_recovers_on_original_lease(error, origin, monkeypatch):
    broker = _broker()
    _wrap_listener(broker, monkeypatch, lambda sock: _AcceptOnce(sock, error))
    waited = []

    class _Clock:
        monotonic = staticmethod(egress.time.monotonic)

        @staticmethod
        def sleep(seconds):
            waited.append(seconds)

    monkeypatch.setattr(egress, "time", _Clock)
    try:
        server, policy = origin
        lease = broker.acquire_route(policy)
        _serve_one(lease.route, server)
        assert lease.route.max_tunnels == 1
        snapshot = broker.snapshot()
        assert snapshot["routes_alive"] == snapshot["route_leases"] == 1
        assert snapshot["listener_restarts_total"] == 0
        assert waited == ([egress._EGRESS_ACCEPT_POLL_SECONDS] if error == errno.EMFILE else [])
        lease.release()
    finally:
        broker.close()


def test_fatal_accept_marks_listener_dead(origin, monkeypatch):
    broker = _broker()
    _wrap_listener(broker, monkeypatch, lambda sock: _AcceptOnce(sock, errno.EBADF))
    try:
        _server, policy = origin
        lease = broker.acquire_route(policy)
        listener = broker._routes[lease.route.key]
        listener.thread.join(3)
        assert not listener.thread.is_alive()
        snapshot = broker.snapshot()
        assert snapshot["routes_alive"] == 0
        assert snapshot["route_leases"] == 1
        lease.release()
    finally:
        broker.close()


@pytest.mark.parametrize("step", ["setup", "start"])
def test_connection_failure_returns_capacity_and_preserves_listener(step, origin, monkeypatch):
    broker = _broker()
    injected = threading.Event()

    class _SetupFailure:
        def __init__(self, sock):
            self.sock = sock

        def settimeout(self, seconds):
            injected.set()
            raise OSError(errno.EINVAL, "injected setup failure")

        def __getattr__(self, name):
            return getattr(self.sock, name)

    class _WrapConnection:
        def __init__(self, listener):
            self.listener = listener

        def accept(self):
            sock, addr = self.listener.accept()
            return (sock if injected.is_set() else _SetupFailure(sock)), addr

        def __getattr__(self, name):
            return getattr(self.listener, name)

    if step == "setup":
        _wrap_listener(broker, monkeypatch, _WrapConnection)
    else:
        start = threading.Thread.start

        def start_once(thread):
            if thread.name == "egress-tunnel" and not injected.is_set():
                injected.set()
                raise RuntimeError("injected worker start failure")
            return start(thread)

        monkeypatch.setattr(threading.Thread, "start", start_once)

    try:
        server, policy = origin
        lease = broker.acquire_route(policy)
        with socket.create_connection(("127.0.0.1", lease.route.port), timeout=3) as failed:
            failed.shutdown(socket.SHUT_WR)
            with failed.makefile("rb") as response:
                response.read()
        assert injected.is_set()
        _serve_one(lease.route, server)
        assert broker.snapshot()["routes_alive"] == 1
        assert broker.snapshot()["listener_restarts_total"] == 0
        lease.release()
    finally:
        broker.close()
