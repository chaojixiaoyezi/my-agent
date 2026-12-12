"""凭据门后的有界观察：只用随机端口、临时根和无业务副作用的假处理器。"""
from __future__ import annotations

import http.client
import importlib
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.gateway_parts import http_service
from agent_py_agent.agent.gateway_parts.http_handlers import _request_channel
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.local_client_token import (
    ensure_local_client_credential,
    load_local_client_credential,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.cli.chat_parts.gateway_client import (
    GatewayChunkPollRequest,
    NetworkGatewayObserver,
)


def _request(port, method, path, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=b"{}" if method == "POST" else None, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, json.loads(data) if response.getheader("Content-Type", "").startswith("application/json") else data.decode()
    finally:
        connection.close()


@pytest.fixture
def listener(tmp_path, monkeypatch):
    reached = []
    def echo(handler):
        reached.append(handler.path)
        handler._send_json(200, {"identity": list(_request_channel(handler))})
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_ask", echo)
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_result", echo)
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_stop", echo)
    middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True),
                                auth_token=ensure_local_client_credential(tmp_path / "configured-token-fixture"))
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "gateway"),
                               params=GatewayHTTPServerParams(
                                   agent=SimpleNamespace(home_paths=home_paths(tmp_path)),
                                   auth_middleware=middleware,
                               ))
    server.start()
    try:
        server.fixture_reached_handlers = reached
        yield server, server.server.server_address[1], tmp_path
    finally:
        server.stop()


def _observations(server, port):
    publisher = server.status_publisher
    target = publisher.current.version + 2
    deadline = time.monotonic() + 10.0
    while publisher.current.version < target:
        publisher._wake.set()
        remaining = deadline - time.monotonic()
        assert remaining > 0, (
            f"status_publisher 未在 10s 内发布到版本 {target}（当前 {publisher.current.version}）"
        )
        time.sleep(min(0.01, remaining))
    status, body = _request(port, "GET", "/status")
    assert status == 200
    assert isinstance(body.get("uncredentialed_loopback_by_endpoint"), dict)
    return body["uncredentialed_loopback_by_endpoint"]


def test_uncredentialed_loopback_is_rejected_and_counts_only_template(listener):
    server, port, root = listener
    headers = {"X-User-Id": "fixture-user", "X-Channel": "feishu"}
    for method, path, request_headers in [("POST", "/ask", headers),
          ("GET", "/result/fixture-request-A", {}), ("GET", "/result/fixture-request-B?since=2", {}),
          ("POST", "/stop", {})]:
        status, body = _request(port, method, path, request_headers)
        assert status == 403 and body["error_code"] == "LOCAL_CREDENTIAL_REQUIRED"
        assert "identity" not in body
    assert server.fixture_reached_handlers == []

    facts = _observations(server, port)
    assert set(facts) == {"/ask", "/result/*", "/stop"}
    assert facts["/result/*"]["count"] == 2 and facts["/ask"]["count"] == 1
    for row in facts.values():
        assert set(row) == {"count", "last_at"}
        assert isinstance(row["count"], int) and row["count"] > 0
        assert isinstance(row["last_at"], float) and row["last_at"] > 0
    serialized = json.dumps(facts)
    assert all(value not in serialized for value in ["fixture-request", "fixture-user", "fixture-session",
                                                    load_local_client_credential(root)])


@pytest.mark.parametrize("credential_source", ["local", "configured"])
def test_credentialed_identity_is_honored_even_remote_and_not_counted(listener, credential_source):
    server, port, root = listener
    token = load_local_client_credential(root) if credential_source == "local" else server.auth_middleware.auth_token
    headers = {"x-gateway-token": token, "X-User-Id": "fixture-user", "X-Channel": "feishu"}
    assert server.auth_middleware.extract_identity(headers, "192.0.2.1") == ("fixture-user", "feishu")
    assert _request(port, "POST", "/ask", headers) == (200, {"identity": ["fixture-user", "feishu"]})
    assert _observations(server, port) == {}


def test_public_and_plugin_token_routes_are_not_counted(listener):
    server, port, root = listener
    assert _request(port, "GET", "/status")[0] == 200
    assert _request(port, "GET", "/metrics")[0] == 200
    # 插件令牌档不参与归零，连无效令牌拒绝也不能创建计数键。
    assert _request(port, "POST", "/plugin-host/query")[0] == 403
    assert _request(port, "GET", "/unknown/fixture-id")[0] == 404
    assert _observations(server, port) == {}


def test_valid_activation_token_alone_reaches_plugin_route_without_count(listener, monkeypatch):
    from agent_py_agent.agent import plugin_host_api as api

    server, port, root = listener
    ref = SimpleNamespace(scope=SimpleNamespace(activation_id="fixture-activation"),
                          require=lambda: SimpleNamespace(activation=SimpleNamespace(activation_id="fixture-activation")))
    env = api.issue_host_api_env(ref, "fixture-plugin")
    monkeypatch.setattr(api, "query_host", lambda *args, **kwargs: {"fixture": True})
    status, body = _request(port, "POST", "/plugin-host/query", {"X-Plugin-Host-Token": env[api.HOST_API_TOKEN_ENV]})
    assert status == 200 and body == {"ok": True, "fixture": True}
    assert _observations(server, port) == {}
    assert load_local_client_credential(root) != env[api.HOST_API_TOKEN_ENV]


def test_counter_thread_safety_and_bounded_schema(listener):
    server, port, _root = listener
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda index: _request(port, "GET", f"/result/fixture-request-{index}"), range(24)))
    assert all(status == 403 and body["error_code"] == "LOCAL_CREDENTIAL_REQUIRED" for status, body in replies)
    assert server.fixture_reached_handlers == []
    facts = _observations(server, port)
    assert set(facts) == {"/result/*"}
    assert facts["/result/*"]["count"] == 24


def test_uncredentialed_remote_and_unknown_peer_are_never_trusted(listener):
    server, port, _root = listener
    mw = server.auth_middleware
    headers = {"X-User-Id": "fixture-user", "X-Channel": "chat"}
    assert mw.extract_identity(headers, "192.0.2.1") == ("anonymous", "external")
    assert not mw.check_trusted(headers, "192.0.2.1")
    # 未知来源和已知远程均不能借无凭据字段取得管理员身份。
    assert mw.extract_identity({}, None) == ("anonymous", "external")
    assert not mw.check_trusted({}, None)
    assert _observations(server, port) == {}


def test_auth_disabled_keeps_explicit_single_machine_behavior(tmp_path, monkeypatch):
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_ask",
                        lambda h: h._send_json(200, {"identity": list(_request_channel(h))}))
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "gateway"))
    server.start()
    try:
        port = server.server.server_address[1]
        assert _request(port, "POST", "/ask", {"X-User-Id": "fixture-user", "X-Channel": "feishu"}) == (200, {"identity": ["admin", "chat"]})
        assert _observations(server, port) == {}
    finally:
        server.stop()




def test_empty_credentials_never_match_absent_or_empty_token(tmp_path):
    # 本机凭据已绑定、auth_token 为空：空请求头不能被当成“已携带凭据”（G1 变异防线）。
    credential = ensure_local_client_credential(tmp_path)
    bound = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token="")
    bound.set_local_client_credential(credential)
    assert bound.has_gateway_credential({}) is False
    assert bound.has_gateway_credential({"X-Gateway-Token": ""}) is False
    assert bound.extract_identity({}, "192.0.2.1") == ("anonymous", "external")
    # 两种凭据都为空时同样不接受空头；非空但错误的令牌也不匹配。
    empty = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token="")
    assert empty.has_gateway_credential({}) is False
    assert empty.extract_identity({}, "192.0.2.1") == ("anonymous", "external")
    assert bound.has_gateway_credential({"X-Gateway-Token": "wrong-token"}) is False


@pytest.fixture
def network_transport(listener, monkeypatch):
    """保留真实认证HTTP往返，只记录交给底层运输的超时值。"""
    from agent_py_agent.agent.common import authenticated_http

    server, port, _root = listener
    agent = SimpleNamespace(
        config=SimpleNamespace(gateway_request_timeout=7),
        gateway_network_headers=lambda: {"X-Gateway-Token": server.auth_middleware.auth_token},
    )
    observer = NetworkGatewayObserver(agent, f"http://127.0.0.1:{port}")
    calls = []
    original = authenticated_http.open_authenticated_request

    def record(request, *, timeout):
        calls.append((request.get_method(), request.full_url, timeout))
        return original(request, timeout=timeout)

    monkeypatch.setattr(authenticated_http, "open_authenticated_request", record)
    return observer, calls


@pytest.mark.parametrize(("budget", "expected"), [(None, 7.0), (0, 0.1), (-1, 0.1), (0.25, 0.25)])
def test_network_json_deadline_preserves_transport_timeout(network_transport, budget, expected):
    observer, calls = network_transport
    status, body = observer.request_json(
        "GET", "/result/fixture-request", total_deadline_seconds=budget,
    )
    assert (status, body) == (200, {"identity": ["local-agent", "chat"]})
    assert calls == [("GET", observer.base_url + "/result/fixture-request", expected)]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_network_bound_client_keeps_public_timeout_keyword(network_transport, method):
    observer, calls = network_transport
    observer.bind_client_transport()
    if method == "GET":
        status, body = observer.agent.get_gateway_json("/result/fixture-request", timeout=0.5)
        path = "/result/fixture-request"
    else:
        status, body = observer.agent.post_gateway_json("/ask", {}, timeout=0.5)
        path = "/ask"
    assert (status, body) == (200, {"identity": ["local-agent", "chat"]})
    assert calls == [(method, observer.base_url + path, 0.5)]


def test_network_fallback_uses_real_json_transport_and_remaining_budget(network_transport, tmp_path):
    observer, calls = network_transport
    observer._http_only = True
    result = observer(GatewayChunkPollRequest(
        tmp_path / "fixture-request.chunks.jsonl", tmp_path / "fixture-request.json",
        time.time() + 30, lambda _text: None, [0],
    ))
    assert result == {"identity": ["local-agent", "chat"]}
    assert len(calls) == 2
    assert calls[0][0] == calls[1][0] == "GET"
    assert calls[0][1] == observer.base_url + "/result/fixture-request"
    assert calls[1][1].startswith(observer.base_url + "/progress/fixture-request?since=0&include=")
    assert all(0.1 <= timeout <= 30 for _method, _url, timeout in calls)
