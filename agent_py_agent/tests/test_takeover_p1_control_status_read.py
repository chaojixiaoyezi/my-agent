"""会话状态的真实 HTTP 控制入口与原持久控制边界。"""
from __future__ import annotations

import http.client
import json
import time

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    build_gateway_status_snapshot,
)
from agent_py_agent.agent.gateway_parts.conversation_status_view import (
    is_snapshot_conversation_control,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_coordinator_control_forward import cold  # noqa: F401


@pytest.mark.parametrize("text,expected", [
    ("/status", True), ("/status extra", False), ("/compact status", False),
    ("/stop", False), ("/btw 移动已有内容", False), ("/admin status", False),
])
def test_only_actual_conversation_status_uses_the_snapshot(text, expected):
    assert is_snapshot_conversation_control(parse_conversation_control(text)) is expected


def _pending(request_id, actor, conversation, *, status="pending"):
    return {
        "id": request_id, "kind": "ask", "status": status, "user_id": actor, "prompt": request_id,
        "conversation": {"channel": "feishu", "channel_conversation_id": conversation,
                         "canonical_user_id": actor, "channel_user_id": actor},
    }


def test_snapshot_source_is_owner_scoped_and_never_builds_an_owner(tmp_path):
    home = tmp_path / "cold-home"
    paths = gateway_paths_from_root(tmp_path / "spool")
    write_json_file_atomic(paths.processing / "exact.json",
                           _pending("exact", "alice", "session", status="processing"))
    write_json_file_atomic(paths.processing / "foreign.json",
                           _pending("foreign", "bob", "session", status="processing"))
    write_json_file_atomic(paths.inbox / "other-session.json", _pending("other-session", "alice", "other"))
    scope = GatewayControlScope("alice", "feishu", "session")
    result, coverage = build_gateway_status_snapshot(
        paths, scope, AgentConfig(), home, OwnerIdentity.provider_user("feishu", "alice"),
    )
    assert result["task_status"]["state"] == "running" and result["request_id"] == "exact"
    assert result["task_status"]["queued_count"] == 0 and coverage == "partial"
    assert "foreign" not in json.dumps(result)
    assert not home.exists()
    assert not (paths.root / "control_operations").exists()


def _wire(case, method, path, body=None, *, credential=True, actor="alice"):
    headers = {"Content-Type": "application/json", "X-Channel": case.owner.provider,
               "X-User-Id": actor, "X-Conversation-Id": "control-session"}
    if credential:
        headers["X-Gateway-Token"] = case.server._local_client_credential
    port = case.server.server.server_address[1]
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _storage_names(case):
    roots = (case.server.paths.root, case.server.control_plane.home_root / "owners")
    return tuple({str(path.relative_to(root)) for path in root.rglob("*")} for root in roots)


@pytest.mark.parametrize("cold", ["feishu"], indirect=True)
def test_real_cold_feishu_status_via_both_routes_leaves_no_prepared_or_storage_writes(cold):  # noqa: F811
    case = cold
    paths = case.server.paths
    request_id = "active-status-visible"
    write_json_file_atomic(paths.processing / f"{request_id}.json",
                           _pending(request_id, "alice", "control-session", status="processing"))
    before = _storage_names(case)
    old_agent_constructions = len(case.constructions)
    for route, field in (("/control", "command"), ("/ask", "goal")):
        body = {field: "/status", "conversation_id": "control-session",
                "metadata": {"message_id": "real-status-does-not-create-an-op"}}
        deadline = time.monotonic() + 3
        while True:
            status, result = _wire(case, "POST", route, body)
            assert status == 200, result
            assert (result["kind"], result["status"], result["disposition"]) == (
                "status", "control", "system_command",
            )
            assert "operation_id" not in result and "receipt_id" not in result
            if result.get("ok"):
                break
            assert result["effect_outcome"] == "not_started"
            assert time.monotonic() < deadline, result
            time.sleep(0.02)
        assert result["task_status"]["state"] == "running"
        assert result["request_id"] == request_id
        assert result["delivery_status"] == "accepted"
        assert result["read_view"]["coverage"] == "partial"
    assert _storage_names(case) == before
    assert case.server.agent is None and len(case.constructions) == old_agent_constructions


@pytest.mark.parametrize("cold", ["feishu"], indirect=True)
def test_real_old_status_get_and_new_mutating_control_keep_durable_receipts(cold):  # noqa: F811
    case = cold
    paths = case.server.paths
    scope = GatewayControlScope("alice", "feishu", "control-session",
                                {"message_id": "old-prepared-status"}, resolved_owner=case.owner)
    operation_id, digest = operations.gateway_control_operation_identity(scope, "/status")
    original = operations._new_control_operation_receipt(scope, "status", "/status", operation_id, digest)
    path = operations.gateway_control_operation_path(paths, operation_id)
    write_json_file_atomic(path, original.to_dict())
    before = path.read_bytes()
    status, payload = _wire(case, "GET", f"/control-status/{operation_id}")
    assert status == 200 and payload["operation_id"] == operation_id and payload["control_state"] == "prepared"
    assert path.read_bytes() == before
    denied, _ = _wire(case, "GET", f"/control-status/{operation_id}", actor="another-user")
    assert denied == 403
    status, fresh = _wire(case, "POST", "/control", {
        "command": "/status", "conversation_id": "control-session",
        "metadata": {"message_id": scope.metadata["message_id"]},
    })
    assert status == 200 and "operation_id" not in fresh
    assert path.read_bytes() == before

    status, payload = _wire(case, "POST", "/control", {
        "command": "/schedule pause " + case.job["alias"], "conversation_id": "control-session",
        "metadata": {"message_id": "durable-pause"},
    })
    assert status == 202 and payload["kind"] == "schedule" and payload["control_state"] == "prepared", payload
    assert operations.gateway_control_operation_path(paths, payload["operation_id"]).is_file()


def test_live_stop_invalidates_own_status_without_waiting_for_blocked_refresh(tmp_path, monkeypatch):
    from threading import Event
    from types import SimpleNamespace

    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import conversation_status_view as status_view
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.io import read_json_snapshot

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    processing = paths.processing / "same-request.json"
    write_json_file_atomic(processing, _pending("same-request", "alice", "control-session", status="processing"))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    blocked, release = Event(), Event()
    build = status_view.build_gateway_status_snapshot

    def pause_refresh(*args):
        if blocked.is_set():
            assert release.wait(5)
        return build(*args)

    monkeypatch.setattr(status_view, "build_gateway_status_snapshot", pause_refresh)
    case = SimpleNamespace(server=server, owner=OwnerIdentity.provider_user("feishu", "alice"))

    def query():
        code, result = _wire(case, "POST", "/control", {"command": "/status", "conversation_id": "control-session"})
        assert code == 200 and "operation_id" not in result, result
        return result

    def wait_for_status():
        deadline = time.monotonic() + 5
        while True:
            result = query()
            if result["ok"]:
                return result
            assert time.monotonic() < deadline, result
            time.sleep(0.02)

    try:
        before = wait_for_status()
        assert before["task_status"]["state"] == "running"
        blocked.set()
        code, stop = _wire(case, "POST", "/control", {
            "command": "/stop", "conversation_id": "control-session",
            "metadata": {"message_id": "physical-stop"},
        })
        assert code in {200, 202} and stop["kind"] == "stop", stop
        assert read_json_snapshot(processing).payload["cancel_requested"] is True
        stale = query()
        assert not stale["ok"] and stale["error_code"] == "CONVERSATION_STATUS_WRITE_PENDING"
        release.set()
        after = wait_for_status()
        assert after["request_id"] == "same-request"
        assert after["task_status"]["state"] == "stopping"
        assert after["read_view"]["applied_seq"] > before["read_view"]["applied_seq"]
    finally:
        release.set()
        server.stop()


@pytest.mark.parametrize("cold", [("feishu", True)], indirect=True)
def test_cold_coordinator_refreshes_old_snapshot_after_external_worker_stop(cold, monkeypatch):  # noqa: F811
    import subprocess
    import sys
    from threading import Event

    from agent_py_agent.agent.gateway_parts import conversation_status_view as status_view
    from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target

    case = cold
    scope = {"conversation_id": "control-session"}
    paths = case.server.paths
    child_ready = paths.root.parent / "stop-worker-imported"
    args = [str(paths.root), str(case.agent.home_paths.root), str(case.agent.root),
            str(case.seeded.conversation_store.storage.root), case.controller.c_run_id,
            str(case.server.server.server_address[1]), str(child_ready)]
    blocked, release = Event(), Event()
    build = status_view.build_gateway_status_snapshot

    def freeze(*args):
        if blocked.is_set():
            assert release.wait(90)
        return build(*args)

    monkeypatch.setattr(status_view, "build_gateway_status_snapshot", freeze)

    def query():
        code, payload = _wire(case, "POST", "/control", {**scope, "command": "/status"})
        assert code == 200 and payload["kind"] == "status", payload
        return payload

    def wait_for_status(seconds=5):
        deadline = time.monotonic() + seconds
        while True:
            payload = query()
            if payload["ok"]:
                return payload
            assert time.monotonic() < deadline, repr(payload)
            time.sleep(0.02)

    python = [sys.executable]
    if sys._xoptions.get("gil") == "0":
        python.extend(("-X", "gil=0"))
    with subprocess.Popen(
        [*python, "-c", _EXTERNAL_STOP_WORKER, *args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child:
        try:
            # 将繁重的子解释器首次导入与停止协议的有界观测拆开。
            deadline = time.monotonic() + 360
            while not child_ready.exists():
                assert child.poll() is None, child.stderr.read() if child.poll() is not None else ""
                assert time.monotonic() < deadline, "独立 Worker 未完成首次导入"
                time.sleep(0.1)
            # 测试工人尚未启动续约线程，通过真实续约保留同一个原任务的桥接租约。
            renewed = case.seeded.conversation_store.claims.renew({
                "thread_id": case.thread.thread_id, "claim_id": case.claim["claim_id"],
                "lease_seconds": 180,
            })
            assert renewed is not None and renewed["claim_id"] == case.claim["claim_id"]
            before = wait_for_status(seconds=30)
            assert before["task_status"]["state"] == "running"
            blocked.set()
            target = read_gateway_execution_target(paths, case.seeded.conversation_store, case.thread.thread_id)
            assert target is not None and target.task_id == case.task.task_id
            code, submitted = _wire(case, "POST", "/control", {
                **scope, "command": "/stop", "metadata": {
                    "message_id": "worker-stop-other-process",
                    "expected_turn_id": target.turn_id, "expected_execution": target.to_dict(),
                },
            })
            assert code == 202 and submitted["control_state"] == "prepared", submitted
            operation_id = submitted["operation_id"]
            prepared = query()
            assert prepared["read_view"]["applied_seq"] == before["read_view"]["applied_seq"]
            stdout, stderr = child.communicate(operation_id + "\n", timeout=90)
            assert child.returncode == 0, stderr
            result = json.loads(stdout.splitlines()[-1])
            assert result["worker_pid"] != result["parent_pid"] and result["task_status"] == "interrupted"
            receipt_path = operations.gateway_control_operation_path(paths, operation_id)
            durable = receipt_path.read_bytes()
            code, completed = _wire(case, "GET", f"/control-status/{operation_id}")
            assert code == 200 and completed["control_state"] == "completed" and completed["ok"]
            stale = query()
            assert not stale["ok"] and stale["error_code"] == "CONVERSATION_STATUS_WRITE_PENDING"
            # 复读已完成回执不得重新写文件或推进同一停止的序号。
            assert _wire(case, "GET", f"/control-status/{operation_id}") == (code, completed)
            assert receipt_path.read_bytes() == durable
            release.set()
            after = wait_for_status()
            assert after["task_status"]["state"] in {"idle", "stopping"}
            assert after["read_view"]["applied_seq"] == before["read_view"]["applied_seq"] + 1
        finally:
            release.set()
            if child.poll() is None:
                child.kill()


_EXTERNAL_STOP_WORKER = r"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

from pytest import MonkeyPatch
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_coordinator_control_forward import consume, worker

gateway, home, workspace, store, generation, port, ready = sys.argv[1:]
Path(ready).touch()
operation = sys.stdin.readline().strip()
assert operation
case = NS(
    server=NS(paths=gateway_paths_from_root(Path(gateway)),
              server=NS(server_address=("127.0.0.1", int(port)))),
    agent=NS(home_paths=NS(root=Path(home)), root=Path(workspace)),
    seeded=NS(conversation_store=NS(storage=NS(root=Path(store)))),
    controller=NS(c_run_id=generation),
    owner=OwnerIdentity.provider_user("feishu", "alice"),
    worker_config=AgentConfig(my_agent_home=home, model_backend="echo",
                              gateway_per_user_owner_scoping=True,
                              enable_plugins=False, enable_subagents=True),
    task=None,
)
with MonkeyPatch.context() as patch:
    with worker(case, patch) as (actual, pump):
        receipt = consume(case, pump, operation)
        assert receipt.state == "completed" and receipt.result["ok"], receipt.to_dict()
        task = actual.conversation_store.tasks.load(receipt.dispatch["execution"]["task_id"])
        print(json.dumps({"worker_pid": os.getpid(), "parent_pid": os.getppid(), "task_status": task.status}))
"""
