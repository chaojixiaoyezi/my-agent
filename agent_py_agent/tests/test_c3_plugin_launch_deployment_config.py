"""插件各启动入口都把宿主部署配置交给 PluginMCPClient：L2 出站沿用部署 netns_* 设置（含租约目录）。"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.plugin_management import PluginManagement, plugin_management_context
from agent_py_agent.agent.plugin_runtime import PluginMCPClient
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.settings.netns_egress_config import NETNS_LEGACY_ENV
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner
from agent_py_agent.tests.plugin_activation_fixtures import installed_runtime_plugin
from agent_py_agent.tests.plugin_enable_fixtures import enable_with_confirmation
from agent_py_agent.tests.test_plugin_legacy_launch_guard import restricted_activation
from agent_py_agent.tests.test_plugin_legacy_management import fake_sandbox_ready

_AUDIT_FLUSH_EVENTS = 23


@pytest.fixture(autouse=True)
def isolate_legacy_netns_environment(monkeypatch):
    for name in (*NETNS_LEGACY_ENV.values(), "MY_AGENT_EGRESS_LAYER"):
        monkeypatch.delenv(name, raising=False)


# 函数用途: 按部署 YAML 加载真实宿主配置；插件进程套沙箱，租约目录与审计批量都不是默认值。
def _deployment_config(tmp_path, *, process_sandbox=True):
    path = tmp_path / "agent_config.yaml"
    path.write_text(f"plugin_process_sandbox: {'true' if process_sandbox else 'false'}\n"
                    f"netns_lease_dir: {tmp_path / 'deployment-leases'}\n"
                    f"netns_audit_flush_max_events: {_AUDIT_FLUSH_EVENTS}\n", encoding="utf-8")
    return load_config(path)


# 函数用途: 给 owner 开启受限出站，让沙箱规格带网络并生成 L2 出站记录。
def _enable_owner_egress(owner):
    owner.home_dir.mkdir(parents=True, exist_ok=True)
    (owner.home_dir / "permissions.json").write_text(
        '{"schema_version":"permissions.v1","network":{"enabled":true,'
        '"egress":{"mode":"allowlist","allow":["192.0.2.9:443"]}}}', encoding="utf-8")


# 函数用途: 断言客户端冻结的出站记录携带部署租约目录与审计批量，而不是默认值。
def _assert_deployment_netns(client, tmp_path):
    record = client._source_egress_record
    assert record is not None and record.get("allow") == ["192.0.2.9:443"], record
    assert record.get("netns_config", {}).get("lease_dir") == str(tmp_path / "deployment-leases"), record
    assert record["netns_config"]["audit_flush_max_events"] == _AUDIT_FLUSH_EVENTS


def test_shared_panel_pool_clients_use_deployment_netns_settings(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import plugin_panels_http

    _, owner, entry, _ = restricted_activation(tmp_path, mode="wide")
    fake_sandbox_ready(monkeypatch)
    _enable_owner_egress(owner)
    server = SimpleNamespace(agent=SimpleNamespace(config=_deployment_config(tmp_path)))
    pool = plugin_panels_http._locked_shared_pool(server, None)
    client = pool._client_factory(owner, entry)
    try:
        _assert_deployment_netns(client, tmp_path)
    finally:
        assert client.stop().confirmed


def test_registry_plugin_clients_use_live_deployment_netns_settings(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling.plugin_registration import synchronize_plugin_clients
    from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams

    _, owner, _, _ = restricted_activation(tmp_path, mode="wide")
    fake_sandbox_ready(monkeypatch)
    _enable_owner_egress(owner)
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=10000, max_entries=100, max_matches=100, web_max_chars=10000,
        http_timeout=3, catalog_limit=100, retrieval_limit=10, vector_search_enabled=False,
        plugin_owner=owner, live_config=_deployment_config(tmp_path)))
    try:
        synchronize_plugin_clients(registry)
        (client,) = [item for item in registry._mcp_clients if isinstance(item, PluginMCPClient)]
        _assert_deployment_netns(client, tmp_path)
    finally:
        registry.close_mcp_clients()


def test_management_enable_and_invocation_clients_receive_host_config(tmp_path, monkeypatch):
    service = installed_runtime_plugin(tmp_path)
    owner = service.context.owner
    config = _deployment_config(tmp_path, process_sandbox=False)
    built = plugin_management_context(owner, home_paths_with_owner(home_paths(tmp_path / "home"), owner), config,
                                      service.context.threads, actor_id="tester", channel="chat",
                                      conversation_id="session", is_admin=True)
    assert built.config is config
    service = PluginManagement(replace(service.context, legacy_sandbox_default=False, config=built.config))
    initialize, received = PluginMCPClient.__init__, []

    def observe(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        received.append(kwargs.get("config"))

    monkeypatch.setattr(PluginMCPClient, "__init__", observe)
    enable_with_confirmation(service, "sample-peek")
    assert received and all(item is config for item in received), received
    candidates = len(received)
    input_file = tmp_path / "input.txt"
    input_file.write_text("plugin native result", encoding="utf-8")
    result = service.command(f'/plugins@sample-peek read "{input_file}"', revision=service.catalog().revision,
                             request_id="business",
                             request_permission=lambda value, **_: {"permission_id": value["permission_id"],
                                                                    "decision": "approved"})
    assert result["state"] == "succeeded" and "plugin native result" in result["message"], result
    assert len(received) > candidates and all(item is config for item in received), received
