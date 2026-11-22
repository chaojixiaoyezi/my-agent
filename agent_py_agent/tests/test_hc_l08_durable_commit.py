"""真实原 Gateway 写入与回环读取的持久边界。"""

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import durable_commit
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_gateway_request_once
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import (
    archive_request,
    claim_request,
    ensure_gateway_folders,
)
from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver
from agent_py_agent.cli.gateway_loops import _write_gateway_heartbeat
from agent_py_agent.tests.test_s2w2_tui_network_mode import startup_gateway as startup_gateway


def _payload(request_id):
    return {
        "id": request_id, "request_id": request_id, "kind": "ask", "goal": "durability fixture",
        "user_id": "local-cli", "metadata": {"client_input_digest": f"digest-{request_id}"},
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin 设备屏障")
@pytest.mark.parametrize("phase", ["admission", "terminal"])
def test_two_actual_gateway_commits_acknowledge_one_media_barrier(tmp_path, monkeypatch, record_property, phase):
    import fcntl

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    claims = {}
    if phase == "terminal":
        for request_id in ("one", "two"):
            pending, _ = write_gateway_request_once(paths, _payload(request_id))
            claims[request_id] = claim_request(paths, pending)
            assert claims[request_id] is not None

    def commit(request_id):
        if phase == "admission":
            return write_gateway_request_once(paths, _payload(request_id))
        claim = claims[request_id]
        return archive_request(
            paths, claim.path, paths.done, request_id,
            terminal_response={"id": request_id, "ok": True, "status": "done", "response": "terminal reply"},
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        )

    arrived, proceed = threading.Event(), threading.Event()
    native_finish = durable_commit._finish_sync_group
    native_fcntl = fcntl.fcntl
    observed = []

    def await_actual_members(fd, key, batch):
        arrived.set()
        assert batch.ready.wait(10)
        assert proceed.wait(10)
        observed.append(("group", batch.members, key[2]))
        native_finish(fd, key, batch)

    def count_physical_barriers(fd, command, *args):
        begin = monotonic()
        result = native_fcntl(fd, command, *args)
        if command == fcntl.F_FULLFSYNC:
            observed.append(("physical", result, monotonic() - begin))
        return result

    monkeypatch.setattr(durable_commit, "_GROUP_LIMIT", 2)
    monkeypatch.setattr(durable_commit, "_finish_sync_group", await_actual_members)
    monkeypatch.setattr(fcntl, "fcntl", count_physical_barriers)
    with ThreadPoolExecutor(max_workers=2) as worker:
        first = worker.submit(commit, "one")
        try:
            assert arrived.wait(10)
            second = worker.submit(commit, "two")
            until = monotonic() + 10
            while monotonic() < until:
                with durable_commit._groups_lock:
                    if not durable_commit._groups:
                        break
                threading.Event().wait(0.005)
            assert not durable_commit._groups, "未能见到两个真实请求到达同一个待确认组"
            assert not first.done() and not second.done()
        finally:
            proceed.set()
        one, two = first.result(10), second.result(10)
        if phase == "admission":
            assert one == (paths.inbox / "one.json", True)
            assert two == (paths.inbox / "two.json", True)
        else:
            assert one.disposition.value == two.disposition.value == "committed"
            assert not (paths.processing / "one.json").exists()
            assert not (paths.processing / "two.json").exists()
    group, physical = observed
    assert group == ("group", 2, phase)
    assert physical[:2] == ("physical", 0)
    record_property("fullfsync_wall_seconds", physical[2])


@pytest.mark.skipif(sys.platform != "darwin", reason="注入 Darwin 受理设备确认时序")
def test_loopback_unkeyed_ask_acknowledges_only_after_durable_admission(startup_gateway, monkeypatch):
    from agent_py_agent.agent.gateway_parts import http_service

    request_id = "durable-legacy-http"
    pending = startup_gateway.paths.inbox / f"{request_id}.json"
    entered, release = threading.Event(), threading.Event()
    native_sync = durable_commit._sync_path

    def pause(path, phase, *, data_already_synced):
        if path == pending and phase == "admission":
            entered.set()
            assert release.wait(10)
        return native_sync(path, phase, data_already_synced=data_already_synced)

    monkeypatch.setattr(http_service, "_generate_request_id", lambda: request_id)
    monkeypatch.setattr(durable_commit, "_sync_path", pause)
    host = SimpleNamespace(config=startup_gateway.host.config,
                           gateway_network_headers=lambda: {"X-Gateway-Token": startup_gateway.token})
    port = startup_gateway.server.server.server_address[1]
    client = NetworkGatewayObserver(host, f"http://127.0.0.1:{port}")

    with ThreadPoolExecutor(max_workers=1) as worker:
        ask = worker.submit(client.request_json, "POST", "/ask", {"goal": "durability fixture"},
                            total_deadline_seconds=12)
        try:
            assert entered.wait(5), ask.result() if ask.done() else "未进入真实 HTTP 受理设备确认"
            assert pending.is_file()
            assert not ask.done()
        finally:
            release.set()
        status, body = ask.result(10)
    assert (status, body["request_id"], body["status"]) == (202, request_id, "queued")


@pytest.mark.skipif(sys.platform != "darwin", reason="注入 Darwin 设备确认时序")
def test_loopback_terminal_waits_for_original_durable_confirmation(startup_gateway, monkeypatch):
    paths = startup_gateway.paths
    request_id = "durable-l08"
    pending, _ = write_gateway_request_once(paths, _payload(request_id))
    claim = claim_request(paths, pending)
    assert claim is not None
    entered, release = threading.Event(), threading.Event()
    native_sync = durable_commit._sync_path

    def pause(path, phase, *, data_already_synced):
        if phase == "terminal" and path == paths.terminal / f"{request_id}.json":
            entered.set()
            assert release.wait(10)
        return native_sync(path, phase, data_already_synced=data_already_synced)

    monkeypatch.setattr(durable_commit, "_sync_path", pause)
    client = NetworkGatewayObserver(
        SimpleNamespace(config=startup_gateway.host.config,
                        gateway_network_headers=lambda: {"X-Gateway-Token": startup_gateway.token}),
        f"http://127.0.0.1:{startup_gateway.server.server.server_address[1]}",
    )

    def read():
        return client.request_json("GET", f"/result/{request_id}")

    response = {"id": request_id, "ok": True, "status": "done", "response": "original reply"}
    with ThreadPoolExecutor(max_workers=1) as worker:
        commit = worker.submit(
            archive_request, paths, claim.path, paths.done, request_id, terminal_response=response,
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        )
        try:
            assert entered.wait(10)
            assert (paths.terminal / f"{request_id}.json").is_file()
            status, body = read()
            assert (status, body.get("status_phase")) == (202, "closing"), (status, body)
            assert "response" not in body
            assert not commit.done()
        finally:
            release.set()
        assert commit.result(10).disposition.value == "committed"
    status, body = read()
    assert (status, body["response"]) == (200, "original reply")



def test_real_i10b_process_heartbeat_never_requests_sync(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    agent = SimpleNamespace(subagents=SimpleNamespace(workspace=paths.root),
                            config=SimpleNamespace(gateway_processing_timeout_seconds=900))
    attempts = []
    native_fsync = os.fsync

    def observe_sync(fd):
        attempts.append("fsync")
        return native_fsync(fd)

    monkeypatch.setattr(os, "fsync", observe_sync)
    if hasattr(os, "fdatasync"):
        native_fdatasync = os.fdatasync

        def observe_fdatasync(fd):
            attempts.append("fdatasync")
            return native_fdatasync(fd)

        monkeypatch.setattr(os, "fdatasync", observe_fdatasync)
    if sys.platform == "darwin":
        import fcntl

        native_fcntl = fcntl.fcntl

        def observe_fcntl(fd, command, *args):
            if command == fcntl.F_FULLFSYNC:
                attempts.append("F_FULLFSYNC")
            return native_fcntl(fd, command, *args)

        monkeypatch.setattr(fcntl, "fcntl", observe_fcntl)
    _write_gateway_heartbeat(paths, agent, status="running", pid=os.getpid())
    heartbeat = read_json_file(paths.heartbeat)
    assert heartbeat["process_identity"]["pid"] == os.getpid()
    assert heartbeat["request_lease_mode"] == "bridge"
    assert attempts == []
