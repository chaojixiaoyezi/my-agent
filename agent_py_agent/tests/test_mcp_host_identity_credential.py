# LLM: #202 全局 mcp_servers 调用者身份凭据的回归测试：真实 MCP 子进程、真实注册表接线、真实令牌表与真实 HTTP 处理函数；
#   只替换 OS 接缝（Popen 记录器、HTTP handler 外壳）。缺省关闭必须与原环境逐字节一致，开启后令牌只解析绑定 owner 本人。
# 模块用途: 验证身份凭据的缺省关闭、严格开关、多 owner 隔离、403 范围限制与停用/关闭/重连/重启撤销。
from __future__ import annotations

import gc
import io
import json
import subprocess
import sys
import textwrap
from dataclasses import replace
from email.message import Message
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_host_api as api
from agent_py_agent.agent.plugin_host.action_specs import action_specs
from agent_py_agent.agent.plugin_host.http_transport import (
    HostTransport,
    handle_plugin_host_call,
    handle_plugin_host_stream,
)
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.tooling import mcp_client
from agent_py_agent.agent.tooling.mcp_client import (
    MCPError,
    MCPServerConfig,
    MCPStdioClient,
    build_safe_env,
)
from agent_py_agent.agent.tooling.mcp_registration import parse_mcp_servers
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_admin_controls import set_owner_admin_controls
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

IDENTITY_ACTION = "user_space.identity.resolve"
HOST_VARS = (api.HOST_API_URL_ENV, api.HOST_API_TOKEN_ENV)
BASE_URL = "http://127.0.0.1:18420"

# 最小 stdio MCP 服务：host_env 工具返回本子进程实际看到的完整环境，用来核对宿主注入了什么。
_SERVER = textwrap.dedent(
    '''
    import json, os, sys

    def send(msg):
        sys.stdout.write(json.dumps(msg) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        method, rid = req.get("method"), req.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "probe", "version": "0.1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "host_env", "description": "env",
                  "inputSchema": {"type": "object", "properties": {}}}]}})
        elif method == "tools/call":
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text",
                  "text": json.dumps(dict(os.environ))}]}})
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unsupported"}})
    '''
)


# 函数用途: 隔离 HOME 与宿主 API 全局令牌表，测试结束清空，避免跨用例残留。
@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    api.set_host_api_base(None)
    api.set_host_api_base(BASE_URL)
    yield
    api.set_host_api_base(None)


# 函数用途: 记录每次 Popen 收到的环境，同时照常启动真实子进程。
@pytest.fixture
def popen_envs(monkeypatch):
    seen = []
    real = subprocess.Popen

    def spy(*args, **kwargs):
        seen.append(dict(kwargs.get("env") or {}))
        return real(*args, **kwargs)
    monkeypatch.setattr(mcp_client.subprocess, "Popen", spy)
    return seen


# 函数用途: 用真实账号生命周期与 owner 目录种子造出四类 owner（管理员、本地普通、飞书普通、本地审计组）。
@pytest.fixture
def owners(tmp_path):
    root = tmp_path / "home"
    store = LocalUserStore(root)
    life = LocalUserLifecycle(store)
    life.create("alice", idempotency_key="test-create-alice-0001")
    life.create("auditor", idempotency_key="test-create-auditor-001")
    life.set_audit_group_membership("auditor", in_audit_group=True, idempotency_key="test-audit-auditor-001")
    return {
        "admin": ensure_owner_home(root, OwnerIdentity.local_main()),
        "local": store.owner_home("alice"),
        "feishu": ensure_owner_home(root, OwnerIdentity.provider_user("feishu", "ou_feishu0001")),
        "auditor": store.owner_home("auditor"),
    }


# 函数用途: 生成一条全局 mcp_servers 条目（真实子进程命令），按需带身份模式。
def _entry(mode="owner_readonly", **extra):
    raw = {"command": sys.executable, "args": ["-c", _SERVER], "connect_timeout": 10, "timeout": 10, **extra}
    if mode is not None:
        raw["host_identity_mode"] = mode
    return raw


# 函数用途: 走生产注册表构造（含 owner 绑定接线）连接全局条目，返回注册表与唯一客户端。
def _registry(tmp_path, owner, servers):
    tmp_path.mkdir(parents=True, exist_ok=True)
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=1000, max_entries=20, max_matches=10, web_max_chars=1000,
        http_timeout=10, catalog_limit=10, retrieval_limit=3, vector_search_enabled=False,
        mcp_servers=servers, plugin_owner=owner,
    ))
    registry.ensure_mcp_connected()
    return registry


# 函数用途: 通过真实 MCP 协议读取子进程看到的环境。
def _child_env(client):
    result = client.connection().request("tools/call", {"name": "host_env", "arguments": {}}, timeout=10)
    return json.loads(result["content"][0]["text"])


# 类用途: 只模拟 http.server 外壳（头、正文、对端地址、写响应），交给真实路由处理函数。
class _Handler:
    # 函数用途: 组装一次带令牌的 JSON 请求。
    def __init__(self, token, body, *, peer="127.0.0.1", headers=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.headers = Message()
        self.headers["X-Plugin-Host-Token"] = token
        self.headers["Content-Type"] = "application/json"
        self.headers["Content-Length"] = str(len(raw))
        for name, value in (headers or {}).items():
            self.headers[name] = value
        self.rfile = io.BytesIO(raw)
        self.client_address = (peer, 50123)
        self.responses = []

    # 函数用途: 记录响应。
    def _send_json(self, status, body):
        self.responses.append((status, body))

    # 函数用途: 供旧 /plugin-host/query 读取正文。
    def _read_json(self):
        return json.loads(self.rfile.read().decode("utf-8") or "{}")


# 函数用途: 生成 v2 调用正文。
def _call(action=IDENTITY_ACTION, payload=None, **extra):
    return {"schema": "plugin_host_call.v2", "action": action, "payload": payload or {}, **extra}


# 函数用途: 经真实 v2 同步入口发送一次请求，返回(状态, 正文)。
def _post(token, body, *, route=handle_plugin_host_call, peer="127.0.0.1", headers=None):
    handler = _Handler(token, body, peer=peer, headers=headers)
    route(handler, SimpleNamespace(plugin_host=HostTransport(), identity_credentials=None))
    assert len(handler.responses) == 1
    return handler.responses[0]


# 函数用途: 经真实旧查询入口发送一次请求，返回(状态, 正文)。
def _query(token, topics, *, peer="127.0.0.1"):
    handler = _Handler(token, {"topics": topics}, peer=peer)
    api.handle_plugin_host_query(handler, SimpleNamespace(agent=object(), port=18420))
    assert len(handler.responses) == 1
    return handler.responses[0]


# 函数用途: 去掉每次随机的 trace 与时间，便于逐字段比较两次拒绝。
def _stable(response):
    status, body = response
    body = json.loads(json.dumps(body))
    for key in ("trace_id", "observed_at"):
        body.get("meta", {}).pop(key, None)
    return status, body


# 函数用途: 启动一个绑定 owner 的开启条目，返回客户端与其子进程令牌。
def _started(owner, popen_envs, name="platform"):
    config = replace(MCPServerConfig.from_mapping(name, _entry()), host_identity_owner=owner)
    client = MCPStdioClient(config)
    client.start()
    return client, popen_envs[-1][api.HOST_API_TOKEN_ENV]


# LLM: 缺省关闭是原行为：父进程环境里即使有宿主 API 变量，子进程环境也必须与原 build_safe_env 结果逐字节相同；
#   Issue #213 起普通条目另带本 owner 的四项只读身份变量（与 host_identity_mode 无关），宿主 API 地址与凭据仍一概不出现。
# 函数用途: 验证未开启条目经生产注册表接线后，环境等于基线加只读身份且没有任何宿主 API 凭据变量。
@pytest.mark.parametrize("mode", [None, "off"])
def test_default_off_entry_env_is_byte_identical_and_has_no_host_identity_vars(
        tmp_path, monkeypatch, owners, popen_envs, mode):
    monkeypatch.setenv(api.HOST_API_URL_ENV, "http://127.0.0.1:1/leak")
    monkeypatch.setenv(api.HOST_API_TOKEN_ENV, "parent-token-must-not-leak")
    entry = _entry(mode, env={"PROBE_VISIBLE": "fixture-value"})
    registry = _registry(tmp_path, owners["admin"], {"platform": entry})
    try:
        client = registry._mcp_clients[0]
        assert client.is_running()
        expected = {**build_safe_env({"PROBE_VISIBLE": "fixture-value"}),
                    **mcp_client.host_owner_identity_env(owners["admin"].identity)}
        assert popen_envs == [expected]
        assert not set(HOST_VARS) & set(popen_envs[0])
        assert not set(HOST_VARS) & set(_child_env(client))
        assert client.config.host_identity_owner is None
        assert not any(type(grant) is api._IdentityGrant for grant in api._GRANTS.values())
    finally:
        registry.close_mcp_clients()


# 函数用途: 验证开启条目的子进程拿到回环 v2 地址与只属于身份凭据的令牌，插件令牌校验不认它。
def test_opted_in_entry_receives_loopback_url_and_bound_identity_token(tmp_path, owners, popen_envs):
    registry = _registry(tmp_path, owners["local"], {"platform": _entry()})
    try:
        client = registry._mcp_clients[0]
        child = _child_env(client)
        token = child[api.HOST_API_TOKEN_ENV]
        assert child[api.HOST_API_URL_ENV] == BASE_URL + "/plugin-host/v2/call"
        assert popen_envs[0] == {**build_safe_env({}), api.HOST_API_URL_ENV: child[api.HOST_API_URL_ENV],
                                 api.HOST_API_TOKEN_ENV: token}
        grant = api._GRANTS[token]
        assert type(grant) is api._IdentityGrant and grant.owner == owners["local"]
        assert api.verify_host_api_token(token) is None
        status, body = _post(token, _call())
        assert status == 200 and body["data"]["owner_id"] == "local/alice"
    finally:
        registry.close_mcp_clients()
    assert token not in api._GRANTS


# 函数用途: 验证身份模式严格解析：大小写、空白、布尔、空值、数字、映射都拒绝，且开启时 env 不得自带宿主变量。
@pytest.mark.parametrize("value", ["OWNER_READONLY", " owner_readonly", "readonly", "on", "", True, False, None, 1,
                                   {"mode": "owner_readonly"}])
def test_invalid_host_identity_mode_is_rejected_with_specific_code(value):
    raw = {**_entry(None), "host_identity_mode": value}
    with pytest.raises(MCPError) as error:
        MCPServerConfig.from_mapping("platform", raw)
    assert error.value.code == "MCP_CONFIG_INVALID"
    assert "host_identity_mode" in str(error.value) and "not_started" in str(error.value)
    assert parse_mcp_servers({"platform": raw}) == []
    with pytest.raises(changes.ParameterChangeError) as rejected:
        changes._render_structured("mcp_servers", {"platform": raw})
    assert rejected.value.code == "PARAMETER_INVALID"


# 函数用途: 验证开启条目不能在静态 env 里自带宿主 API 地址或令牌。
@pytest.mark.parametrize("name", HOST_VARS)
def test_opted_in_entry_cannot_carry_static_host_api_vars(name):
    with pytest.raises(MCPError) as error:
        MCPServerConfig.from_mapping("platform", _entry(env={name: "static"}))
    assert error.value.code == "MCP_CONFIG_INVALID" and name in str(error.value)


# LLM: 只有管理员全局部署配置能开启：参数中心（模型/子代理/聊天命令）对 mcp_servers 一律只读；插件客户端与未绑定
#   owner 的直接构造都拿不到任何凭据；raw 映射不能伪造内部 owner 字段。参数中心对模型按安全边界拒绝。
# 函数用途: 验证非管理员来源无法开启或获得身份凭据。
def test_non_admin_sources_cannot_enable_or_obtain_identity_credential(tmp_path, owners, popen_envs, caplog):
    value = {"platform": _entry()}
    with pytest.raises(changes.ParameterChangeError) as denied:
        changes._writable_spec("mcp_servers")
    assert denied.value.code == "PARAMETER_BOUNDARY"
    forged = MCPServerConfig.from_mapping("platform", {**_entry(), "host_identity_owner": "local/main"})
    assert forged.host_identity_owner is None and forged.host_identity_mode == "owner_readonly"
    client = MCPStdioClient(forged)
    try:
        client.start()
        assert not set(HOST_VARS) & set(popen_envs[-1])
    finally:
        client.stop()
    plugin_config = MCPServerConfig(name="plugin_demo", command=sys.executable, args=["-c", _SERVER])
    assert plugin_config.host_identity_mode == "off" and plugin_config.host_identity_owner is None
    registry = _registry(tmp_path, None, value)
    try:
        assert not set(HOST_VARS) & set(popen_envs[-1])
    finally:
        registry.close_mcp_clients()
    group = ensure_owner_home(tmp_path / "home", OwnerIdentity.provider_group("feishu", "oc_group0001"))
    registry = _registry(tmp_path, group, value)
    try:
        assert not set(HOST_VARS) & set(popen_envs[-1])
    finally:
        registry.close_mcp_clients()
    assert not any(type(grant) is api._IdentityGrant for grant in api._GRANTS.values())
    warnings = [record for record in caplog.records if "host_identity_mode=owner_readonly" in record.getMessage()]
    assert len(warnings) == 3 and all(record.levelname == "WARNING" for record in warnings)


# LLM: 同一全局条目被四类 owner 各自启动；每枚令牌只解析本人规范 owner_id、角色与审计组事实，互不串号。
# 函数用途: 验证多 owner 隔离与结果中的角色、审计组成员事实。
def test_each_owner_token_resolves_only_its_own_canonical_identity(tmp_path, owners, popen_envs):
    expected = {
        "admin": ("local/main", "admin", True),
        "local": ("local/alice", "user", False),
        "feishu": ("providers/feishu/users/ou_feishu0001", "user", False),
        "auditor": ("local/auditor", "user", True),
    }
    registries = {kind: _registry(tmp_path / kind, owner, {"platform": _entry()}) for kind, owner in owners.items()}
    try:
        tokens = {kind: _child_env(registry._mcp_clients[0])[api.HOST_API_TOKEN_ENV]
                  for kind, registry in registries.items()}
        assert len(set(tokens.values())) == 4
        for kind, token in tokens.items():
            status, body = _post(token, _call())
            owner_id, role, member = expected[kind]
            assert status == 200 and body["ok"] is True
            assert body["data"]["owner_id"] == owner_id
            assert body["data"]["role"] == role and body["data"]["in_audit_group"] is member
            assert body["data"]["identity"] == {"provider": owners[kind].identity.provider,
                                                "owner_kind": owners[kind].identity.owner_kind,
                                                "owner_id": owners[kind].identity.owner_id}
            assert body["meta"]["effective_owner"] == body["data"]["identity"]
            others = [value[0] for name, value in expected.items() if name != kind]
            assert not any(other in json.dumps(body) for other in others)
    finally:
        for registry in registries.values():
            registry.close_mcp_clients()


# 函数用途: 验证请求体、as_user 与用户会话头都不能改选 owner，统一 403 且未开始。
@pytest.mark.parametrize("body, headers", [
    (_call(payload={"id": "local/main"}), None),
    (_call(payload={"targets": [{"id": "providers/feishu/users/ou_other"}]}), None),
    (_call(payload={"id_type": "user"}), None),
    (_call(as_user={"user_id": "alice"}), None),
    (_call(), {"X-Plugin-User-Session": "session-of-someone-else"}),
])
def test_payload_or_session_cannot_select_another_owner(owners, popen_envs, body, headers):
    client, token = _started(owners["local"], popen_envs)
    try:
        status, result = _post(token, body, headers=headers)
        assert status == 403 and result["ok"] is False
        assert result["error"]["code"] == "HOST_IDENTITY_TARGET_DENIED"
        assert result["error"]["outcome"] == "not_started" and result["error"]["retryable"] is False
        assert "effective_owner" not in result["meta"]
    finally:
        client.stop()


# LLM: 令牌只开 user_space.identity.resolve：其余每个已登记 v2 动作、未知动作、流入口与旧查询每个主题都 403 未开始。
# 函数用途: 验证身份凭据对所有其它动作、主题与路由的范围拒绝。
def test_identity_token_is_denied_for_every_other_action_topic_and_route(owners, popen_envs):
    client, token = _started(owners["admin"], popen_envs)
    try:
        others = sorted(name for name in action_specs() if name != IDENTITY_ACTION)
        assert len(others) > 20
        for action in [*others, "no.such.action"]:
            status, result = _post(token, _call(action, {"thread_id": "t1"}, idempotency_key="k" * 16))
            assert (status, result["error"]["code"], result["error"]["outcome"]) == (
                403, "HOST_IDENTITY_SCOPE_DENIED", "not_started"), action
        status, result = _post(token, _call(), route=handle_plugin_host_stream)
        assert (status, result["error"]["code"], result["error"]["outcome"]) == (
            403, "HOST_IDENTITY_SCOPE_DENIED", "not_started")
        for topic in api.HOST_API_TOPICS:
            status, result = _query(token, [topic])
            assert (status, result["code"], result["outcome"]) == (403, "HOST_IDENTITY_SCOPE_DENIED", "not_started")
        assert type(api._GRANTS[token]) is api._IdentityGrant
    finally:
        client.stop()


# 函数用途: 验证非回环来源拿有效身份令牌与拿无效令牌得到完全相同的拒绝，不形成令牌有效性旁证。
def test_non_loopback_identity_token_gets_same_refusal_as_invalid_token(owners, popen_envs):
    client, token = _started(owners["admin"], popen_envs)
    try:
        for route in (handle_plugin_host_call, handle_plugin_host_stream):
            valid = _stable(_post(token, _call(), route=route, peer="192.0.2.10"))
            invalid = _stable(_post("not-a-token", _call(), route=route, peer="192.0.2.10"))
            assert valid == invalid and valid[0] == 401
        assert _query(token, ["threads"], peer="192.0.2.10") == _query("not-a-token", ["threads"], peer="192.0.2.10")
        assert _query(token, ["threads"], peer="192.0.2.10")[1].get("code") is None
    finally:
        client.stop()


# LLM: 停用即在下一次请求失效：本地账号走真实生命周期停用，飞书账号走真实管理员停用控制，都不缓存有效性。
# 函数用途: 验证停用 owner 后同一令牌下一次请求即 403 且未开始。
def test_disabling_owner_fails_the_next_request(tmp_path, owners, popen_envs):
    local, local_token = _started(owners["local"], popen_envs, "local-platform")
    feishu, feishu_token = _started(owners["feishu"], popen_envs, "feishu-platform")
    try:
        assert _post(local_token, _call())[0] == 200 and _post(feishu_token, _call())[0] == 200
        LocalUserLifecycle(LocalUserStore(tmp_path / "home")).disable("alice", idempotency_key="test-disable-alice-01")
        admin = SimpleNamespace(owner_provider="local", owner_kind="main",
                                owner_tool_policy_json=owners["admin"].home_dir / "tool_policy.json")
        target = SimpleNamespace(owner_provider="feishu", owner_kind="user",
                                 owner_tool_policy_json=owners["feishu"].home_dir / "tool_policy.json")
        set_owner_admin_controls(admin, target, {"disabled": True}, actor="test")
        for token in (local_token, feishu_token):
            status, result = _post(token, _call())
            assert (status, result["error"]["code"], result["error"]["outcome"]) == (403, "USER_DISABLED", "not_started")
            assert "data" not in result
    finally:
        local.stop()
        feishu.stop()


# 函数用途: 验证客户端关闭即刻撤销令牌，之后同一令牌按未知插件令牌拒绝。
def test_client_close_revokes_token_immediately(owners, popen_envs):
    client, token = _started(owners["admin"], popen_envs)
    assert _post(token, _call())[0] == 200
    client.stop()
    assert token not in api._GRANTS
    status, result = _post(token, _call())
    assert (status, result["error"]["code"]) == (401, "PLUGIN_TOKEN_INVALID")


# LLM: 重连替换子进程时旧令牌立即作废、新令牌只属新子进程；子进程自行退出（读端 EOF）后旧令牌在下次校验时失效。
# 函数用途: 验证子进程替换与退出两种撤销路径，且令牌表不随重连增长。
def test_subprocess_replacement_and_exit_revoke_old_token(owners, popen_envs):
    client, first = _started(owners["admin"], popen_envs)
    try:
        before = len(api._GRANTS)
        client.disconnect(transport=client.connection())
        assert first not in api._GRANTS
        client.reconnect()
        second = _child_env(client)[api.HOST_API_TOKEN_ENV]
        assert second != first and len(api._GRANTS) == before
        assert _post(first, _call())[1]["error"]["code"] == "PLUGIN_TOKEN_INVALID"
        assert _post(second, _call())[0] == 200
        transport = client.connection()
        transport.binding.process.kill()
        transport.binding.process.wait(timeout=10)
        assert transport.inbox.closed.wait(10)
        assert _post(second, _call())[1]["error"]["code"] == "PLUGIN_TOKEN_INVALID"
        assert second not in api._GRANTS
    finally:
        client.stop()


# 函数用途: 验证 Gateway HTTP 服务停止（含重启后同进程再开）使全部旧身份令牌失效。
def test_gateway_restart_invalidates_all_identity_tokens(owners, popen_envs):
    client, token = _started(owners["admin"], popen_envs)
    try:
        assert _post(token, _call())[0] == 200
        api.set_host_api_base(None)
        api.set_host_api_base(BASE_URL)
        assert token not in api._GRANTS
        assert _post(token, _call())[1]["error"]["code"] == "PLUGIN_TOKEN_INVALID"
    finally:
        client.stop()


# LLM: stop 恰好落在“令牌已入表、租约尚未登记”之间（确定性钩子，不靠睡眠）：必须立即撤销新令牌并中止启动，不起子进程。
# 函数用途: 验证启动期间关闭客户端不会遗留有效令牌或启动子进程。
def test_stop_between_token_issue_and_lease_install_aborts_launch(owners, popen_envs, monkeypatch):
    config = replace(MCPServerConfig.from_mapping("platform", _entry()), host_identity_owner=owners["admin"])
    client = MCPStdioClient(config)
    issued = []
    real_issue = api.issue_identity_env

    def issue_then_stop(owner, lease):
        env = real_issue(owner, lease)
        issued.append(env[api.HOST_API_TOKEN_ENV])
        assert issued[-1] in api._GRANTS
        client.stop()
        return env
    monkeypatch.setattr(api, "issue_identity_env", issue_then_stop)
    with pytest.raises(MCPError) as error:
        client.start()
    assert error.value.code == "MCP_CONNECTION_CLOSED"
    assert popen_envs == [] and issued and issued[0] not in api._GRANTS
    assert client._identity_lease is None


# 函数用途: 验证未经 stop 即被回收的客户端由终结器撤销令牌，令牌表只随存活客户端增长。
def test_grant_table_is_bounded_by_live_clients(owners, popen_envs):
    baseline = len(api._GRANTS)
    clients = [_started(owners["admin"], popen_envs, f"platform-{index}")[0] for index in range(3)]
    assert len(api._GRANTS) == baseline + 3
    for client in clients[:2]:
        client.stop()
    assert len(api._GRANTS) == baseline + 1
    last = clients.pop()
    token = popen_envs[-1][api.HOST_API_TOKEN_ENV]
    last.connection().binding.process.kill()
    last.connection().binding.process.wait(timeout=10)
    del last, clients
    gc.collect()
    assert token not in api._GRANTS and len(api._GRANTS) == baseline
