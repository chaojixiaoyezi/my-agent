"""真实 MCP 管道中的 reader 自主清理与原代路由释放。"""

import os
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.attempt.egress_broker import SandboxEgressPlan
from agent_py_agent.tests.test_conveyor_m25_lazy_mcp import _registry
from agent_py_agent.tests.test_egress_broker import _auth, _exchange
from agent_py_agent.tests.test_r2_plugin_route_lifetime import _assert_routes
from agent_py_agent.tests.test_r2_plugin_route_lifetime import harness as harness

# 初始化正常完成后，由测试独占的管道显式触发独立服务端请求。
_READER_CHILD = """
import json
import os
import subprocess
import sys

for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        result = {"protocolVersion": message["params"]["protocolVersion"],
                  "capabilities": {}, "serverInfo": {}}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    elif message["method"] == "notifications/initialized":
        break
os.close(0)
with os.fdopen(int(sys.argv[1]), "rb") as trigger:
    trigger.read(1)
    if sys.argv[2] == "epipe":
        print(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}), flush=True)
        trigger.read(1)
    elif sys.argv[2] == "read_error":
        os.write(1, bytes([255, 10]))
        trigger.read(1)
    elif sys.argv[2] == "survivor":
        fd = int(sys.argv[3])
        code = ("import socket, sys; s=socket.socket(fileno=int(sys.argv[1])); "
                "s.sendall(s.recv(1)); s.recv(1); s.close()")
        subprocess.Popen([sys.executable, "-c", code, str(fd)], pass_fds=(fd,),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""


@contextmanager
def _reader_trigger(harness, mode="epipe", *, extra_fds=()):
    read_fd, write_fd = os.pipe()
    try:
        args = [sys.executable, "-c", _READER_CHILD, str(read_fd), mode, *map(str, extra_fds)]
        harness.child = (args, (read_fd, *extra_fds))
        transport = harness.client.start()
        yield transport, write_fd
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _run_reader(transport, write_fd, *, mode="epipe"):
    os.write(write_fd, b"x")
    if mode == "epipe":
        transport.control_sender.join(timeout=7)
        assert not transport.control_sender.is_alive()
    transport.reader.join(timeout=7)
    assert not transport.reader.is_alive()
    assert transport.binding.process.returncode is not None
    assert transport._receipt is not None
    assert all(stream.closed for stream in (
        transport.binding.process.stdin, transport.binding.process.stdout, transport.binding.process.stderr))
    return transport._receipt


def _observe_release(transport, monkeypatch):
    actual_release = SandboxEgressPlan.release
    releases = []

    def release(plan):
        assert not transport.cleanup_lock.locked()
        assert not transport.write_lock.locked()
        releases.append(plan)
        actual_release(plan)

    monkeypatch.setattr(SandboxEgressPlan, "release", release)
    return releases


@pytest.mark.parametrize("shared", [False, True])
def test_reader_confirmed_cleanup_releases_only_its_route_claim(harness, shared, monkeypatch):
    with _reader_trigger(harness) as (transport, write_fd):
        releases = _observe_release(transport, monkeypatch)
        other = harness.broker.acquire_route(harness.policy, kind="tcp") if shared else None
        try:
            _assert_routes(harness, leases=1 + shared, listeners=1)
            assert _run_reader(transport, write_fd).confirmed
            assert not harness.client.is_running()
            assert harness.client.idle_stop_if_due(harness.client.last_used + 2, 1) is None
            _assert_routes(harness, leases=int(shared), listeners=int(shared))
            assert transport.terminate().confirmed
            assert len(releases) == 1
        finally:
            if other is not None:
                other.release()


@pytest.mark.parametrize("mode", ["eof", "read_error"])
def test_terminal_reader_settles_original_pipe_and_shared_route(harness, mode):
    with _reader_trigger(harness, mode) as (transport, write_fd):
        harness.child = None
        other = type(harness.client)(harness.client.activation_ref.owner(), harness.client.installation)
        try:
            remaining = other.start()
            _assert_routes(harness, leases=2, listeners=1)
            assert _run_reader(transport, write_fd, mode=mode).confirmed
            if mode == "eof":
                assert transport.binding.process.returncode == 0
            assert harness.client.idle_stop_if_due(harness.client.last_used + 2, 1) is None
            _assert_routes(harness, leases=1, listeners=1)
            remaining.notify("notifications/progress", {})
            route = harness.leases[-1].route
            reply = _exchange(("127.0.0.1", route.port),
                              f"CONNECT 127.0.0.1:1 HTTP/1.1\r\n{_auth(route)}\r\n".encode())
            assert reply.startswith(b"HTTP/1.1 403") and b"EGRESS_" in reply
        finally:
            assert other.stop().confirmed
        _assert_routes(harness, leases=0, listeners=0)


def test_normal_exit_with_live_descendant_retains_route_until_idle_confirmation(harness, tmp_path, monkeypatch):
    probe, peer = socket.socketpair()
    with probe, peer, _reader_trigger(harness, "survivor", extra_fds=(peer.fileno(),)) as (transport, write_fd):
        peer.close()
        probe.settimeout(7)
        harness.confirmed = False
        assert not _run_reader(transport, write_fd, mode="survivor").confirmed
        assert transport.binding.process.returncode == 0
        probe.sendall(b"x")
        assert probe.recv(1) == b"x"  # 原进程已退出，独立后裔仍在。
        _assert_routes(harness, leases=1, listeners=1)
        probe.shutdown(socket.SHUT_WR)
        assert probe.recv(1) == b""
        harness.confirmed = True
        registry = _registry(tmp_path, servers={}, capability_pack_mcp_idle_stop_seconds=1)
        registry.prepare_for_run()
        registry._mcp_clients.append(harness.client)
        harness.client.last_used -= 2
        release = SandboxEgressPlan.release

        def check_registry_lock():
            assert registry._mcp_prepare_lock.acquire(blocking=False)
            registry._mcp_prepare_lock.release()

        def unlocked_release(plan):
            with ThreadPoolExecutor(1) as observer:
                observer.submit(check_registry_lock).result(3)
            release(plan)

        monkeypatch.setattr(SandboxEgressPlan, "release", unlocked_release)
        try:
            registry.prepare_for_run()
            assert transport._receipt.confirmed
            _assert_routes(harness, leases=0, listeners=0)
        finally:
            registry.close_mcp_clients()


def test_unknown_reader_cleanup_releases_only_after_transport_confirms(harness, monkeypatch):
    with _reader_trigger(harness) as (transport, write_fd):
        releases = _observe_release(transport, monkeypatch)
        harness.confirmed = False
        assert not _run_reader(transport, write_fd).confirmed
        _assert_routes(harness, leases=1, listeners=1)
        assert releases == []

        harness.confirmed = True
        receipt = transport.terminate()
        assert receipt.confirmed and transport.terminate() is receipt
        _assert_routes(harness, leases=0, listeners=0)
        assert len(releases) == 1



def test_late_reader_notification_cannot_release_replacement_route(harness, monkeypatch):
    with _reader_trigger(harness) as (first, write_fd):
        pending, resume = threading.Event(), threading.Event()
        release_original = harness.client._release_transport_egress

        def release(transport):
            if threading.current_thread() is first.control_sender:
                pending.set()
                assert resume.wait(timeout=7)
            release_original(transport)

        monkeypatch.setattr(harness.client, "_release_transport_egress", release)
        os.write(write_fd, b"x")
        try:
            assert pending.wait(timeout=7)
            assert first._receipt is not None and first._receipt.confirmed
            harness.child = None
            replacement = harness.client.reconnect()
            assert replacement is not first and replacement.is_running()
            assert harness.leases[0] is not harness.leases[1]
            _assert_routes(harness, leases=1, listeners=1)
        finally:
            resume.set()
            first.control_sender.join(timeout=7)
            first.reader.join(timeout=7)
        assert not first.control_sender.is_alive()
        assert not first.reader.is_alive()
        _assert_routes(harness, leases=1, listeners=1)
