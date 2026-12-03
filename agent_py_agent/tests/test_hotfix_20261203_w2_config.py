"""后台回收与重启交接读取实际部署配置。"""

from agent_py_agent.agent.gateway_parts.restart_service import restart_budget_options
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry


def test_hotfix_deployment_values_are_loaded_and_applied(tmp_path):
    path = tmp_path / "agent_config.yaml"
    path.write_text(
        "owner_heap_trim_full_gc: true\n"
        "owner_heap_trim_max_duty_ratio: 0.25\n"
        "gateway_restart_handover_timeout_seconds: 12.5\n"
    )
    config = load_config(path)
    assert config.owner_heap_trim_full_gc is True
    assert config.owner_heap_trim_max_duty_ratio == 0.25
    assert restart_budget_options(config)["handover_timeout_seconds"] == 12.5
    registry = parameter_registry()
    for key in ("owner_heap_trim_full_gc", "owner_heap_trim_max_duty_ratio", "gateway_restart_handover_timeout_seconds"):
        assert registry[key].description
        assert not registry[key].writable


def test_hotfix_deployment_values_fall_back_to_bounded_defaults(tmp_path):
    path = tmp_path / "agent_config.yaml"
    path.write_text("owner_heap_trim_max_duty_ratio: 2\ngateway_restart_handover_timeout_seconds: 60\n")
    config = load_config(path)
    defaults = AgentConfig()
    assert config.owner_heap_trim_max_duty_ratio == defaults.owner_heap_trim_max_duty_ratio
    assert config.gateway_restart_handover_timeout_seconds == defaults.gateway_restart_handover_timeout_seconds


def test_legacy_force_key_is_ignored_without_relaxing_the_handover(tmp_path):
    path = tmp_path / "agent_config.yaml"
    path.write_text("gateway_restart_force_on_drain_timeout: true\n")
    config = load_config(path)
    assert "gateway_restart_force_on_drain_timeout" not in parameter_registry()
    assert any("gateway_restart_force_on_drain_timeout" in message for message in config.config_warnings)
    assert restart_budget_options(config)["handover_timeout_seconds"] == AgentConfig().gateway_restart_handover_timeout_seconds
