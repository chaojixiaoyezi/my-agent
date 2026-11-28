"""真实 MCP 管道中的 reader 自主清理与原代路由释放。"""

import os
import sys
import threading
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.attempt.egress_broker import SandboxEgressPlan
from agent_py_agent.tests.test_r2_plugin_route_lifetime import _assert_routes
from agent_py_agent.tests.test_r2_plugin_route_lifetime import harness as harness

# 初始化正常完成后，由测试独占的管道显式触发独立服务端请求。
_READER_CHILD = """
import json
import os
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
    if trigger.read(1):
        print(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}), flush=True)
        trigger.read(1)
"""


@contextmanager
def _reader_trigger(harness):
    read_fd, write_fd = os.pipe()
    try:
        harness.child = ([sys.executable, "-c", _READER_CHILD, str(read_fd)], (read_fd,))
        transport = harness.client.start()
        yield transport, write_fd
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _run_reader(transport, write_fd):
    os.write(write_fd, b"x")
    transport.reader.join(timeout=7)
    assert not transport.reader.is_alive()
    assert transport.binding.process.returncode is not None
    assert transport._receipt is not None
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
            if threading.current_thread() is first.reader:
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
            first.reader.join(timeout=7)
        assert not first.reader.is_alive()
        _assert_routes(harness, leases=1, listeners=1)
