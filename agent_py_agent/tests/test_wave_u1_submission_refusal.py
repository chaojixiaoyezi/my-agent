from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.conversation.control_commands import (
    ConversationControlResult,
    parse_conversation_control,
)
from agent_py_agent.agent.gateway_parts import http_handlers, http_service
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.cli.chat_parts.control_runtime import (
    ChatControlExecution,
    ChatControlState,
    execute_chat_control,
)
from agent_py_agent.cli.chat_parts.tui_control_delivery import (
    TuiControlOperationEntry,
    TuiControlOperationReconciler,
)


@pytest.fixture
def refusal_gateway(monkeypatch):
    config = SimpleNamespace(gateway_http_max_request_workers=1, gateway_inbox_owner_pending_max_bytes=4096)
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token="u1-test")
    service = SimpleNamespace(
        agent=SimpleNamespace(config=config),
        auth_middleware=auth,
        paths=None,
    )
    monkeypatch.setattr(http_service, "_server_instance", service)
    with GatewayBoundedHTTPServer(("127.0.0.1", 0), http_service.GatewayHTTPHandler, config=config) as listener:
        address = listener.server_address
        service.port = address[1]
        thread = threading.Thread(
            target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
        )
        thread.start()
        try:
            yield address, service
        finally:
            listener.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


def _post(address, payload):
    connection = HTTPConnection(*address, timeout=3)
    try:
        connection.request(
            "POST",
            "/control",
            body=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "X-Gateway-Token": "u1-test",
                "X-User-Id": "local-agent",
                "X-Channel": "chat",
                "X-Conversation-Id": "u1-session",
            },
        )
        with connection.getresponse() as response:
            return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_submission_refusal_http_projection_keeps_refusal_without_poll_identity(refusal_gateway, monkeypatch):
    address, service = refusal_gateway
    refusal = ConversationControlResult(
        "new", False, "当前会话仍在运行。", error_code="SESSION_BUSY",
    )
    receipt = SimpleNamespace(
        operation_id="gwctl-prepared-u1",
        state="prepared",
        command_kind="new",
        submission_refusal=refusal,
        result={},
        stop_manifest=None,
    )
    monkeypatch.setattr(http_handlers, "execute_gateway_control_operation", lambda *_args, **_kwargs: receipt)
    service.paths = SimpleNamespace()

    status, payload = _post(address, {
        "command": "/new",
        "user_id": "local-agent",
        "channel": "chat",
        "conversation_id": "u1-session",
        "metadata": {"message_id": "u1-message"},
    })

    assert status == 503
    assert payload["effect_outcome"] == "not_started"
    assert payload["retryable"] is True
    assert payload["error_code"] == "SESSION_BUSY"
    assert "operation_id" not in payload
    assert "status_path" not in payload


def test_tui_outbox_reopen_retries_same_message_after_submission_refusal(refusal_gateway, tmp_path, monkeypatch):
    address, service = refusal_gateway
    refusal = ConversationControlResult(
        "compact", False, "当前会话仍在运行。", error_code="SESSION_BUSY",
    )
    receipt = SimpleNamespace(
        operation_id="gwctl-prepared-u1",
        state="prepared",
        command_kind="compact",
        submission_refusal=refusal,
        result={},
        stop_manifest=None,
    )
    monkeypatch.setattr(http_handlers, "execute_gateway_control_operation", lambda *_args, **_kwargs: receipt)
    service.paths = SimpleNamespace()
    post_ids = []

    def post_gateway_json(path, payload, *, timeout):
        assert path == "/control"
        post_ids.append(payload["metadata"]["message_id"])
        return _post(address, payload)

    agent = SimpleNamespace(config=SimpleNamespace(gateway_port=address[1]), post_gateway_json=post_gateway_json)
    execution = ChatControlExecution(agent, True, ChatControlState(False, 0, "", 0.0, "u1-session"))
    requests = []
    errors = []
    stop = threading.Event()
    stop.set()

    def status(operation_id):
        requests.append(("GET", operation_id))
        pytest.fail("a submission refusal must not switch the outbox to read-only polling")

    def make_reconciler():
        return TuiControlOperationReconciler(
            path=tmp_path / "control-outbox.json",
            submit=lambda row: execute_chat_control(execution, parse_conversation_control(row.command_text), message_id=row.message_id),
            status=status,
            on_restore=lambda _row: None,
            on_complete=lambda _row, _result: None,
            on_terminal_unknown=lambda _row, _result: None,
            on_conflict=lambda _row: None,
            on_error=errors.append,
            stop_event=stop,
            initial_delay=0.05,
            maximum_delay=0.05,
        )

    first = make_reconciler()
    first.enqueue(TuiControlOperationEntry("u1-message", "/compact", "compact"))
    first._reconcile_one(first._read_entries()["u1-message"])
    reopened = make_reconciler()
    row = reopened._read_entries()["u1-message"]
    assert row.operation_id == ""
    reopened._reconcile_one(row)

    assert post_ids == ["u1-message", "u1-message"]
    assert requests == []
    assert errors
    persisted = reopened._read_entries()["u1-message"]
    assert persisted.operation_id == ""
    assert persisted.attempts == 2
