"""经回环 HTTP 验证 Gateway 请求体边界与错误回执。"""

import json
import threading
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_host_api
from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.gateway_parts import http_handlers, http_service
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.io import (
    GatewayHTTPEffectReference,
    bind_gateway_http_effect_reference,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

_DEFAULT_BODY_LIMIT = 16 * 1024 * 1024
_ROUTE_BODIES = {
    "/ask": {"goal": "/status"},
    "/control": {"command": "/status"},
    "/client/history": {"limit": 7},
    "/plugin-host/query": {"topics": ["gateway"]},
}


@pytest.fixture(params=[("local", "main"), ("feishu", "ou_wave_t1")], ids=["local-main", "feishu-user"])
def owner(request):
    return request.param


@pytest.fixture
def gateway(monkeypatch, owner):
    channel, user_id = owner
    config = SimpleNamespace(gateway_http_max_request_workers=1)
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token="wave-t1-test")
    service = SimpleNamespace(port=0, agent=SimpleNamespace(config=config), auth_middleware=auth)
    monkeypatch.setattr(http_service, "_server_instance", service)
    monkeypatch.setattr(plugin_host_api, "_GRANTS", {})
    with GatewayBoundedHTTPServer(("127.0.0.1", 0), http_service.GatewayHTTPHandler, config=config) as listener:
        service.port = listener.server_address[1]
        monkeypatch.setattr(plugin_host_api, "_BASE_URL", f"http://127.0.0.1:{service.port}")
        activation = SimpleNamespace(activation_id="wave-t1")
        identity = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user(channel, user_id)
        ref = SimpleNamespace(
            scope=activation,
            require=lambda: SimpleNamespace(activation=activation),
            owner=lambda: SimpleNamespace(identity=identity),
        )
        token = plugin_host_api.issue_host_api_env(ref, "wave-t1")[plugin_host_api.HOST_API_TOKEN_ENV]
        thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield listener.server_address, config, token
        finally:
            listener.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


def _post(gateway, owner, path, body=None):
    address, _, plugin_token = gateway
    channel, user_id = owner
    headers = {"X-Channel": channel, "X-User-Id": user_id, "X-Gateway-Token": "wave-t1-test"}
    if path == "/plugin-host/query":
        headers = {"X-Plugin-Host-Token": plugin_token}
    client = HTTPConnection(*address, timeout=3)
    try:
        client.putrequest("POST", path)
        for key, value in headers.items():
            client.putheader(key, value)
        if body is not None:
            client.putheader("Content-Type", "application/json")
            client.putheader("Content-Length", str(len(body)))
        client.endheaders(body)
        with client.getresponse() as response:
            return response.status, response.headers, json.loads(response.read())
    finally:
        client.close()


@pytest.fixture
def routed_responses(monkeypatch):
    def control(handler, server, body, command, command_text, user_id, channel, *, read_only, registered):
        assert registered is None
        handler._send_json(200, {"owner": [channel, user_id], "command": command_text})

    def history(agent, *, scope, max_turns, before_message_cursor):
        return SimpleNamespace(to_dict=lambda: {"owner": [scope.channel, scope.user_id], "limit": max_turns})

    monkeypatch.setattr(http_handlers, "_dispatch_parsed_conversation_control", control)
    monkeypatch.setattr(http_handlers, "read_gateway_client_history", history)


@pytest.mark.parametrize("path", _ROUTE_BODIES)
@pytest.mark.parametrize("limit", [None, 0, 256], ids=["default", "unlimited", "at-limit"])
def test_json_reaches_route(gateway, owner, routed_responses, path, limit):
    _, config, _ = gateway
    if limit is not None:
        config.gateway_inbox_owner_pending_max_bytes = limit
    body = json.dumps(_ROUTE_BODIES[path]).encode().ljust(256)
    status, _, payload = _post(gateway, owner, path, body)
    assert status == 200
    _assert_route_payload(gateway, owner, path, payload)


def _assert_route_payload(gateway, owner, path, payload):
    if path == "/plugin-host/query":
        assert payload["ok"] is True
        assert payload["gateway"]["port"] == gateway[0][1]
    elif path == "/client/history":
        assert payload == {"owner": list(owner), "limit": 7}
    else:
        assert payload == {"owner": list(owner), "command": "/status"}


@pytest.fixture
def observe_body_reads(monkeypatch):
    original = http_service.GatewayHTTPHandler._read_json

    def observe(lengths=None, *, body=b"{}"):
        reads = []

        def read_json(handler):
            if lengths is not None:
                del handler.headers["Content-Length"]
                for value in lengths:
                    handler.headers.add_header("Content-Length", value)

            def record_read(size=-1):
                reads.append(size)
                return body

            stream = handler.rfile
            handler.rfile = SimpleNamespace(read=record_read)
            try:
                return original(handler)
            finally:
                handler.rfile = stream

        monkeypatch.setattr(http_service.GatewayHTTPHandler, "_read_json", read_json)
        return reads

    return observe


@pytest.mark.parametrize("path", _ROUTE_BODIES)
@pytest.mark.parametrize(
    "lengths",
    [("-1",), ("+10",), ("1_000",), ("abc",), ("１２",), ("",), ("2", "2")],
    ids=["negative", "plus", "underscore", "letters", "non-ascii", "empty", "duplicate"],
)
def test_invalid_parsed_length_is_rejected_before_read(gateway, owner, observe_body_reads, path, lengths):
    reads = observe_body_reads(lengths)
    status, headers, payload = _post(gateway, owner, path, b"{}")
    assert reads == []
    assert status == 400
    assert headers["Connection"] == "close"
    assert payload["ok"] is False
    assert payload["error_code"] == "INVALID_CONTENT_LENGTH"
    assert payload["effect_outcome"] == "not_started"
    assert payload["error"]
    assert payload["next_action"]


@pytest.mark.parametrize("path", _ROUTE_BODIES)
@pytest.mark.parametrize("limit", [None, 256], ids=["default", "configured"])
def test_request_over_limit_is_rejected_before_read(gateway, owner, observe_body_reads, path, limit):
    _, config, _ = gateway
    if limit is None:
        limit = _DEFAULT_BODY_LIMIT
        reads = observe_body_reads((str(limit + 1),))
        body = b"{}"
    else:
        config.gateway_inbox_owner_pending_max_bytes = limit
        reads = observe_body_reads()
        body = json.dumps(_ROUTE_BODIES[path]).encode().ljust(limit + 1)
    status, headers, payload = _post(gateway, owner, path, body)
    assert reads == []
    assert status == 413
    assert headers["Connection"] == "close"
    assert payload["ok"] is False
    assert payload["error_code"] == "GATEWAY_REQUEST_BODY_TOO_LARGE"
    assert payload["effect_outcome"] == "not_started"
    assert payload["limit"] == limit
    assert payload["error"]
    assert payload["next_action"]


@pytest.mark.parametrize("path", _ROUTE_BODIES)
@pytest.mark.parametrize(
    ("limit", "declared"),
    [(None, _DEFAULT_BODY_LIMIT), (0, _DEFAULT_BODY_LIMIT + 1)],
    ids=["default-exact-boundary", "unlimited-above-default"],
)
def test_allowed_parsed_length_reaches_route(gateway, owner, routed_responses, observe_body_reads, path, limit, declared):
    _, config, _ = gateway
    if limit is not None:
        config.gateway_inbox_owner_pending_max_bytes = limit
    body = json.dumps(_ROUTE_BODIES[path]).encode()
    reads = observe_body_reads((str(declared),), body=body)
    status, _, payload = _post(gateway, owner, path, body)
    assert status == 200
    assert reads == [declared]
    _assert_route_payload(gateway, owner, path, payload)


@pytest.mark.parametrize("body", [None, b""], ids=["absent", "zero"])
def test_empty_body_keeps_existing_route_validation(gateway, owner, body):
    status, _, payload = _post(gateway, owner, "/ask", body)
    assert status == 400
    assert payload == {"error": "goal is required"}


@pytest.mark.parametrize(
    ("effect_kind", "status_path"),
    [
        (None, None),
        ("control", "/control-status/wire-effect"),
        ("input", "/input-status/wire-effect"),
        ("request", "/result/wire-effect"),
    ],
)
def test_unexpected_failure_returns_existing_effect_reference(gateway, owner, monkeypatch, effect_kind, status_path):
    def fail(agent, *, scope, max_turns, before_message_cursor):
        if effect_kind is not None:
            bind_gateway_http_effect_reference(GatewayHTTPEffectReference(effect_kind, "wire-effect", "wave-t1"))
        raise RuntimeError("private test fault")

    monkeypatch.setattr(http_handlers, "read_gateway_client_history", fail)
    status, _, payload = _post(gateway, owner, "/client/history", b"{}")
    assert status == 500
    assert payload["ok"] is False
    assert payload["error_code"] == "GATEWAY_HTTP_ROUTE_FAILED"
    assert payload["effect_outcome"] == ("unknown" if effect_kind is not None else "not_started")
    assert payload.get("status_path") == status_path
    assert payload["next_action"]
    assert "private test fault" not in json.dumps(payload)


def test_unexpected_failure_after_headers_closes_once(gateway, owner, monkeypatch):
    def fail(handler, server, body, command, command_text, user_id, channel, *, read_only, registered):
        assert registered is None
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        handler.wfile.write(b'{"committed": true}')
        raise RuntimeError("fault after response headers")

    monkeypatch.setattr(http_handlers, "_dispatch_parsed_conversation_control", fail)
    status, _, payload = _post(gateway, owner, "/control", b'{"command": "/status"}')
    assert status == 200
    assert payload == {"committed": True}
