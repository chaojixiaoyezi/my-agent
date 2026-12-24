"""H1-02：共享积压时按 owner 点读热请求，只有覆盖已证明才报告空闲。"""
from __future__ import annotations

import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import client_inflight_projection as projection
from agent_py_agent.agent.gateway_parts.client_inflight_projection import (
    client_inflight_index,
    client_inflight_projection,
)
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    _scope_request_payload,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_active_index import reconcile_active_slice
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.gateway_parts.request_ready_index import pending_ready_change
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


def _request(scope, request_id, status, *, thread_id="current-thread", owner=None):
    row = {
        **_scope_request_payload(scope),
        "id": request_id, "status": status, "turn_phase": "open",
        "conversation_thread_id": thread_id,
    }
    if owner is not None:
        row[REQUEST_OWNER_KEY] = asdict(owner)
    return row


@pytest.fixture(params=["local", "feishu"])
def owner_spool(tmp_path, request):
    with kept_files.writable_process_scope(False):
        channel = request.param
        actor = "local-agent" if channel == "local" else "feishu-alice"
        owner = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user(channel, actor)
        scope = GatewayControlScope(actor, channel, "current-conversation")
        paths = gateway_paths_from_root(tmp_path / "gateway")
        for folder in (paths.processing, paths.inbox, paths.terminal):
            folder.mkdir(parents=True)
        server = SimpleNamespace(paths=paths, agent=SimpleNamespace(
            config=AgentConfig(gateway_per_user_owner_scoping=True),
            home_paths=SimpleNamespace(root=tmp_path / "isolated-home"),
        ))
        yield server, scope, owner


def _write_old_request(folder, row):
    path = folder / f"{row['id']}.json"
    path.write_text(json.dumps(row), encoding="utf-8")
    return path


def _rebuild(inbox):
    for _ in range(64):
        if not reconcile_active_slice(inbox, wait=True):
            return
    pytest.fail("活动索引未收敛")


def test_large_shared_spool_keeps_owner_and_legacy_candidates(owner_spool):
    server, scope, owner = owner_spool
    for folder, status in ((server.paths.processing, "processing"), (server.paths.inbox, "pending")):
        for number in range(513):
            actor = f"foreign-{number}"
            foreign_scope = GatewayControlScope(actor, "feishu", scope.conversation_id)
            foreign_owner = OwnerIdentity.provider_user("feishu", actor)
            row = _request(foreign_scope, f"foreign-{status}-{number}", status,
                           owner=foreign_owner if number % 2 else None)
            row["prompt"] = "字" * 512
            _write_old_request(folder, row)

    active = _write_old_request(server.paths.processing, _request(scope, "active", "processing", owner=owner))
    # 旧版本可能没有冻结 owner，按 actor 分片找到后仍须复核原正文。
    queued = _write_old_request(server.paths.inbox, _request(scope, "queued", "pending"))
    _write_old_request(server.paths.processing, _request(
        scope, "wrong-thread", "processing", thread_id="older-thread", owner=owner,
    ))
    entries = {"binding": (scope, "current-thread")}
    unknown = client_inflight_projection(server, scope, "current-thread")
    assert unknown["in_flight_status"] == "unknown" and not unknown["progress_path"]
    assert client_inflight_index(server, scope, entries) == ({}, "partial")

    _rebuild(server.paths.inbox)
    found = client_inflight_projection(server, scope, "current-thread")
    assert found["in_flight_status"] == "processing"
    assert found["active_request_id"] == "active" and found["queued_request_ids"] == ["queued"]
    assert client_inflight_index(server, scope, entries) == ({
        "binding": {"status": "running", "active_request_id": "active", "active_run_id": ""},
    }, "complete")

    # 模拟原件 owner 已变化但活动索引仍保留旧成员，索引不能为正文授予归属。
    foreign_owner = OwnerIdentity.provider_user("feishu", "foreign-owner")
    _write_old_request(active.parent, _request(scope, "active", "processing", owner=foreign_owner))
    found = client_inflight_projection(server, scope, "current-thread")
    assert (found["in_flight_status"], found["active_request_id"]) == ("pending", "queued")
    queued.unlink()
    assert client_inflight_projection(server, scope, "current-thread")["in_flight_status"] == "idle"


def test_uncommitted_owner_frontier_cannot_report_idle(owner_spool):
    server, scope, owner = owner_spool
    inbox = server.paths.inbox
    _rebuild(inbox)
    row = _request(scope, "new-pending", "pending", owner=owner)
    path = inbox / "new-pending.json"
    assert client_inflight_projection(server, scope, "current-thread")["in_flight_status"] == "idle"
    with pending_ready_change(path, row):
        result = client_inflight_projection(server, scope, "current-thread")
        assert result["in_flight_status"] == "unknown" and not result["active_request_id"]
    write_json_file_atomic(path, row)
    result = client_inflight_projection(server, scope, "current-thread")
    assert (result["in_flight_status"], result["active_request_id"]) == ("pending", "new-pending")


def test_repeated_queue_moves_do_not_prove_an_indexed_name_absent(owner_spool, monkeypatch):
    server, scope, owner = owner_spool
    pending = server.paths.inbox / "moving.json"
    processing = server.paths.processing / pending.name
    write_json_file_atomic(pending, _request(scope, pending.stem, "pending", owner=owner))
    _rebuild(server.paths.inbox)

    real_read = projection.read_bytes_beneath
    seen = []

    def read_during_moves(folder, parts, **kwargs):
        if parts == (pending.name,):
            seen.append(folder)
            if len(seen) == 2:
                pending.rename(processing)
            elif len(seen) == 3:
                processing.rename(pending)
        return real_read(folder, parts, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(projection, "read_bytes_beneath", read_during_moves)
        result = client_inflight_projection(server, scope, "current-thread")
    assert seen == [processing.parent, pending.parent, processing.parent]
    assert result["in_flight_status"] == "unknown" and not result["active_request_id"]
    assert client_inflight_projection(server, scope, "current-thread")["in_flight_status"] == "pending"


def test_unreadable_members_prevent_idle_without_hiding_verified_owner(owner_spool):
    server, scope, owner = owner_spool
    malformed = server.paths.processing / "unknown-owner.json"
    malformed.write_text("{ invalid JSON", encoding="utf-8")
    corrupt_binding = _request(scope, "corrupt-owner-binding", "processing")
    corrupt_binding[REQUEST_OWNER_KEY] = {"owner_id": "missing-provider-and-kind"}
    _write_old_request(server.paths.processing, corrupt_binding)
    _rebuild(server.paths.inbox)

    assert client_inflight_projection(server, scope, "current-thread")["in_flight_status"] == "unknown"
    malformed.unlink()
    assert client_inflight_projection(server, scope, "current-thread")["in_flight_status"] == "unknown"
    row = _request(scope, "verified", "processing", owner=owner)
    write_json_file_atomic(server.paths.processing / "verified.json", row)
    for file_limit in (1, 512):
        result = client_inflight_projection(server, scope, "current-thread", max_request_files=file_limit)
        assert (result["in_flight_status"], result["active_request_id"]) == ("processing", "verified")
    assert client_inflight_index(server, scope, {"binding": (scope, "current-thread")}, max_request_files=1) == ({
        "binding": {"status": "running", "active_request_id": "verified", "active_run_id": ""},
    }, "partial")
