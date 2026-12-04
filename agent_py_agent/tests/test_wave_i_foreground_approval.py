"""Gateway 前台审批首决与跨入口回执的合同回归。"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    ToolApprovalWaitOptions,
    approval_deadline,
)
from agent_py_agent.agent.conversation.agent_control import AgentControlError
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts import admin_control_service, permission_bridge
from agent_py_agent.agent.gateway_parts.control_service import resolve_gateway_scope_owner
from agent_py_agent.agent.gateway_parts.http_handlers import _resolve_foreground_tool_permission
from agent_py_agent.agent.gateway_parts.paths import (
    claimed_request_chunk_path,
    gateway_paths_from_root,
)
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
def test_stale_slash_candidate_loses_to_original_approval_and_cannot_replace_receipt(tmp_path, monkeypatch, channel):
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
    with pytest.raises(ValueError, match="expired"):
        write(chunk, request, approved)
    assert not target.exists()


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
