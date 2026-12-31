"""监护启动前复核选中的真实配置与 Gateway 目录，错误时不创建子进程。"""
import json
import os
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.agent.gateway_parts.daemon_control import RunningPidReport
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.cli import common


@pytest.fixture
def startup(tmp_path, monkeypatch):
    path = tmp_path / "selected.yaml"
    home, workspace = tmp_path / "home", tmp_path / "service"
    raw = f'model_backend: echo\nmy_agent_home: "{home}"\ngateway_workspace: "{workspace}"\n'
    path.write_text(raw)
    args = Namespace(config=path, workspace_root="")
    selected = common.frozen_gateway_arguments(args)
    agent = SimpleNamespace(config=selected._gateway_frozen_config, home_paths=home_paths(home))
    supervisor = sv.GatewaySupervisor(str(path), agent=agent)
    supervisor._paths = common.cold_gateway_paths(selected)
    spawn = Mock(return_value=SimpleNamespace(pid=os.getpid()))
    monkeypatch.setattr(sv, "get_running_pid_report", lambda *a, **kw: RunningPidReport(None))
    monkeypatch.setattr(sv, "_spawn_gateway_process", spawn)
    monkeypatch.setattr(sv, "_wait_for_gateway_start", lambda *a: None)
    return supervisor, spawn, path, raw, home, workspace


@pytest.mark.parametrize("changed", ["", "my_agent_home", "gateway_workspace"])
def test_public_start_requires_original_config_home_and_workspace(tmp_path, startup, changed):
    supervisor, spawn, path, raw, home, workspace = startup
    if changed:
        original = home if changed == "my_agent_home" else workspace
        path.write_text(raw.replace(str(original), str(tmp_path / "changed")))
    assert sv.start_gateway(supervisor) is None
    if changed:
        spawn.assert_not_called()
    else:
        spawn.assert_called_once()


@pytest.mark.parametrize("retired", [False, True])
def test_supervisor_checks_disk_source_before_spawning_and_opening_gateway_log(startup, retired, capsys):
    supervisor, spawn, *_ = startup
    paths = supervisor._paths
    paths.root.mkdir(parents=True)
    state = {"status": "stopped", "pid": 1234}
    if retired:
        state.update(c_run_id="retired-generation", worker_count=2)
    paths.state.write_text(json.dumps(state))
    before = paths.state.read_bytes()

    assert sv.start_gateway(supervisor) is None
    assert paths.state.read_bytes() == before
    assert not paths.log.exists()
    if retired:
        spawn.assert_not_called()
        assert "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED" in capsys.readouterr().out
    else:
        spawn.assert_called_once()
