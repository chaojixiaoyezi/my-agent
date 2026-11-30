"""验证 L2 部署配置从 YAML 到实际路由规划的完整传递。"""
from __future__ import annotations

import ipaddress
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import netns_egress
from agent_py_agent.agent.attempt.egress_broker import plan_sandbox_egress
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.gateway_parts.managed_owner_runtime import managed_owner_config
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.netns_egress_config import (
    NETNS_DEPLOYMENT_KEYS,
    NETNS_LEGACY_ENV,
    NetnsEgressConfig,
    NetnsEgressConfigError,
)
from agent_py_agent.agent.settings.parameter_registry import parameter_registry, running_value
from agent_py_agent.agent.settings.runtime_scope_config import (
    RuntimeConfigLayer,
    RuntimeConfigLayerRequest,
    make_runtime_config_layer,
    merge_runtime_config_layers,
)
from agent_py_agent.agent.settings.user_config_capability import read_config_fact
from agent_py_agent.agent.user_space.owner_policy import owner_egress_record

_DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml"


@pytest.fixture(autouse=True)
def isolate_legacy_settings(monkeypatch):
    for name in (*NETNS_LEGACY_ENV.values(), "MY_AGENT_EGRESS_LAYER"):
        monkeypatch.delenv(name, raising=False)


def test_deployment_yaml_reaches_managed_owner_and_netns_plan(tmp_path, monkeypatch):
    yaml = tmp_path / "agent_config.yaml"
    yaml.write_text(
        "netns_veth_ipv4_pool: 10.33.0.0/16\n"
        "netns_veth_ipv6_pool: fd42:198::/48\n"
        "netns_table_name: custom_egress\n"
        "netns_command_timeout_seconds: 2.5\n"
        "netns_ipv6_enabled: false\n"
        "netns_benchmark_resolution_allowed: false\n"
        "netns_gateway_port_drop_mode: local_only\n"
        f"netns_lease_dir: {tmp_path / 'leases'}\n"
        "netns_audit_flush_max_events: 17\n",
        encoding="utf-8",
    )
    expected = NetnsEgressConfig(
        veth_ipv4_pool="10.33.0.0/16", veth_ipv6_pool="fd42:198::/48", table_name="custom_egress",
        command_timeout_seconds=2.5, ipv6_enabled=False, benchmark_resolution_allowed=False,
        gateway_port_drop_mode="local_only", lease_dir=str(tmp_path / "leases"), audit_flush_max_events=17,
    )
    host = load_config(yaml)
    config = managed_owner_config(tmp_path, SimpleNamespace(owner_id="user"), host)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_id="local/user"), config=config)
    record = owner_egress_record(agent, NetworkEgressPolicy("public_only"))
    assert record["netns_config"] == asdict(expected)
    assert {f"netns_{key}" for key in asdict(expected)} == NETNS_DEPLOYMENT_KEYS
    for field, value in asdict(expected).items():
        key = f"netns_{field}"
        spec = parameter_registry()[key]
        assert spec.tier == "deployment" and spec.effect == "restart_gateway"
        assert not spec.writable and not spec.user_editable
        assert running_value(spec, config) == value
        fact = read_config_fact(key, user_path=yaml, default_path=_DEFAULT_PATH, config=host)
        assert fact["effective"] == value and fact["source"] == "deployment_config"
        assert fact["source_readonly"] is True and fact["boundary_reason"]

    monkeypatch.setenv("MY_AGENT_EGRESS_LAYER", "netns")
    monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_: netns_egress.NetnsEgressReadiness(
        True, "NETNS_READY", "", "/usr/sbin/ip", "/usr/sbin/nft"))
    monkeypatch.setattr(netns_egress, "default_netns_manager", object)
    broker = SimpleNamespace(_gateway_endpoint=lambda: ((8420,), "known"), _resolver=lambda _: ())
    plan = plan_sandbox_egress(record, network_access=True, platform_name="Linux", broker=broker)
    assert plan.network_access and plan.netns_plan is not None
    assert plan.netns_plan.config == expected
    topology = plan.netns_plan.topology
    assert ipaddress.ip_address(topology.host_ipv4) in ipaddress.ip_network(expected.veth_ipv4_pool)
    assert not topology.host_ipv6
    assert netns_egress.netns_status(agent_config=config)["table_name"] == expected.table_name


def test_packaged_defaults_and_legacy_override_provenance(monkeypatch, tmp_path):
    defaults = load_config(_DEFAULT_PATH)
    assert NetnsEgressConfig.from_agent_config(defaults) == NetnsEgressConfig()
    key = "netns_table_name"
    fact = read_config_fact(key, user_path=None, default_path=_DEFAULT_PATH, config=defaults)
    assert fact["source"] == "packaged_default" and fact["user_value"] is None
    lease_dir = str(tmp_path / "legacy-leases")
    overrides = {
        "MY_AGENT_NETNS_VETH_POOL": "10.44.0.0/16",
        "MY_AGENT_NETNS_VETH_V6_POOL": "fd42:199::/48",
        "MY_AGENT_NETNS_TABLE": "legacy",
        "MY_AGENT_NETNS_TIMEOUT_SECONDS": "3.75",
        "MY_AGENT_NETNS_IPV6": "no",
        "MY_AGENT_NETNS_GATEWAY_DROP_MODE": "local_only",
        "MY_AGENT_NETNS_LEASE_DIR": lease_dir,
        "MY_AGENT_NETNS_AUDIT_MAX_EVENTS": "23",
    }
    assert set(overrides) == set(NETNS_LEGACY_ENV.values())
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)
    config = AgentConfig(netns_table_name="configured", netns_benchmark_resolution_allowed=False)
    effective = NetnsEgressConfig.from_agent_config(config)
    assert effective == NetnsEgressConfig(
        "10.44.0.0/16", "fd42:199::/48", "legacy", 3.75, False, False, "local_only", lease_dir, 23,
    )
    fact = read_config_fact(key, user_path=None, default_path=_DEFAULT_PATH, config=config)
    assert (fact["effective"], fact["source"]) == ("legacy", "env:MY_AGENT_NETNS_TABLE")
    monkeypatch.setenv("MY_AGENT_NETNS_IPV6", "invalid")
    assert running_value(parameter_registry()[key], config) == "unknown"
    bad = netns_egress.netns_status(agent_config=config)
    assert not bad["ready"] and bad["code"] == "NETNS_CONFIG_INVALID" and bad["field"] == "MY_AGENT_NETNS_IPV6"


def test_netns_validation_and_scoped_layers_keep_deployment_authority(tmp_path):
    yaml = tmp_path / "agent_config.yaml"
    yaml.write_text("netns_audit_flush_max_events: 0\nnetns_table_name: deployed\n", encoding="utf-8")
    config = load_config(yaml)
    assert config.netns_audit_flush_max_events == NetnsEgressConfig().audit_flush_max_events
    assert any("netns_audit_flush_max_events" in warning for warning in config.config_warnings)
    with pytest.raises(NetnsEgressConfigError, match="audit_flush_max_events"):
        AgentConfig(netns_audit_flush_max_events=0)
    injection = {"netns_table_name": "injected", "max_tokens": 2048}
    normalized = make_runtime_config_layer(RuntimeConfigLayerRequest("owner", "owner", injection, AgentConfig))
    assert "netns_table_name" not in normalized.values
    scoped = merge_runtime_config_layers(config, [RuntimeConfigLayer("run", "run", injection)])
    assert scoped.values["netns_table_name"] == "deployed" and scoped.values["max_tokens"] == 2048


def test_long_configured_table_prefix_preserves_distinct_host_tables():
    config = NetnsEgressConfig(table_name="a" * 32)
    first = netns_egress.allocate_netns_topology(slot_index=1, token="abcdef012345", config=config)
    second = netns_egress.allocate_netns_topology(slot_index=2, token="012345abcdef", config=config)
    assert first.table_name == second.table_name == config.table_name
    assert first.host_table_name != second.host_table_name
    for topology in (first, second):
        assert len(topology.host_table_name) == 32 and topology.host_table_name.endswith(topology.veth_host)
    default = netns_egress.allocate_netns_topology(slot_index=1, token="abcdef012345")
    assert default.host_table_name == f"{default.table_name}_{default.veth_host}"
