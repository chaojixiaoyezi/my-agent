"""LLM: 三方复审 H01（= Neon P0-1 = GPT-6 Pro P1-03）、H02、Neon P1-1 回归：owner 网络总开关与出站策略管全部宿主出站。

- 通知：owner 关网（含权限文件无效）时配置、测试与投递都在 DNS 解析和发送之前按 NETWORK_DISABLED 拒绝，投递结算 FAILED。
- 脚本：owner 关网或出站收窄、但平台沙箱没生效时，Python 与 shell 脚本都在系统边界缺失时拒绝启动；原生/定时入口
  （无 RunParams）与 V13 原生运行都把 owner 网络总开关传给 runner。
- 插件：owner 关网时插件按 L1 断网启动；每次实际启动现读 owner 网络段（收窄立即生效、放宽以创建期为上界），
  出站租约随物理 transport 代次持有，退出确认后释放。
"""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_runtime, plugin_sandbox
from agent_py_agent.agent.agent_core import self_map_bootstrap
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.attempt import egress_broker
from agent_py_agent.agent.attempt.sandbox import AttemptSandboxSpec, SandboxUnavailableError
from agent_py_agent.agent.business_spaces import gap158_w6_notify as notify
from agent_py_agent.agent.business_spaces import v13_w7_scripts
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.plugin_runtime import PluginMCPClient
from agent_py_agent.agent.plugin_sandbox import plugin_owner_egress_record
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPServerConfig, MCPStdioClient
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.workflows import script_runner

_CLOSED_NETWORKS = [{"enabled": False}, {"enabled": True, "egress": {"mode": "wide-open"}}]


@pytest.fixture
def owners(tmp_path):
    paths = ensure_my_agent_home(tmp_path / "home")
    user = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_netscope"))
    return SimpleNamespace(admin_paths=paths, user=user, user_paths=home_paths_with_owner(paths, user))


def _set_network(paths, network):
    payload = json.loads(paths.owner_permissions_json.read_text())
    payload["network"] = network
    paths.owner_permissions_json.write_text(json.dumps(payload))


# 函数用途: 构造宿主 Agent 的最小替身：home_paths + 创建时冻结的 owner 策略 + 宿主配置。
def _host(paths):
    return SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths),
                           config=SimpleNamespace(allowed_private_hosts=[]))


def _notify_config():
    return SimpleNamespace(notify_delivery_enabled=True, tool_http_timeout=5, allowed_private_hosts=(), gateway_port=None)


# ----------------------------------------------------------------- 通知


@pytest.mark.parametrize("network", _CLOSED_NETWORKS)
def test_notify_refuses_before_dns_when_owner_network_is_closed(owners, monkeypatch, network):
    host = _host(owners.user_paths)  # 创建时仍开网；关网后的现读必须生效
    _set_network(owners.user_paths, network)
    resolved = []
    monkeypatch.setattr(notify, "_default_network_resolver", lambda name: resolved.append(name) or ("93.184.216.34",))
    with pytest.raises(BusinessError) as caught:
        notify._validate_url("https://hooks.example.com/notify", _notify_config(), egress=notify._agent_egress(host))
    assert caught.value.code == "NETWORK_DISABLED"
    assert resolved == []


def test_notify_delivery_with_closed_owner_network_settles_failed_without_sending(owners, monkeypatch):
    _set_network(owners.user_paths, {"enabled": False})
    sent, settled, resolved = [], [], []
    monkeypatch.setattr(notify, "_send_webhook", lambda *args, **kwargs: sent.append(args) or 200)
    monkeypatch.setattr(notify, "_default_network_resolver", lambda name: resolved.append(name) or ("93.184.216.34",))
    repo = SimpleNamespace(settle_outbox_for_claim=lambda **kwargs: settled.append(kwargs) or "settled")
    owner_id = owners.user_paths.owner_id
    row = {"owner_id": owner_id, "effect_key": "effect-1",
           "payload": {"channel_id": "c1", "event": "scheduler_delivery", "event_id": "e1", "payload": {}}}
    channels = {"c1": {"owner_id": owner_id, "enabled": True, "url": "https://hooks.example.com/n", "secret_env": ""}}
    result = notify._attempt(repo, row, channels, _notify_config(), lambda: 1000.0,
                             egress=notify._agent_egress(_host(owners.user_paths)))
    assert result == "settled" and sent == [] and resolved == []
    assert settled[0]["status"] == "FAILED" and settled[0]["provider_evidence"]["error_code"] == "NETWORK_DISABLED"


def test_notify_open_networks_keep_their_policy(owners):
    # 缺省 open（用户决策 2）不收窄：通知走原网络闸（metadata、Gateway 端口与私网仍由原闸拒绝），与管理员同口径。
    assert notify._agent_egress(_host(owners.user_paths)) is None
    _set_network(owners.user_paths, {"enabled": True, "egress": {"mode": "public_only"}})
    egress = notify._agent_egress(_host(owners.user_paths))
    assert isinstance(egress, NetworkEgressPolicy) and egress.mode == "public_only"
    assert notify._agent_egress(_host(owners.admin_paths)) is None  # 管理员开放模式：原通知行为不变


# ----------------------------------------------------------------- 脚本


@pytest.fixture
def script_case(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), memory_path="memory.jsonl",
                                    orphan_supervision_interval_seconds=0), project)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    try:
        yield SimpleNamespace(agent=agent, owner=Path(agent.home_paths.owner_home_dir).resolve(),
                              port=listener.getsockname()[1])
    finally:
        listener.close()


def _connect_script(port):
    return f"""import json, socket
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=3).close()
    print(json.dumps({{"connected": True, "error": ""}}))
except OSError as exc:
    print(json.dumps({{"connected": False, "error": type(exc).__name__}}))
"""


@pytest.mark.parametrize("network", [
    {"network_enabled": False},
    {"network_egress": NetworkEgressPolicy("public_only", source="default").to_record()},
])
def test_python_script_without_platform_sandbox_is_refused(script_case, network, monkeypatch):
    ScriptStore(script_case.owner).save_script(
        AssetDescriptor("net-probe", "script", "net-probe"), "print('{}')\n",
    )
    calls = []
    monkeypatch.setattr(script_runner, "_execute", lambda *args: calls.append(args))
    with pytest.raises(SandboxUnavailableError) as caught:
        script_runner.ScriptRunner(script_case.owner, use_sandbox=False, **network).run_script("net-probe")
    assert caught.value.effect_outcome == "not_started"
    assert not calls


def test_python_script_without_owner_network_constraint_keeps_legacy_direct_defaults(script_case):
    ScriptStore(script_case.owner).save_script(AssetDescriptor("net-probe", "script", "net-probe"),
                                               _connect_script(script_case.port))
    result = script_runner.ScriptRunner(script_case.owner, use_sandbox=False).run_script("net-probe")
    assert result.ok and result.output_data == {"connected": True, "error": ""}, result.stderr_preview


@pytest.mark.parametrize("network", [
    {"network_enabled": False},
    {"network_egress": NetworkEgressPolicy("public_only", source="default").to_record()},
])
def test_shell_script_without_platform_sandbox_is_refused_when_owner_network_is_constrained(script_case, network):
    ScriptStore(script_case.owner).save_script(AssetDescriptor("net-shell", "script", "net-shell"),
                                               "printf '{\"ok\":true}'\n", interpreter="bash")
    with pytest.raises(SandboxUnavailableError) as caught:
        script_runner.ScriptRunner(script_case.owner, use_sandbox=False, **network).run_script("net-shell")
    assert caught.value.inner_code == "NESTED_SHELL_SANDBOX_UNAVAILABLE"


def test_runner_rejects_non_boolean_network_switch(script_case):
    with pytest.raises(ValueError):
        script_runner.ScriptRunner(script_case.owner, use_sandbox=False, network_enabled="no")


def test_native_entry_without_run_params_carries_owner_network_switch(script_case):
    agent = script_case.agent
    agent._current_run_params = None
    options = self_map_bootstrap._script_runtime_options(agent)
    assert options["network_enabled"] is True and options["network_egress"] is None  # 本机管理员：开放模式不变
    _set_network(agent.home_paths, {"enabled": False})
    options = self_map_bootstrap._script_runtime_options(agent)
    assert options["network_enabled"] is False and options["network_egress"] is None


def test_v13_native_script_runner_receives_owner_network_switch(owners):
    assert v13_w7_scripts._owner_script_network(_host(owners.admin_paths)) == {
        "network_enabled": True, "network_egress": None}
    host = _host(owners.user_paths)
    opened = v13_w7_scripts._owner_script_network(host)
    assert opened["network_enabled"] is True and opened["network_egress"]["mode"] == "open"
    for network in _CLOSED_NETWORKS:
        _set_network(owners.user_paths, network)
        assert v13_w7_scripts._owner_script_network(host) == {"network_enabled": False, "network_egress": None}


# ----------------------------------------------------------------- 插件


def _spec(root):
    return AttemptSandboxSpec(attempt_view=root, staging_root=root, shared_workspace=root, owner_home=root,
                              network_access=True)


def test_plugin_record_closes_for_disabled_owner_and_respects_creation_ceiling(owners, tmp_path):
    _set_network(owners.user_paths, {"enabled": False})
    record = plugin_owner_egress_record(owners.user)
    assert record == {"mode": "disabled"}
    launch, plan = plugin_sandbox.plugin_egress_plan(_spec(tmp_path), record)
    assert (launch.network_access, launch.egress_route, plan) == (False, None, None)
    _set_network(owners.user_paths, {"enabled": True, "egress": {"allow": ["api.example.com", "*.example.org:443"]}})
    capped = plugin_owner_egress_record(owners.user, ceiling={"mode": "allowlist", "allow": ["api.example.com:443"]})
    assert capped["mode"] == "allowlist" and list(capped["allow"]) == ["api.example.com:443"]
    assert plugin_owner_egress_record(owners.user, ceiling={"mode": "disabled"}) == {"mode": "disabled"}
    assert plugin_owner_egress_record(owners.user, ceiling={"mode": "allowlist", "allow": ["bad host"]}) == {
        "mode": "invalid"}


@pytest.fixture
def fresh_broker():
    egress_broker.shutdown_default_egress_broker()
    yield
    egress_broker.shutdown_default_egress_broker()


def _plugin_client(owner, spec, record, monkeypatch, launches):
    # 使用真实的插件启动、重连、断开和永久关闭，替换底层物理 transport 的创建。
    monkeypatch.setattr(plugin_runtime, "process_source_configurations", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(plugin_runtime, "sandboxed_plugin_argv",
                        lambda argv, launch: launches.append((launch.network_access, launch.egress_route)) or list(argv))

    def start_transport(client):
        closed = threading.Event()
        transport = SimpleNamespace(
            revoke=closed.set,
            is_running=lambda: not closed.is_set(),
            terminate=lambda: ProcessTerminationReceipt("fixture", True, 0, 1),
        )
        with client._state_lock:
            client._transport, client._starting = transport, False
        return transport

    monkeypatch.setattr(MCPStdioClient, "_start_transport", start_transport)
    client = object.__new__(PluginMCPClient)
    client.activation_ref = SimpleNamespace(owner=lambda: owner)
    MCPStdioClient.__init__(client, MCPServerConfig(name="plugin_demo", command="/bin/echo"),
                            activation=client.activation_ref)
    client.installation = SimpleNamespace(manifest=SimpleNamespace(permissions=object()))
    client._source_sandbox_spec, client._source_raw_argv = spec, ("/bin/echo", "plugin")
    client._source_configurations = ()
    client._source_egress_record, client._source_egress = record, None
    client._credential_session_lock, client._credential_session_bindings = threading.Lock(), {}
    client.lazy = False
    return client


def test_plugin_relaunch_rereads_owner_network_and_holds_its_route(owners, tmp_path, monkeypatch, fresh_broker):
    launches = []
    _set_network(owners.user_paths, {"enabled": True, "egress": {"mode": "public_only"}})  # 缺省已是 open
    record = plugin_owner_egress_record(owners.user)  # 创建期：public_only
    client = _plugin_client(owners.user, _spec(tmp_path), record, monkeypatch, launches)
    broker = egress_broker.default_egress_broker()
    try:
        first = client.start()
        network, route = launches[-1]
        assert network is True and route is not None and route.mode == "public_only"
        assert broker.reap_idle_routes() == 0 and broker.snapshot()["route_leases"] == 1

        # owner 放宽为开放，下一次连接仍以创建期的 public_only 为上界。
        _set_network(owners.user_paths, {"enabled": True, "egress": {"mode": "open"}})
        assert client.disconnect(transport=first).confirmed
        broker.reap_idle_routes()
        assert broker.snapshot()["routes"] == broker.snapshot()["route_leases"] == 0
        second = client.reconnect()
        assert second is not first
        network, route = launches[-1]
        assert network is True and route is not None and route.mode == "public_only"
        assert broker.snapshot()["route_leases"] == 1

        # owner 关网后的新连接断网启动，旧路由随第二代退出退役。
        _set_network(owners.user_paths, {"enabled": False})
        assert client.disconnect(transport=second).confirmed
        third = client.reconnect()
        assert third is not second and launches[-1] == (False, None)
        broker.reap_idle_routes()
        assert broker.snapshot()["routes"] == broker.snapshot()["route_leases"] == 0
    finally:
        client.stop()


def test_plugin_stop_releases_the_route_and_rejects_another_start(owners, tmp_path, monkeypatch, fresh_broker):
    launches = []
    client = _plugin_client(owners.user, _spec(tmp_path), plugin_owner_egress_record(owners.user), monkeypatch,
                            launches)
    broker = egress_broker.default_egress_broker()
    try:
        client.start()
        assert broker.snapshot()["route_leases"] == 1
    finally:
        assert client.stop().confirmed
    broker.reap_idle_routes()
    assert broker.snapshot()["routes"] == broker.snapshot()["route_leases"] == 0
    with pytest.raises(MCPError) as stopped:
        client.start()
    assert stopped.value.code == "MCP_CONNECTION_CLOSED"
    assert len(launches) == 1 and broker.snapshot()["route_leases"] == 0
