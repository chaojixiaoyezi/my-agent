"""C 冷组合冻结同次规范 home；普通 CLI 继续原环境解析合同。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.user_space.home_root import configured_home_root
from agent_py_agent.cli import common


# LLM: 测试只创建显式tmp配置；参数是否省略home用于重现原环境选源，不读日常home或构造业务Agent。
# 函数用途: 构造空home配置，确保实际home来自本测试显式设置的环境。
def _args(tmp_path, *, empty_field=False):
    path = tmp_path / "minimal.yaml"
    path.write_text(('my_agent_home: ""\n' if empty_field else "")
                    + "model_backend: echo\nenable_plugins: false\nenable_subagents: false\n")
    return SimpleNamespace(config=str(path), workspace_root="")


def test_ordinary_cli_still_resolves_environment_at_its_original_call_boundary(tmp_path, monkeypatch):
    original = (tmp_path / "original-home").resolve()
    later = (tmp_path / "later-home").resolve()
    args = _args(tmp_path)
    monkeypatch.setenv("MY_AGENT_HOME", str(original))
    first, first_roots = common.agent_configuration(args)
    monkeypatch.setenv("MY_AGENT_HOME", str(later))
    second, second_roots = common.agent_configuration(args)
    assert first.my_agent_home == second.my_agent_home == ""
    assert first_roots[0].is_relative_to(original)
    assert second_roots[0].is_relative_to(later)
    assert not original.exists() and not later.exists()


def test_user_yaml_cannot_supply_internal_home_snapshot(tmp_path, monkeypatch):
    from dataclasses import fields

    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.settings.config_sources import public_config_keys
    from agent_py_agent.agent.settings.parameter_registry import parameter_registry

    snapshot = next(item for item in fields(AgentConfig) if item.name == "host_home_snapshot")
    assert snapshot.metadata["host_only"] is True
    assert "host_home_snapshot" not in public_config_keys(AgentConfig)
    assert "host_home_snapshot" not in parameter_registry()
    selected = (tmp_path / "selected-home").resolve()
    monkeypatch.setenv("MY_AGENT_HOME", str(selected))
    args = _args(tmp_path)
    with Path(args.config).open("a") as stream:
        stream.write('host_home_snapshot: {root: "foreign", configured_value: "foreign"}\n')
    config, roots = common.agent_configuration(args)
    assert config.host_home_snapshot is None
    assert configured_home_root(config) == str(selected)
    assert roots[0].is_relative_to(selected)
    assert any("host_home_snapshot" in warning for warning in config.config_warnings)
    assert not selected.exists()
