"""归档后 HTTP 工具审批只按原通道、原请求和已消费回执重放。"""

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.tool_approval import ToolApprovalDecision
from agent_py_agent.agent.conversation.agent_control import AgentControlError
from agent_py_agent.agent.gateway_parts.control_service import resolve_gateway_scope_owner
from agent_py_agent.agent.gateway_parts.http_handlers import _resolve_foreground_tool_permission
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.permission_bridge import (
    gateway_permission_decision_path,
    wait_for_gateway_permission_decision,
    write_gateway_permission_decision,
)
from agent_py_agent.agent.gateway_parts.recovery import _terminal_gateway_request_payload
from agent_py_agent.agent.gateway_parts.request_owner_binding import bind_request_owner
from agent_py_agent.agent.gateway_parts.runtime_file_retention import _publish
from agent_py_agent.agent.gateway_parts.stream_writer import write_chunk_event
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests import test_consolidated_c7_g2 as loopback
from agent_py_agent.tests.test_admin_identity_gateway import (
    _agent,
    _permission,
    _processing_request,
    _scope,
)

loopback_gateway = loopback.gateway


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
def test_terminal_http_permission_requires_exact_original_and_consumed_receipt(tmp_path, monkeypatch, channel, packed):
    agent = _agent(tmp_path)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    scope = _scope(channel=channel)
    server = SimpleNamespace(agent=agent, paths=paths)
    owner = OwnerIdentity.local_main() if channel == "chat" else OwnerIdentity.provider_user("feishu", scope.user_id)
    assert resolve_gateway_scope_owner(agent, scope) == owner

    request_id = "req-http-archive"
    processing = _processing_request(paths, request_id)
    payload = json.loads(processing.read_bytes())
    payload["metadata"]["channel"] = channel
    payload["conversation"]["channel"] = channel
    payload = bind_request_owner(agent, payload)
    processing.write_text(json.dumps(payload), encoding="utf-8")
    request = _permission(request_id, command="pwd")
    selected = ToolApprovalDecision(request.permission_id, "approved")
    body = {"request": request.to_dict(), "decision": selected.to_dict(), "run_id": request.binding["run_id"]}
    chunk = gateway_chunk_path(paths, request_id)
    write_chunk_event(chunk, {"kind": "permission_requested", "permission": request.to_dict()})
    assert _resolve_foreground_tool_permission(server, scope, body)["decision"] == "approved"
    assert wait_for_gateway_permission_decision(chunk, request) == selected
    receipt = gateway_permission_decision_path(chunk, request)
    original = receipt.read_bytes()
    assert json.loads(original)["state"] == "consumed"

    unconsumed = _permission(request_id, call_id="call-unconsumed", command="pwd")
    unused_choice = ToolApprovalDecision(unconsumed.permission_id, "denied")
    write_chunk_event(chunk, {"kind": "permission_requested", "permission": unconsumed.to_dict()})
    unused_receipt = write_gateway_permission_decision(chunk, unconsumed, unused_choice)
    unused_bytes = unused_receipt.read_bytes()
    missing = _permission(request_id, call_id="call-no-receipt", command="pwd")
    write_chunk_event(chunk, {"kind": "permission_requested", "permission": missing.to_dict()})
    missing_receipt = gateway_permission_decision_path(chunk, missing)

    terminal = _terminal_gateway_request_payload(
        request_id, payload, {"id": request_id, "ok": True, "status": "done"},
    )
    paths.done.mkdir(parents=True)
    paths.terminal.mkdir(parents=True)
    terminal_path = paths.terminal / processing.name
    terminal_path.write_text(json.dumps(terminal), encoding="utf-8")
    processing.unlink()
    archived_chunk = chunk.rename(paths.done / chunk.name)
    if packed:
        _publish(paths, [
            (path.parent.relative_to(paths.root).as_posix(), path.name, path.read_bytes(), path.stat().st_mtime_ns)
            for path in (terminal_path, archived_chunk)
        ], legacy=False, now=time.time(), period="day", max_bytes=0)
        terminal_path.unlink()
        archived_chunk.unlink()

    assert _resolve_foreground_tool_permission(server, scope, body) == {
        "ok": True, "run_id": request.binding["run_id"],
        "permission_id": request.permission_id, "decision": "approved",
    }
    opposite = replace(selected, decision="denied")
    with pytest.raises(AgentControlError) as conflict:
        _resolve_foreground_tool_permission(server, scope, {**body, "decision": opposite.to_dict()})
    assert (conflict.value.status, conflict.value.error_code) == (409, "APPROVAL_DECISION_CONFLICT")

    for caller, submitted in (
        (replace(scope, conversation_id="foreign"), body),
        (replace(scope, user_id="ou_foreign"), body),
        (replace(scope, resolved_owner=OwnerIdentity.provider_user("feishu", "ou_foreign")), body),
        (scope, {**body, "request": replace(request, description="篡改原审批").to_dict()}),
        (scope, {**body, "run_id": "run-foreign"}),
        (scope, {**body, "decision": unused_choice.to_dict()}),
        (scope, {**body, "request": unconsumed.to_dict(), "decision": unused_choice.to_dict()}),
        (scope, {**body, "request": missing.to_dict(),
                 "decision": ToolApprovalDecision(missing.permission_id, "approved").to_dict()}),
    ):
        with pytest.raises(AgentControlError) as refusal:
            _resolve_foreground_tool_permission(server, caller, submitted)
        assert (refusal.value.status, refusal.value.error_code) == (409, "AGENT_APPROVAL_MISMATCH")
    assert receipt.read_bytes() == original
    assert unused_receipt.read_bytes() == unused_bytes
    assert not missing_receipt.exists()
    assert not missing_receipt.with_suffix(".json.lock").exists()

    recorded = json.loads(original)
    monkeypatch.setattr(time, "time", lambda: recorded["expires_at"])
    with pytest.raises(AgentControlError) as expired:
        _resolve_foreground_tool_permission(server, scope, body)
    assert (expired.value.status, expired.value.error_code) == (409, "AGENT_APPROVAL_MISMATCH")
    assert receipt.read_bytes() == original


def test_archived_foreground_decision_replays_through_authenticated_http(loopback_gateway):
    observer = loopback.client(loopback_gateway)
    with loopback.waiting_approval(loopback_gateway) as waiting:
        endpoint = "/client/agent-permission"
        body = loopback.approval_body(waiting)
        status, accepted = observer.request_json("POST", endpoint, body)
        assert status == 200, accepted
        assert waiting.finished.wait(5) and waiting.result["decision"] == "approved"
    receipt = gateway_permission_decision_path(waiting.record.chunk, waiting.request)
    original = receipt.read_bytes()
    loopback.finish(loopback_gateway, waiting.record)
    assert not waiting.record.path.exists()
    assert observer.request_json("POST", endpoint, body) == (200, accepted)
    status, conflict = observer.request_json("POST", endpoint, loopback.approval_body(waiting, decision="denied"))
    assert (status, conflict["error_code"]) == (409, "APPROVAL_DECISION_CONFLICT")
    assert observer.request_json("POST", endpoint, {**body, "conversation_id": "another-session"})[0] == 409
    assert receipt.read_bytes() == original
