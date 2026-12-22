"""G1 宿主凭据始终生效：启动、身份、插件令牌和 TUI 预检都沿原真实路径验证。

仅使用临时根、随机端口和假业务处理器，不读真实秘密、不访问真实 Gateway。
退休开关的 raw 配置不能恢复回环信任；本机和配置凭据均保持合法可用。
"""
from __future__ import annotations

import http.client
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import (
    AuthMiddleware,
    require_trusted_source,
)
from agent_py_agent.agent.gateway_parts import http_service
from agent_py_agent.agent.gateway_parts.http_handlers import _request_channel
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
    GatewayLocalCredentialRequired,
)
from agent_py_agent.agent.gateway_parts.local_client_token import (
    ensure_local_client_credential,
    local_client_credential_path,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

LOCAL = "127.0.0.1"


# LLM: 强制档中间件统一构造入口；凭据只留在内存，不写日志/env。测试专用 helper。
# 函数用途: 构造必需宿主凭据的鉴权中间件，可选绑定本机/配置凭据。
def _forced(credential: str = "", auth_token: str = "") -> AuthMiddleware:
    middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token=auth_token)
    if credential:
        middleware.set_local_client_credential(credential)
    return middleware


# 函数用途: 用随机端口发一次请求，返回 (状态码, JSON 或文本)。
def _request(port, method, path, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=b"{}" if method == "POST" else None, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        content_type = response.getheader("Content-Type", "")
        return response.status, json.loads(data) if content_type.startswith("application/json") else data.decode()
    finally:
        connection.close()


# 函数用途: 构造带数据根与 owner home 的假 Agent；owner home 落在 <root>/owners/... 下，推导出的数据根与 root 一致（luna4 的 G1 合同）。
def _agent_with_root(root):
    return SimpleNamespace(home_paths=SimpleNamespace(root=root, owner_home_dir=root / "owners" / "local" / "main"))


def test_enforced_loopback_without_credential_is_anonymous():
    middleware = _forced()
    assert middleware.extract_identity({"X-User-Id": "fixture-user", "X-Channel": "feishu"}, LOCAL) == ("anonymous", "external")
    assert middleware.extract_identity({}, LOCAL) == ("anonymous", "external")
    assert middleware.check_trusted({}, LOCAL) is False
    ok, _permission, status, _body = middleware.require_admin({"X-Channel": "chat", "X-User-Id": "admin"}, LOCAL)
    assert not ok and status == 403


def test_enforced_wrong_or_empty_credential_is_anonymous():
    middleware = _forced(credential="right-token")
    assert middleware.extract_identity({"X-Gateway-Token": "wrong-token", "X-User-Id": "bob"}, LOCAL)[0] == "anonymous"
    assert middleware.extract_identity({"X-Gateway-Token": ""}, LOCAL) == ("anonymous", "external")
    assert middleware.check_trusted({"X-Gateway-Token": "right-token"}, LOCAL) is True


def test_enforced_valid_credential_keeps_admin_and_identity():
    middleware = _forced(credential="local-token", auth_token="configured-token")
    assert middleware.extract_identity(
        {"X-Gateway-Token": "local-token", "X-User-Id": "bob", "X-Channel": "feishu"}, LOCAL) == ("bob", "feishu")
    assert middleware.extract_identity({"X-Gateway-Token": "configured-token"}, LOCAL) == ("admin", "chat")


def test_enforced_unknown_peer_is_not_trusted():
    middleware = _forced(credential="local-token")
    assert middleware.extract_identity({}, None) == ("anonymous", "external")
    assert middleware.check_trusted({}, None) is False


def test_enforced_require_trusted_source_rejects_and_allows():
    middleware = _forced(credential="local-token")
    replies = []

    def handler_for(headers):
        return SimpleNamespace(_auth_middleware=middleware, headers=headers, client_address=("127.0.0.1", 51234),
                               _send_json=lambda status, body: replies.append((status, body)))

    assert require_trusted_source(handler_for({})) is True
    assert replies[-1][0] == 403
    assert require_trusted_source(handler_for({"X-Gateway-Token": "local-token"})) is False


def test_enforced_startup_generates_missing_credential_and_starts(tmp_path):
    # G1 的"缺则生成"是正常初始化路径：强制档下缺失也照常生成并启动，不是 fail-closed 场景。
    root = tmp_path / "data-root"
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=_agent_with_root(root)))
    server.start()
    try:
        assert server.local_credential_status == "ok"
        assert local_client_credential_path(root).is_file()
    finally:
        server.stop()


def test_enforced_startup_refuses_when_credential_cannot_be_created(tmp_path):
    # 数据根不可用（路径被文件占住）时连生成都失败：强制档拒绝启动并给结构化原因码。
    root = tmp_path / "data-root"
    root.write_text("not a directory", encoding="utf-8")
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=_agent_with_root(root)))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    assert caught.value.reason_code.startswith("LOCAL_CLIENT_CREDENTIAL_")
    assert server.server is None
    server.stop()


@pytest.mark.parametrize("damage,expected_reason", [
    ("symlink", "LOCAL_CLIENT_CREDENTIAL_INVALID"),
    ("file_mode", "LOCAL_CLIENT_CREDENTIAL_PERMISSIONS"),
])
def test_enforced_startup_refuses_unusable_credential(tmp_path, damage, expected_reason):
    root = tmp_path / "data-root"
    ensure_local_client_credential(root)
    path = local_client_credential_path(root)
    if damage == "symlink":
        path.replace(tmp_path / "elsewhere")
        path.symlink_to(tmp_path / "elsewhere")
    else:
        path.chmod(0o644)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=_agent_with_root(root)))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    assert caught.value.reason_code == expected_reason
    server.stop()
    # 链接和坏权限不被覆盖、不轮换。
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_enforced_startup_refuses_without_data_root(tmp_path):
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=SimpleNamespace()))
    with pytest.raises(GatewayLocalCredentialRequired) as caught:
        server.start()
    # luna4 的 G1 加固：Agent 缺 home_paths 合同按 agent_contract 拒绝（旧码 no_data_root 已由 LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT 取代）。
    assert caught.value.reason_code == "agent_contract"
    server.stop()


def test_enforced_startup_starts_with_available_credential(tmp_path):
    root = tmp_path / "data-root"
    credential = ensure_local_client_credential(root)
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=_agent_with_root(root),
                                                              auth_middleware=_forced(credential=credential)))
    server.start()
    try:
        assert server.local_credential_status == "ok"
    finally:
        server.stop()


@pytest.fixture
def enforced_listener(tmp_path, monkeypatch):
    # 函数用途: 起隔离的真实凭据 listener，记录业务入口到达情况并返回身份投影。
    reached = []
    def echo(handler):
        reached.append(handler.path)
        handler._send_json(200, {"identity": list(_request_channel(handler))})
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_ask", echo)
    monkeypatch.setattr(http_service.GatewayHTTPHandler, "_handle_result", echo)
    root = tmp_path / "data-root"
    credential = ensure_local_client_credential(root)
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "queue"),
                               params=GatewayHTTPServerParams(agent=_agent_with_root(root),
                                                              auth_middleware=_forced(credential=credential)))
    server.start()
    try:
        server.fixture_reached_handlers = reached
        yield server, server.server.server_address[1], credential
    finally:
        server.stop()


def test_enforced_http_loopback_without_credential_is_rejected_before_handler(enforced_listener):
    server, port, _credential = enforced_listener
    for method, path, headers in [("POST", "/ask", {"X-User-Id": "fixture-user", "X-Channel": "feishu"}),
                                   ("GET", "/result/fixture-request", {})]:
        status, body = _request(port, method, path, headers)
        assert status == 403 and body["error"] == "forbidden"
        assert body["error_code"] == "LOCAL_CREDENTIAL_REQUIRED"
        assert "identity" not in body
    assert server.fixture_reached_handlers == []


def test_enforced_http_valid_credential_keeps_identity(enforced_listener):
    _server, port, credential = enforced_listener
    headers = {"X-Gateway-Token": credential, "X-User-Id": "fixture-user", "X-Channel": "feishu"}
    assert _request(port, "POST", "/ask", headers) == (200, {"identity": ["fixture-user", "feishu"]})
    assert _request(port, "GET", "/result/fixture-request", {"X-Gateway-Token": credential})[1]["identity"] == ["admin", "chat"]


def test_enforced_http_wrong_or_empty_credential_is_rejected_before_handler(enforced_listener):
    server, port, _credential = enforced_listener
    for token in ("wrong-token", ""):
        status, body = _request(port, "POST", "/ask", {"X-Gateway-Token": token})
        assert status == 403 and body["error_code"] == "LOCAL_CREDENTIAL_REQUIRED"
        assert "identity" not in body
    assert server.fixture_reached_handlers == []


def test_enforced_plugin_token_route_passes_without_client_credential(enforced_listener, monkeypatch):
    # 插件进程只有独立 host-API 令牌、没有本机客户端凭据时 /plugin-host/query 仍通。
    from agent_py_agent.agent import plugin_host_api as api

    _server, port, _credential = enforced_listener
    ref = SimpleNamespace(scope=SimpleNamespace(activation_id="fixture-activation"),
                          require=lambda: SimpleNamespace(activation=SimpleNamespace(activation_id="fixture-activation")))
    env = api.issue_host_api_env(ref, "fixture-plugin")
    monkeypatch.setattr(api, "query_host", lambda *args, **kwargs: {"fixture": True})
    status, body = _request(port, "POST", "/plugin-host/query", {"X-Plugin-Host-Token": env[api.HOST_API_TOKEN_ENV]})
    assert status == 200 and body == {"ok": True, "fixture": True}


def test_enforced_plugin_token_route_still_rejects_without_valid_token(enforced_listener):
    _server, port, _credential = enforced_listener
    assert _request(port, "POST", "/plugin-host/query")[0] == 403
    assert _request(port, "POST", "/plugin-host/query", {"X-Plugin-Host-Token": "forged"})[0] == 403


# LLM: 必须修 1（9b 终审）：有效插件令牌也必须来自本机回环；直接调 handler，覆盖原角色鉴权的两种模式。
# 函数用途: 打桩令牌校验与查询，直接调 handle_plugin_host_query，返回最后一次响应。
def _run_plugin_query(monkeypatch, peer, token, middleware):
    from agent_py_agent.agent import plugin_host_api as api

    monkeypatch.setattr(api, "verify_host_api_token",
                        lambda value: SimpleNamespace(plugin_id="p") if value == "valid" else None)
    monkeypatch.setattr(api, "query_host", lambda *_args, **_kwargs: {"reached_query": True})
    sent = []
    handler = SimpleNamespace(client_address=(peer, 5555), headers={"X-Plugin-Host-Token": token},
                              _auth_middleware=middleware,
                              _send_json=lambda status, body: sent.append((status, body)),
                              _read_json=lambda: {})
    api.handle_plugin_host_query(handler, SimpleNamespace(agent=None, port=1))
    return sent[-1]


@pytest.mark.parametrize("auth_enabled", [True, False])
def test_plugin_token_remote_peer_is_rejected_with_both_role_modes(monkeypatch, auth_enabled):
    middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=auth_enabled))
    status, _body = _run_plugin_query(monkeypatch, "192.0.2.10", "valid", middleware)
    assert status == 403


@pytest.mark.parametrize("auth_enabled", [True, False])
def test_plugin_token_loopback_peer_passes_with_both_role_modes(monkeypatch, auth_enabled):
    middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=auth_enabled))
    status, body = _run_plugin_query(monkeypatch, "127.0.0.1", "valid", middleware)
    assert status == 200 and body == {"ok": True, "reached_query": True}


# --- TUI 启动预检：所有客户端缺凭据都在 HTTP 前拒绝，与 IM 适配器同口径 ---


# LLM: 凭据已非配置开关；客户端与Gateway公开配置前门共用真实空YAML（Count0默认），不带退休字段、不改变G1或冻结门。
# 函数用途: 写最小临时配置，供TUI客户端和受控CLI预检沿当前真实配置入口加载。
def _write_require_config(tmp_path) -> str:
    path = tmp_path / "credential-client.yaml"
    path.write_text("{}\n", encoding="utf-8")
    return str(path)


def test_tui_startup_refuses_unavailable_credential_when_enforced(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.local_client_token import LocalClientCredentialError
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    args = SimpleNamespace(config=_write_require_config(tmp_path), workspace_root="")
    with pytest.raises(LocalClientCredentialError) as caught:
        make_gateway_chat_client(args)
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_MISSING"


def test_tui_default_startup_refuses_missing_credential_before_http(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.local_client_token import LocalClientCredentialError
    from agent_py_agent.cli.bootstrap import DEFAULT_CONFIG
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    http_calls = []
    monkeypatch.setattr(http.client.HTTPConnection, "request", lambda *_a, **_kw: http_calls.append(True))
    with pytest.raises(LocalClientCredentialError) as caught:
        make_gateway_chat_client(SimpleNamespace(config=str(DEFAULT_CONFIG), workspace_root=""))
    assert caught.value.reason_code == "LOCAL_CLIENT_CREDENTIAL_MISSING"
    assert http_calls == []


def test_tui_startup_passes_when_enforced_and_credential_available(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    ensure_local_client_credential(home_paths().root)
    client = make_gateway_chat_client(SimpleNamespace(config=_write_require_config(tmp_path), workspace_root=""))
    assert client.gateway_client_only is True


# --- 必须修 3（9b 终审）：从旧配置到服务端的两处接线不能恢复无凭据信任（变异 R5/R6 曾存活） ---


# 函数用途: 构造带 G2b 开关的假配置，供接线用例断言。
def _wiring_config(enabled: bool):
    return SimpleNamespace(auth_enabled=True, admin_user_id="admin", gateway_auth_token="",
                           gateway_require_local_credential=enabled, gateway_bind_host="127.0.0.1")


def test_retired_raw_switch_cannot_restore_middleware_loopback_trust():
    # 原配置接线必须忽略退休字段：两个 raw 值都不能授予回环身份。
    from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware

    on = _build_gateway_auth_middleware(_wiring_config(True))
    off = _build_gateway_auth_middleware(_wiring_config(False))
    assert on is not None and off is not None
    assert on.check_trusted({}, "127.0.0.1") is False
    assert off.check_trusted({}, "127.0.0.1") is False


def test_http_server_uses_mandatory_middleware_and_has_no_retired_switch(monkeypatch):
    # 服务端只接原认证中间件；退休参数不能重新进入 HTTP 构造合同。
    from agent_py_agent.cli import gateway_process

    captured = {}

    def capture(port, paths, *, params=None):
        captured["port"] = port
        captured["params"] = params
        return None

    monkeypatch.setattr(gateway_process, "start_http_server", capture)
    agent = SimpleNamespace(config=_wiring_config(True))
    gateway_process._start_gateway_http(agent, SimpleNamespace(), 48080)
    assert captured["params"].auth_middleware.check_trusted({}, LOCAL) is False
    assert not hasattr(captured["params"], "require_local_credential")

    captured.clear()
    gateway_process._start_gateway_http(SimpleNamespace(config=_wiring_config(False)), SimpleNamespace(), 48080)
    assert captured["params"].auth_middleware.check_trusted({}, LOCAL) is False
    assert not hasattr(captured["params"], "require_local_credential")


# 函数用途: 构造一个只够 cmd_gateway_run 预检用的假 agent（开关 + 数据根 root）。
def _run_agent(root, enabled: bool):
    return SimpleNamespace(config=SimpleNamespace(gateway_require_local_credential=enabled),
                           home_paths=SimpleNamespace(root=root))


# 冷启动读配置，热端夹具固定在同一个临时队列；凭据仍由原预检在独立数据根中校验。
def _preflight_config(tmp_path) -> str:
    path = tmp_path / "credential-client.yaml"
    queue = json.dumps(str(tmp_path / "queue"), ensure_ascii=False)
    path.write_text(f"gateway_workspace: {queue}\n", encoding="utf-8")
    return str(path)


def test_gateway_run_preflight_refuses_before_any_startup_side_effect(tmp_path, monkeypatch):
    # 开关打开、凭据坏（数据根被文件占住）：必须在 setup 之前零副作用退出。
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli import gateway_process

    root = tmp_path / "data-root"
    root.write_text("not a directory", encoding="utf-8")
    calls = {"setup": 0, "threads": 0}
    monkeypatch.setattr(gateway_process, "make_agent", lambda args: _run_agent(root, True))
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda agent: gateway_paths_from_root(tmp_path / "queue"))
    monkeypatch.setattr(gateway_process, "_cmd_gateway_run_setup", lambda *a: calls.__setitem__("setup", calls["setup"] + 1))
    monkeypatch.setattr(gateway_process, "_cmd_gateway_run_threads",
                        lambda *a: calls.__setitem__("threads", calls["threads"] + 1))
    exit_code = gateway_process.cmd_gateway_run(SimpleNamespace(config=_preflight_config(tmp_path), workspace_root="", after_pid=0))
    assert exit_code == 2
    assert calls == {"setup": 0, "threads": 0}


# LLM: 沿原公开启动及凭据前门，只在setup边界阻断；桩显式保持现行关键字合同，不起恢复或工作线程。
# 函数用途: 核对缺失凭据先被创建，再携原上下文进入一次setup。
def test_gateway_run_preflight_generates_missing_credential_and_reaches_setup(tmp_path, monkeypatch):
    # g2bf2 用例 1：必需 G1 凭据缺失 → 预检必须"生成"而不是退出；随后照常进入 setup，凭据权限 0600。
    from agent_py_agent.agent.gateway_parts.local_client_token import local_client_credential_path
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli import gateway_process

    root = tmp_path / "data-root"
    root.mkdir()
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    calls = {"setup": 0}

    class _ReachedSetup(Exception):
        pass

    # LLM: 接收原context和restart_marker，不用宽泛kwargs吞掉未来的签名错误。
    # 函数用途: 验证启动边界参数后停住，避免测试产生启动副作用。
    def stop_at_setup(setup_agent, setup_paths, *, context=None, restart_marker=None):
        assert setup_agent is agent
        assert setup_paths.root == tmp_path / "queue"
        assert context is not None and restart_marker is None
        calls["setup"] += 1
        raise _ReachedSetup

    agent = SimpleNamespace(
        config=SimpleNamespace(gateway_require_local_credential=True),
        home_paths=SimpleNamespace(root=root, owner_home_dir=root / "owners" / "local" / "main"),
        root=workspace_root,
    )
    monkeypatch.setattr(gateway_process, "make_agent", lambda args: agent)
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda a: gateway_paths_from_root(tmp_path / "queue"))
    monkeypatch.setattr(gateway_process, "_cmd_gateway_run_setup", stop_at_setup)
    with pytest.raises(_ReachedSetup):
        gateway_process.cmd_gateway_run(SimpleNamespace(config=_preflight_config(tmp_path), workspace_root="", after_pid=0))
    assert calls["setup"] == 1
    path = local_client_credential_path(root)
    assert path.is_file() and (path.stat().st_mode & 0o777) == 0o600


def test_gateway_run_preflight_refuses_even_with_configured_token(tmp_path, monkeypatch):
    # g2bf2 用例 2：配了 gateway_auth_token + 本机凭据权限不对 → 预检仍必须拒绝（exit 2，setup 不被调用）。
    # 旧实现用客户端只读逻辑，配了 token 就完全不读本机凭据，这里会错误放行。
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli import gateway_process

    root = tmp_path / "data-root"
    root.mkdir()
    ensure_local_client_credential(root)
    local_client_credential_path(root).chmod(0o644)
    calls = {"setup": 0}
    agent = SimpleNamespace(config=SimpleNamespace(gateway_require_local_credential=True, gateway_auth_token="deploy-token"),
                            home_paths=SimpleNamespace(root=root, owner_home_dir=root / "owners" / "local" / "main"))
    monkeypatch.setattr(gateway_process, "make_agent", lambda args: agent)
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda a: gateway_paths_from_root(tmp_path / "queue"))
    monkeypatch.setattr(gateway_process, "_cmd_gateway_run_setup", lambda *a: calls.__setitem__("setup", calls["setup"] + 1))
    exit_code = gateway_process.cmd_gateway_run(SimpleNamespace(config=_preflight_config(tmp_path), workspace_root="", after_pid=0))
    assert exit_code == 2
    assert calls["setup"] == 0


def test_gateway_run_preflight_old_false_cannot_bypass_invalid_data_root(tmp_path, monkeypatch):
    from agent_py_agent.cli import gateway_process

    root = tmp_path / "blocked-root"
    root.write_text("not a directory", encoding="utf-8")
    calls = {"setup": 0}
    monkeypatch.setattr(gateway_process, "make_agent", lambda args: _run_agent(root, False))
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda agent: gateway_paths_from_root(tmp_path / "queue"))
    monkeypatch.setattr(gateway_process, "_cmd_gateway_run_setup", lambda *_a: calls.__setitem__("setup", calls["setup"] + 1))
    assert gateway_process.cmd_gateway_run(SimpleNamespace(config=_preflight_config(tmp_path), workspace_root="", after_pid=0)) == 2
    assert calls == {"setup": 0}
