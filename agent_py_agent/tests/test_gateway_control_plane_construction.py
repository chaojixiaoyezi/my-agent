"""C 与原 CLI 共用实际配置/工作区解析；不启动 C/W 进程或模型。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.cli import common


@pytest.fixture
def case(tmp_path, monkeypatch):
    home = (tmp_path / "explicit-home").resolve()
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    assert home != (Path.home() / ".my-agent").resolve()
    config_path = tmp_path / "synthetic.yaml"
    config_path.write_text(f'my_agent_home: "{home}"\nmodel_backend: echo\nenable_plugins: false\nenable_subagents: false\n')
    args = SimpleNamespace(config=str(config_path), workspace_root="")
    return home, args


# LLM: 此factory只记录原CLI实际交给SimpleAgent的构造参数，不充当Agent或运行任何业务。
# 函数用途: 比较C冷准备与普通CLI共同使用的配置和constructor root。
def _record_agent(monkeypatch):
    calls = []
    def factory(config, root, *, workspace_roots):
        result = SimpleNamespace(config=config, root=root, workspace_roots=workspace_roots)
        calls.append(result)
        return result
    monkeypatch.setattr(common, "SimpleAgent", factory)
    return calls


def test_common_configuration_and_make_agent_use_identical_owner_roots(case, monkeypatch):
    home, args = case
    config, roots = common.agent_configuration(args)
    calls = _record_agent(monkeypatch)
    agent = common.make_agent(args)
    assert config.my_agent_home == agent.config.my_agent_home == str(home)
    assert roots == agent.workspace_roots and roots[0] == agent.root
    assert roots[0].is_relative_to(home)
    assert len(calls) == 1 and not home.exists()
