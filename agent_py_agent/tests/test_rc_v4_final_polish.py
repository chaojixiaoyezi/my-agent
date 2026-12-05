"""覆盖两种渠道的 HTTP 错误回执和 MCP 子进程清理重试。"""

import json
import sys
import threading
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts import http_handlers, http_service
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.io import (
    GatewayHTTPEffectReference,
    _mark_gateway_request_started,
    bind_gateway_http_effect_reference,
)
from agent_py_agent.agent.plugin_activation_ref import PluginActivationRef
from agent_py_agent.agent.tooling import mcp_client
from agent_py_agent.agent.tooling.background_process_launch import BackgroundLaunchError
from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig, MCPStdioClient
from agent_py_agent.agent.tooling.process_session_cleanup import ProcessSessionCleanup
from agent_py_agent.agent.tooling.process_session_records import ACTIVATION_PROCESS_SESSION_SCHEMA
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli.chat_parts.control_runtime import (
    ChatControlExecution,
    ChatControlState,
    execute_chat_control,
    request_gateway_control_status,
)
from agent_py_agent.cli.chat_parts.tui_control_delivery import (
    TuiControlOperationEntry,
    TuiControlOperationReconciler,
)

_BODY_LIMIT = 256
_OPERATION_ID = "rc-v4-control"


@pytest.fixture(params=[("local", "main"), ("feishu", "ou_rc_v4")], ids=["local-main", "feishu-owner"])
def owner(request):
    return request.param


@pytest.fixture
def gateway(monkeypatch):
    config = SimpleNamespace(gateway_http_max_request_workers=1, gateway_inbox_owner_pending_max_bytes=_BODY_LIMIT)
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token="rc-v4-test")
    service = SimpleNamespace(agent=SimpleNamespace(config=config), auth_middleware=auth, paths=None)
    monkeypatch.setattr(http_service, "_server_instance", service)
    with GatewayBoundedHTTPServer(("127.0.0.1", 0), http_service.GatewayHTTPHandler, config=config) as listener:
        service.port = listener.server_address[1]
        thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield listener.server_address
        finally:
            listener.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


def _request(gateway, owner, method, path, *, headers=None, body=None):
    channel, user_id = owner
    client = HTTPConnection(*gateway, timeout=3)
    try:
        client.request(method, path, body=body, headers={
            "X-Gateway-Token": "rc-v4-test",
            "X-Channel": channel,
            "X-User-Id": user_id,
            **(headers or {}),
        })
        with client.getresponse() as response:
            return response.status, response.getheader("Connection"), json.loads(response.read())
    finally:
        client.close()


@pytest.mark.parametrize("path", ["/client/display-page", "/client/models"])
@pytest.mark.parametrize(("length", "expected_status", "code"), [
    ("invalid", 400, "INVALID_CONTENT_LENGTH"),
    (str(_BODY_LIMIT + 1), 413, "GATEWAY_REQUEST_BODY_TOO_LARGE"),
])
def test_body_rejection_survives_route_error_handler(gateway, owner, path, length, expected_status, code):
    status, connection, payload = _request(
        gateway, owner, "POST", path,
        headers={"Content-Length": length, "Content-Type": "application/json"},
    )
    assert (status, connection) == (expected_status, "close")
    assert payload["ok"] is False
    assert payload["error_code"] == code
    assert payload["effect_outcome"] == "not_started"
    assert payload["error"] and payload["next_action"]
    if expected_status == 413:
        assert payload["limit"] == _BODY_LIMIT


@pytest.mark.parametrize("stage", ["before-effect", "started-unreconcilable", "after-executing-durable"])
def test_control_persistence_error_reports_effect(gateway, owner, tmp_path, monkeypatch, stage):
    durable = stage == "after-executing-durable"
    session_id = "rc-v4-chat"
    message_id = "rc-v4-message"
    status_path = f"/control-status/{_OPERATION_ID}"
    command_text = "/compact"
    command = parse_conversation_control(command_text)
    assert command is not None and command.valid
    scoped_posts = []
    requests = []
    post_responses = []
    retry_notifications = []
    executing_receipt = None

    def fail_persistence(agent, paths, command, scope, *, command_text):
        nonlocal executing_receipt
        scoped_posts.append((scope.channel, scope.user_id, scope.conversation_id, scope.metadata["message_id"]))
        if stage == "started-unreconcilable":
            _mark_gateway_request_started()
        if durable:
            executing_receipt = SimpleNamespace(
                operation_id=_OPERATION_ID, state="executing", command_kind=command.kind,
                user_id=scope.user_id, channel=scope.channel, conversation_id=scope.conversation_id,
                channel_chat_type="", channel_chat_id="", submission_refusal=None, result={}, expected_turn_id="",
            )
        bind_gateway_http_effect_reference(GatewayHTTPEffectReference(
            "control", _OPERATION_ID, "gateway_control_status_reconcile" if durable else "",
        ))
        raise OSError("private storage failure")

    monkeypatch.setattr(http_handlers, "execute_gateway_control_operation", fail_persistence)
    monkeypatch.setattr(http_handlers, "read_gateway_control_operation", lambda _paths, _id: executing_receipt)
    monkeypatch.setattr(http_handlers, "reconcile_gateway_control_operation", lambda _agent, _paths, _id: executing_receipt)

    def post_json(path, payload, *, timeout):
        requests.append(("POST", path, payload["metadata"]["message_id"]))
        body = json.dumps(payload).encode()
        status, _, result = _request(
            gateway, owner, "POST", path, body=body, headers={"Content-Type": "application/json"},
        )
        post_responses.append((status, result))
        return status, result

    def get_json(path, *, timeout, conversation_id):
        requests.append(("GET", path, conversation_id))
        status, _, result = _request(
            gateway, owner, "GET", path, headers={"X-Conversation-Id": conversation_id},
        )
        return status, result

    client = SimpleNamespace(config=SimpleNamespace(gateway_port=gateway[1]),
                             post_gateway_json=post_json, get_gateway_json=get_json)
    execution = ChatControlExecution(client, True, ChatControlState(False, 0, "", 0.0, session_id))

    stop_event = threading.Event()
    stop_event.set()

    def reopen_outbox():
        return TuiControlOperationReconciler(
            path=tmp_path / "control-outbox.json",
            submit=lambda row: execute_chat_control(execution, command, message_id=row.message_id),
            status=lambda operation_id: request_gateway_control_status(execution, operation_id),
            on_restore=lambda _row: None,
            on_complete=lambda _row, _result: None,
            on_terminal_unknown=lambda _row, _result: None,
            on_conflict=lambda _row: None,
            on_error=retry_notifications.append,
            stop_event=stop_event,
            initial_delay=0.05,
            maximum_delay=0.05,
        )

    outbox = reopen_outbox()
    entry = TuiControlOperationEntry(message_id, command_text, command.kind)
    outbox.enqueue(entry)
    outbox._reconcile_one(outbox._read_entries()[message_id])

    restarted = reopen_outbox()
    stored = restarted._read_entries()[message_id]
    restarted._reconcile_one(stored)
    post = ("POST", "/control", message_id)
    assert requests == [post, ("GET", status_path, session_id) if durable else post]
    assert scoped_posts == [(*owner, session_id, message_id)] * (1 if durable else 2)
    assert stored.operation_id == (_OPERATION_ID if durable else "")
    assert stored.attempts == 1
    assert len(retry_notifications) == 1 and isinstance(retry_notifications[0], RuntimeError)

    status, payload = post_responses[0]
    assert status == 503
    assert payload["error_code"] == "OSError"
    assert payload["effect_outcome"] == ("not_started" if stage == "before-effect" else "unknown")
    assert "private storage failure" not in json.dumps(payload)
    next_action = payload["next_action"]
    if durable:
        assert payload["operation_id"] == _OPERATION_ID
        assert payload["status_path"] == status_path
        assert "GET" in next_action and "status_path" in next_action
    else:
        assert "operation_id" not in payload
        assert "status_path" not in payload
        if stage == "before-effect":
            assert "同一消息身份" in next_action
        else:
            assert "核对原控制操作" in next_action and "status_path" not in next_action


@pytest.mark.parametrize("exit_stage", ["before-cleanup", "during-cleanup", "still-running"])
def test_mcp_rechecks_subprocess_before_accepting_cleanup(tmp_path, monkeypatch, owner, exit_stage):
    channel, user_id = owner
    identity = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user(channel, user_id)
    owner_home = ensure_owner_home(tmp_path / "home", identity)
    activation = PluginActivationRef.from_owner(owner_home, "rc-v4-plugin", "a" * 64)
    client = MCPStdioClient(MCPServerConfig(name="rc-v4-plugin", command=sys.executable), activation=activation)
    record = {"schema": ACTIVATION_PROCESS_SESSION_SCHEMA, "session_id": "bg-rc-v4"}
    cleanup_observed = []
    authority_missing = exit_stage == "before-cleanup"
    cleaned = ProcessSessionCleanup(record, not authority_missing, authority_missing=authority_missing)
    cleanup_error = None
    if authority_missing:
        # 清理记录已被消费，重试只持有上次未核销的确切进程身份。
        prior = {"pid": 27001, "birth_token": "rc-v4-exact-child"}
        cleanup_error = {"termination_receipts": [{"unresolved_instances": [prior]}]}
        monkeypatch.setattr(mcp_client, "_process_instance_terminated",
                            lambda pid, birth: (pid, birth) == (prior["pid"], prior["birth_token"]))

    def poll():
        if authority_missing or (exit_stage == "during-cleanup" and cleanup_observed):
            process.returncode = 0
        return process.returncode

    def stop_session(store, selected, *, host_process):
        assert selected is record
        assert host_process is process
        cleanup_observed.append(True)
        return cleaned

    process = SimpleNamespace(returncode=None, poll=poll)
    failure = BackgroundLaunchError(OSError(), record, False, cleanup_error, process=process)
    client._launch_failure = failure
    monkeypatch.setattr(mcp_client, "stop_process_session", stop_session)

    receipt = client.stop()

    assert cleanup_observed == [True]
    if exit_stage == "during-cleanup":
        assert receipt is cleaned and client._launch_failure is None
    else:
        assert not receipt.confirmed and receipt.authority_missing is authority_missing
        assert client._launch_failure is failure
