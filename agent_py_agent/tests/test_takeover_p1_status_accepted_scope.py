"""会话状态从原输入受理回到同一规范前台执行，冷读保持有界。"""
from __future__ import annotations

import http.client
import json
import time
from threading import Event, Thread, current_thread

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service, conversation_status_view
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_snapshot, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig


def test_accepted_input_publishes_original_scope_and_cold_build_can_finish(tmp_path, monkeypatch, record_property):
    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False,
                                    my_agent_home=str(home)), tmp_path / "workspace")
    paths = gateway_paths_from_root(agent.home_paths.root / "gateway")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    cold_entered, cold_release = Event(), Event()
    real_scan = control_service._snapshot_status_index
    scanned = []

    def scan(paths, scope, *, thread_id=""):
        scanned.append(scope.conversation_id)
        if scope.conversation_id == "cold-scope":
            cold_entered.set()
            assert cold_release.wait(5)
        return real_scan(paths, scope, thread_id=thread_id)

    def exchange(route, payload, *, actor="alice"):
        connection = http.client.HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=30)
        headers = {"Content-Type": "application/json", "X-Channel": "feishu",
                   "X-User-Id": actor, "X-Conversation-Id": payload["conversation_id"],
                   "X-Gateway-Token": server._local_client_credential}
        try:
            connection.request("POST", route, json.dumps(payload), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def status(conversation_id, **kwargs):
        return exchange("/control", {"command": "/status", "conversation_id": conversation_id}, **kwargs)

    def persisted():
        return {str(path.relative_to(home)): (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns)
                for path in home.rglob("*") if path.is_file()}

    try:
        # 先读已就绪的空会话，再经真实 /ask 确认写入，让旧视图与真实受理交错。
        initial_code, initial = status("warm-scope")
        assert initial_code == 200 and initial.get("ok") is True, initial
        assert initial["task_status"]["state"] == "idle"
        code, accepted = exchange("/ask", {"goal": "原生受理夹具", "conversation_id": "warm-scope",
                                          "metadata": {"message_id": "original-warm-ask"}})
        assert code == 202, accepted
        request_id = accepted["request_id"]
        inbox = paths.inbox / f"{request_id}.json"
        payload = read_json_snapshot(inbox).payload
        conversation = payload["conversation"]
        thread = agent.conversation_store.threads.get_or_create({
            **conversation, "owner_id": agent.home_paths.owner_id, "owner_home": str(agent.home_paths.owner_home_dir),
        })
        task_id = f"gateway:{request_id}"
        claim = agent.conversation_store.claims.acquire({
            "thread_id": thread.thread_id, "task_id": task_id, "reason": "gateway_foreground_turn",
        })
        assert claim is not None
        record = paths.processing / f"{request_id}.json"
        write_json_file_atomic(record, {**payload, "status": "processing", "conversation_claim": {
            "schema_version": "gateway_conversation_claim.v1", "request_id": request_id,
            "thread_id": thread.thread_id, "task_id": task_id,
        }})
        inbox.unlink()
        monkeypatch.setattr(control_service, "_snapshot_status_index", scan)
        fcntl = pytest.importorskip("fcntl")
        real_flock = fcntl.flock
        locks = []

        def track_lock(fd, operation):
            if (operation & fcntl.LOCK_EX) or ((operation & fcntl.LOCK_SH) and not (operation & fcntl.LOCK_NB)):
                locks.append(current_thread().name)
            return real_flock(fd, operation)

        monkeypatch.setattr(fcntl, "flock", track_lock)
        before = persisted()
        began = time.monotonic()
        code, observed = status("warm-scope")
        record_property("warm_status_latency_ms", (time.monotonic() - began) * 1000)
        assert code == 200 and observed.get("ok") is True, observed
        assert observed["request_id"] == request_id and observed["task_status"]["state"] == "running"
        assert observed["read_view"]["applied_seq"] > initial["read_view"]["applied_seq"]
        assert observed["read_view"]["coverage"] == "partial"
        assert "queued_count" not in observed["task_status"]
        assert scanned == [], "已验证的原请求点读无需扫描全局队列"
        assert persisted() == before

        code, foreign = status("warm-scope", actor="another")
        assert code == 200 and foreign["request_id"] != request_id
        assert foreign.get("task_status", {}).get("state") != "running"
        assert persisted() == before

        # 实际后台等待超过旧 50ms，但小于 scoped 首次读取的有界等待。
        def release_after_old_deadline():
            if cold_entered.wait(5):
                time.sleep(0.08)
            cold_release.set()

        releaser = Thread(target=release_after_old_deadline, daemon=True)
        releaser.start()
        began = time.monotonic()
        code, fresh = status("cold-scope")
        elapsed = time.monotonic() - began
        releaser.join(6)
        assert cold_entered.is_set()
        assert code == 200 and fresh.get("ok") is True and fresh["task_status"]["state"] == "idle", fresh
        assert 0.075 <= elapsed < conversation_status_view.conversation_status_snapshot_wait_seconds(None) + 1.0
        record_property("cold_status_latency_ms", elapsed * 1000)
        assert persisted() == before
        assert locks == []
    finally:
        cold_release.set()
        server.stop()
