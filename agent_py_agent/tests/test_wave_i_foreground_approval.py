"""Gateway 前台审批首决与跨入口回执的合同回归。"""

import json
import subprocess
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    ToolApprovalWaitOptions,
    approval_deadline,
)
from agent_py_agent.agent.conversation.agent_control import AgentControlError
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts import admin_control_service, permission_bridge
from agent_py_agent.agent.gateway_parts.command_stream_protocol import command_approval_path
from agent_py_agent.agent.gateway_parts.control_service import resolve_gateway_scope_owner
from agent_py_agent.agent.gateway_parts.http_handlers import _resolve_foreground_tool_permission
from agent_py_agent.agent.gateway_parts.paths import (
    claimed_request_chunk_path,
    gateway_paths_from_root,
)
from agent_py_agent.agent.gateway_parts.standalone_inventory import _gateway_sources
from agent_py_agent.agent.gateway_parts.stream_writer import write_chunk_event
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_admin_identity_gateway import (
    _agent,
    _permission,
    _processing_request,
    _scope,
)


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("portable_sweep", [False, True], ids=["native", "portable"])
def test_stale_slash_candidate_loses_to_original_approval_and_cannot_replace_receipt(
    tmp_path, monkeypatch, channel, portable_sweep,
):
    agent = _agent(tmp_path)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request_id = "req-first-decision"
    record = _processing_request(paths, request_id)
    admin_scope = _scope()
    if channel == "chat":
        bind_admin_channel_identity(agent.home_paths.root, "feishu", admin_scope.user_id)
        approval_scope = _scope(channel=channel, user="local-agent", conversation="session-local")
        original = json.loads(record.read_text())
        original["user_id"] = approval_scope.user_id
        original["metadata"] = {"user_id": approval_scope.user_id, "channel": channel}
        original["conversation"] = {
            "channel": channel,
            "channel_conversation_id": approval_scope.conversation_id,
            "channel_user_id": approval_scope.user_id,
            "canonical_user_id": approval_scope.user_id,
        }
        record.write_text(json.dumps(original))
    else:
        approval_scope = admin_scope
    owner = resolve_gateway_scope_owner(agent, approval_scope)
    if channel == "chat":
        assert owner == OwnerIdentity.local_main()
    else:
        assert owner.provider == "feishu" and owner.owner_id == approval_scope.user_id

    request = _permission(request_id, command="pwd")
    chunk = claimed_request_chunk_path(record, request_id)
    write_chunk_event(chunk, {"kind": "permission_requested", "permission": request.to_dict()})

    delayed = threading.Event()
    release = threading.Event()
    write = permission_bridge.write_gateway_permission_decision

    def delayed_slash_write(chunk_path, original_request, decision):
        delayed.set()
        assert release.wait(timeout=5)
        return write(chunk_path, original_request, decision)

    monkeypatch.setattr(admin_control_service, "write_gateway_permission_decision", delayed_slash_write)
    command = parse_conversation_control("/deny", reject_unknown_slash=True)
    approved = ToolApprovalDecision(request.permission_id, "approved", feedback="原决定")
    target = permission_bridge.gateway_permission_decision_path(chunk, request)
    server = SimpleNamespace(agent=agent, paths=paths)
    body = {"request": request.to_dict(), "decision": approved.to_dict(), "run_id": request.binding["run_id"]}

    with ThreadPoolExecutor(max_workers=1) as worker:
        denied = worker.submit(
            admin_control_service.execute_admin_channel_control, agent, paths, command, admin_scope,
            approval_scope=approval_scope if channel == "chat" else None,
        )
        try:
            assert delayed.wait(timeout=5), "管理入口必须先取得同一审批"
            if channel == "chat":
                assert write(chunk, request, approved) == target
            else:
                assert _resolve_foreground_tool_permission(server, approval_scope, body)["decision"] == "approved"
            assert permission_bridge.wait_for_gateway_permission_decision(chunk, request) == approved
            write_chunk_event(chunk, {"kind": "permission_resolved", **approved.to_dict()})
        finally:
            release.set()
        conflict = denied.result(timeout=5)

    assert (conflict.ok, conflict.error_code) == (False, "APPROVAL_DECISION_CONFLICT")
    receipt = target.read_bytes()
    assert json.loads(receipt)["state"] == "consumed"
    replay = replace(approved, feedback="后到的说明")
    assert write(chunk, request, replay) == target
    body["decision"] = replay.to_dict()
    assert _resolve_foreground_tool_permission(server, approval_scope, body)["decision"] == "approved"
    body["decision"] = ToolApprovalDecision(request.permission_id, "denied").to_dict()
    with pytest.raises(AgentControlError) as opposite:
        _resolve_foreground_tool_permission(server, approval_scope, body)
    assert (opposite.value.status, opposite.value.error_code) == (409, "APPROVAL_DECISION_CONFLICT")
    assert _resolve_foreground_tool_permission(server, replace(approval_scope, conversation_id="foreign"), body) is None
    assert target.read_bytes() == receipt

    deadline = approval_deadline(request)
    monkeypatch.setattr(permission_bridge.time, "time", lambda: deadline)
    if portable_sweep:
        monkeypatch.setattr(permission_bridge, "_supports_dir_fd", lambda: False)
        monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    next_request = replace(_permission("req-next-approval"), expires_at=deadline + 60)
    next_decision = ToolApprovalDecision(next_request.permission_id, "denied")
    write(chunk, next_request, next_decision)
    assert not target.exists()
    assert not target.with_suffix(".json.lock").exists()
    assert not target.parent.exists()
    with pytest.raises(ValueError, match="expired"):
        write(chunk, request, approved)
    assert not target.parent.exists()


def test_explicit_first_decision_wins_while_current_mode_is_being_read(tmp_path):
    chunk = tmp_path / "request.chunks.jsonl"
    request = _permission("req-mode-decision", command="pwd")
    entered = threading.Event()
    release = threading.Event()
    denied = ToolApprovalDecision(request.permission_id, "denied")

    def provider(original):
        entered.set()
        assert release.wait(timeout=5)
        return ToolApprovalDecision(original.permission_id, "approved")

    with ThreadPoolExecutor(max_workers=1) as worker:
        waiting = worker.submit(
            permission_bridge.wait_for_gateway_permission_decision, chunk, request,
            options=ToolApprovalWaitOptions(mode_decision_provider=provider),
        )
        try:
            assert entered.wait(timeout=5)
            permission_bridge.write_gateway_permission_decision(chunk, request, denied)
        finally:
            release.set()
        assert waiting.result(timeout=5) == denied

    receipt = permission_bridge.gateway_permission_decision_path(chunk, request)
    assert json.loads(receipt.read_text())["state"] == "consumed"


def test_legacy_approval_expires_only_with_exact_request_proof(tmp_path, monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(permission_bridge.time, "time", lambda: now)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request = replace(_permission("req-legacy"), requested_at=now, expires_at=now + 60)
    chunk = claimed_request_chunk_path(paths.processing / "req-legacy.json", request.request_id)
    decision = ToolApprovalDecision(request.permission_id, "approved", decided_at=now)
    target = permission_bridge.write_gateway_permission_decision(chunk, request, decision)
    assert permission_bridge.wait_for_gateway_permission_decision(chunk, request) == decision
    legacy = json.loads(target.read_text())
    legacy.pop("expires_at")
    target.write_text(json.dumps(legacy))

    next_request = replace(_permission("req-next-approval"), requested_at=now, expires_at=now + 120)
    next_decision = ToolApprovalDecision(next_request.permission_id, "denied", decided_at=now)
    now = request.expires_at
    permission_bridge.write_gateway_permission_decision(chunk, next_request, next_decision)
    assert target.is_file()

    archived = paths.done / chunk.name
    wrong_request = replace(request, binding={**request.binding, "args_hash": "other"})
    first_event = json.dumps({"kind": "permission_requested", "permission": wrong_request.to_dict()}, ensure_ascii=False) + "\n"
    archived.write_text(first_event, encoding="utf-8")
    permission_bridge.write_gateway_permission_decision(chunk, next_request, next_decision)
    assert target.is_file()
    second_event = json.dumps({"kind": "permission_requested", "permission": request.to_dict()}, ensure_ascii=False) + "\n"
    archived.write_text(first_event + second_event, encoding="utf-8")
    permission_bridge.write_gateway_permission_decision(chunk, next_request, next_decision)
    assert not target.parent.exists()


def test_approval_sweep_pages_progress_with_small_budget_and_resume_after_restart(tmp_path, monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(permission_bridge.time, "time", lambda: now)
    monkeypatch.setattr(permission_bridge, "_APPROVAL_SWEEP_MAX_ENTRIES", 2)
    chunk = tmp_path / "request.chunks.jsonl"
    request = replace(_permission("req-cursor"), requested_at=now, expires_at=now + 60)
    old_receipts = []
    for index in range(5):
        old_request = replace(request, permission_id=f"approval:old-{index}")
        decision = ToolApprovalDecision(old_request.permission_id, "approved", decided_at=now)
        old_receipts.append(permission_bridge.write_gateway_permission_decision(chunk, old_request, decision))
        assert permission_bridge.wait_for_gateway_permission_decision(chunk, old_request) == decision
    active = replace(request, permission_id="approval:active", expires_at=now + 600)
    active_decision = ToolApprovalDecision(active.permission_id, "denied", decided_at=now)
    active_target = permission_bridge.write_gateway_permission_decision(chunk, active, active_decision)
    original = active_target.read_bytes()
    assert all(target.is_file() for target in old_receipts)

    now = request.expires_at
    monkeypatch.setattr(permission_bridge, "_SWEEP_CURSORS", OrderedDict())
    permission_bridge.write_gateway_permission_decision(chunk, active, active_decision)
    assert any(target.is_file() for target in old_receipts)
    for _ in range(16):
        permission_bridge.write_gateway_permission_decision(chunk, active, active_decision)
    assert active_target.read_bytes() == original
    assert all(not target.exists() and not target.with_suffix(".json.lock").exists() for target in old_receipts)


def test_later_foreground_operation_sweeps_old_command_and_stop_inventory(tmp_path, monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(permission_bridge.time, "time", lambda: now)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request = replace(_permission("command-before-restart"), requested_at=now, expires_at=now + 60)
    command_chunk = command_approval_path(paths, OwnerIdentity.local_main(), request.request_id)
    decision = ToolApprovalDecision(request.permission_id, "approved", decided_at=now)
    target = permission_bridge.write_gateway_permission_decision(command_chunk, request, decision)
    command_dir = command_chunk.parent
    assert permission_bridge.wait_for_gateway_permission_decision(command_chunk, request) == decision
    inventory = {}
    _gateway_sources(paths, {}, inventory)
    inventory_key = target.relative_to(paths.root).as_posix()
    assert inventory_key in inventory

    now = request.expires_at
    monkeypatch.setattr(permission_bridge, "_SWEEP_CURSORS", OrderedDict())
    next_request = replace(_permission("req-next-foreground"), requested_at=now, expires_at=now + 60)
    next_chunk = claimed_request_chunk_path(paths.processing / "req-next-foreground.json", next_request.request_id)
    next_decision = ToolApprovalDecision(next_request.permission_id, "denied", decided_at=now)
    permission_bridge.write_gateway_permission_decision(next_chunk, next_request, next_decision)
    assert permission_bridge.wait_for_gateway_permission_decision(next_chunk, next_request) == next_decision
    assert not command_dir.exists()

    inventory = {}
    _gateway_sources(paths, {}, inventory)
    assert inventory_key not in inventory


def test_approval_sweep_leaves_original_transition_held_by_other_process(tmp_path, monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(permission_bridge.time, "time", lambda: now)
    chunk = tmp_path / "request.chunks.jsonl"
    request = replace(_permission("req-locked-approval"), requested_at=now, expires_at=now + 60)
    decision = ToolApprovalDecision(request.permission_id, "approved", decided_at=now)
    target = permission_bridge.write_gateway_permission_decision(chunk, request, decision)
    assert permission_bridge.wait_for_gateway_permission_decision(chunk, request) == decision
    lock = target.with_suffix(".json.lock")
    held_inode = lock.stat().st_ino
    holder = """
import sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts.io import locked_file_transition
with locked_file_transition(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", holder, str(target)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child, ThreadPoolExecutor(max_workers=1) as handshake:
        try:
            assert handshake.submit(child.stdout.readline).result(timeout=5).strip() == "locked"
            now = request.expires_at
            next_request = replace(_permission("req-unrelated-approval"), requested_at=now, expires_at=now + 60)
            next_decision = ToolApprovalDecision(next_request.permission_id, "denied", decided_at=now)
            permission_bridge.write_gateway_permission_decision(chunk, next_request, next_decision)
            assert target.is_file() and lock.stat().st_ino == held_inode
        finally:
            with suppress(BrokenPipeError):
                child.stdin.write("\n")
                child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                raise
        assert child.returncode == 0, child.stderr.read()

    permission_bridge.write_gateway_permission_decision(chunk, next_request, next_decision)
    assert not target.parent.exists()
