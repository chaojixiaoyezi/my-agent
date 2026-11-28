"""LLM: 三方复审 H01（= Neon P0-1 = GPT-6 Pro P1-03）、H02、Neon P1-1 回归：owner 网络总开关与出站策略管全部宿主出站。

- 通知：owner 关网（含权限文件无效）时配置、测试与投递都在 DNS 解析和发送之前按 NETWORK_DISABLED 拒绝，投递结算 FAILED。
- 脚本：owner 关网或出站收窄、但平台沙箱没生效时，Python 脚本由断网守卫拦网，shell 脚本拒绝执行；原生/定时入口
  （无 RunParams）与 V13 原生运行都把 owner 网络总开关传给 runner。
- 插件：owner 关网时插件按 L1 断网启动；每次实际启动现读 owner 网络段（收窄立即生效、放宽以创建期为上界），
  本次启动的出站规划由客户端持有到下一次启动替换或永久关闭，之后路由退役。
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
from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig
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
    monkeypatch.setattr(notify, "background_short_operation", lambda _name, operation: operation())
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
def test_python_script_without_platform_sandbox_is_network_guarded(script_case, network):
    ScriptStore(script_case.owner).save_script(AssetDescriptor("net-probe", "script", "net-probe"),
                                               _connect_script(script_case.port))
    result = script_runner.ScriptRunner(script_case.owner, use_sandbox=False, **network).run_script("net-probe")
    assert result.ok, result.stderr_preview
    assert result.output_data == {"connected": False, "error": "PermissionError"}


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
    assert opened["network_enabled"] is True and opened["network_egress"]["mode"] == "public_only"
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


# 函数用途: 构造只含启动刷新与关闭所需状态的插件客户端（不安装真实插件、不启动进程），记录每次启动的沙箱规格。
def _plugin_client(owner, spec, record, monkeypatch, launches):
    monkeypatch.setattr(plugin_runtime, "process_source_configurations", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(plugin_runtime, "sandboxed_plugin_argv",
                        lambda argv, launch: launches.append((launch.network_access, launch.egress_route)) or list(argv))
    client = object.__new__(PluginMCPClient)
    client._source_sandbox_spec, client._source_raw_argv = spec, ("/bin/echo", "plugin")
    client._source_egress_record, client._source_egress_plan = record, None
    client.activation_ref = SimpleNamespace(owner=lambda: owner)
    client.config = MCPServerConfig(name="plugin_demo", command="/bin/echo")
    client._state_lock, client._closed = threading.RLock(), threading.Event()
    client._transport, client._starting, client._launch_failure = None, False, None
    client._credential_session_lock, client._credential_session_bindings = threading.Lock(), {}
    client.lazy = False
    return client


def test_plugin_relaunch_rereads_owner_network_and_holds_its_route(owners, tmp_path, monkeypatch, fresh_broker):
    launches = []
    record = plugin_owner_egress_record(owners.user)  # 创建期：public_only
    client = _plugin_client(owners.user, _spec(tmp_path), record, monkeypatch, launches)
    client._refresh_source_launch()
    network, route = launches[-1]
    assert network is True and route is not None and route.mode == "public_only"
    assert client._source_egress_plan is not None and client._source_egress_plan.route == route
    broker = egress_broker.default_egress_broker()
    # 规划由客户端持有：空闲回收不退役本次启动的路由。
    assert broker.reap_idle_routes() == 0
    assert broker.snapshot()["routes"] == 1 and broker.snapshot()["route_leases"] == 1

    # owner 放宽为开放：本客户端以创建期记录为上界，仍走 public_only 出站层。
    _set_network(owners.user_paths, {"enabled": True, "egress": {"mode": "open"}})
    client._refresh_source_launch()
    assert launches[-1][0] is True and launches[-1][1] is not None and launches[-1][1].mode == "public_only"
    assert broker.snapshot()["route_leases"] == 1  # 上一份规划已释放，只剩本次

    # owner 关网后的下一次实际启动：断网启动，旧路由释放并退役。
    _set_network(owners.user_paths, {"enabled": False})
    client._refresh_source_launch()
    assert launches[-1] == (False, None) and client._source_egress_plan is None
    broker.reap_idle_routes()
    assert broker.snapshot()["routes"] == 0 and broker.snapshot()["route_leases"] == 0


def test_plugin_stop_releases_the_route_and_late_refresh_does_not_keep_one(owners, tmp_path, monkeypatch,
                                                                           fresh_broker):
    launches = []
    client = _plugin_client(owners.user, _spec(tmp_path), plugin_owner_egress_record(owners.user), monkeypatch,
                            launches)
    client._refresh_source_launch()
    broker = egress_broker.default_egress_broker()
    assert broker.snapshot()["route_leases"] == 1
    assert client.stop().method == "not_started"
    assert client._source_egress_plan is None
    broker.reap_idle_routes()
    assert broker.snapshot()["routes"] == 0 and broker.snapshot()["route_leases"] == 0
    # 与 stop 并发的启动刷新在关闭之后完成：新规划不会被任何进程使用，立即释放。
    client._refresh_source_launch()
    assert launches[-1][1] is not None and client._source_egress_plan is None
    broker.reap_idle_routes()
    assert broker.snapshot()["routes"] == 0 and broker.snapshot()["route_leases"] == 0
