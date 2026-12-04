"""覆盖两种渠道的 HTTP 错误回执和 MCP 子进程清理重试。"""

import json
import sys
import threading
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.gateway_parts import http_handlers, http_service
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.io import (
    GatewayHTTPEffectReference,
    bind_gateway_http_effect_reference,
)
from agent_py_agent.agent.plugin_activation_ref import PluginActivationRef
from agent_py_agent.agent.tooling import mcp_client
from agent_py_agent.agent.tooling.background_process_launch import BackgroundLaunchError
from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig, MCPStdioClient
from agent_py_agent.agent.tooling.process_session_cleanup import ProcessSessionCleanup
from agent_py_agent.agent.tooling.process_session_records import ACTIVATION_PROCESS_SESSION_SCHEMA
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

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


def _post(gateway, owner, path, *, declared_length, body=None):
    channel, user_id = owner
    client = HTTPConnection(*gateway, timeout=3)
    try:
        client.request("POST", path, body=body, headers={
            "Content-Length": declared_length,
            "Content-Type": "application/json",
            "X-Gateway-Token": "rc-v4-test",
            "X-Channel": channel,
            "X-User-Id": user_id,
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
    status, connection, payload = _post(gateway, owner, path, declared_length=length)
    assert (status, connection) == (expected_status, "close")
    assert payload["ok"] is False
    assert payload["error_code"] == code
    assert payload["effect_outcome"] == "not_started"
    assert payload["error"] and payload["next_action"]
    if expected_status == 413:
        assert payload["limit"] == _BODY_LIMIT


@pytest.mark.parametrize("effect_started", [False, True], ids=["before-effect", "after-effect"])
def test_control_persistence_error_reports_effect(gateway, owner, monkeypatch, effect_started):
    calls = []

    def fail_persistence(agent, paths, command, scope, *, command_text):
        calls.append((scope.channel, scope.user_id, scope.conversation_id, scope.metadata["message_id"]))
        bind_gateway_http_effect_reference(GatewayHTTPEffectReference(
            "control", _OPERATION_ID, "control_store" if effect_started else "",
        ))
        raise OSError("private storage failure")

    monkeypatch.setattr(http_handlers, "execute_gateway_control_operation", fail_persistence)
    body = json.dumps({
        "command": "/verbose on",
        "conversation_id": "rc-v4-chat",
        "metadata": {"message_id": "rc-v4-message"},
    }).encode()
    status, _, payload = _post(gateway, owner, "/control", declared_length=str(len(body)), body=body)
    assert calls == [(*owner, "rc-v4-chat", "rc-v4-message")]
    assert status == 503
    assert payload["error_code"] == "OSError"
    assert payload["effect_outcome"] == ("unknown" if effect_started else "not_started")
    assert payload["operation_id"] == _OPERATION_ID
    status_path = f"/control-status/{_OPERATION_ID}"
    assert payload["status_path"] == status_path
    if effect_started:
        assert "GET" in payload["next_action"] and "status_path" in payload["next_action"]
    else:
        assert "同一消息身份" in payload["next_action"]
    assert "private storage failure" not in json.dumps(payload)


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
