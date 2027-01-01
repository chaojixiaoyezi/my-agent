"""在系统服务里用命令启动或重启网关时，请活着的值守程序来起：服务一结束，系统会清掉里面的所有进程。"""
import json
import os
import threading
import time
from argparse import Namespace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import gateway_process, gateway_start_command
from agent_py_agent.cli.common import make_lightweight_cli_agent_context


@pytest.fixture
def case(tmp_path, monkeypatch):
    """本测试进程扮演值守程序；真正起网关的两处都只记下来。"""
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    config = tmp_path / "chosen.yaml"
    config.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "home"}"\n')
    agent = make_lightweight_cli_agent_context(Namespace(config=config))
    supervisor = sv.GatewaySupervisor(str(config), agent=agent)
    supervisor._paths = paths
    monkeypatch.setattr(sv.signal, "signal", lambda *_: None)
    sv._prepare_supervisor_run(supervisor, paths.supervisor_pid)
    own = []

    def spawn(*_args, **_kwargs):
        own.append(True)
        raise InterruptedError("命令自己起网关")

    monkeypatch.setattr(gateway_start_command, "_runs_inside_a_service", lambda: True)
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda _: paths)
    monkeypatch.setattr(gateway_process, "_spawn_gateway_process", spawn)
    monkeypatch.setattr(gateway_process, "_wait_for_gateway_start_ready", lambda *_a, **_k: True)
    return SimpleNamespace(paths=paths, supervisor=supervisor, own=own,
                           args=Namespace(config=config, force=False, timeout=1, ready_timeout=None))


def _gateway_appears(paths):
    paths.pid.write_text(json.dumps({**build_process_identity(os.getppid()), "kind": "my-agent-gateway", "status": "starting"}))


@pytest.mark.parametrize("command", [gateway_process.cmd_gateway_start, gateway_process.cmd_gateway_restart])
def test_a_living_supervisor_starts_the_gateway_for_the_command(case, monkeypatch, capsys, command):
    started = []
    monkeypatch.setattr(case.supervisor, "_start_gateway", lambda: started.append(True) or _gateway_appears(case.paths))
    loop = threading.Thread(target=sv._monitor_until_stopped, args=(case.supervisor,))
    loop.start()
    try:
        assert command(case.args) == 0
    finally:
        case.supervisor._stop_requested = True
        loop.join()
    assert started == [True] and case.own == []
    assert f"gateway starting pid={os.getppid()}" in capsys.readouterr().out
    assert not case.paths.start_request.exists()


@pytest.mark.parametrize("why", ["terminal", "older_version", "other_config", "maintenance", "gone", "no_answer"])
def test_the_command_starts_it_itself_when_the_supervisor_does_not(case, monkeypatch, why):
    record = json.loads(case.paths.supervisor_pid.read_bytes())
    if why == "terminal":
        monkeypatch.setattr(gateway_start_command, "_runs_inside_a_service", lambda: False)
    elif why == "older_version":
        record.pop("takes_start_request_for")
    elif why == "other_config":
        record["takes_start_request_for"] = str(case.paths.root / "other.yaml")
    elif why == "maintenance":
        case.paths.maintenance_lock.write_text(json.dumps({"expires_at": time.time() + 60}))
    elif why == "gone":
        record["start_time"] = "before the reboot"
    else:
        monkeypatch.setattr(gateway_start_command, "_SUPERVISOR_ANSWER_SECONDS", 0.3)
    case.paths.supervisor_pid.write_text(json.dumps(record))
    with pytest.raises(InterruptedError):
        gateway_process.cmd_gateway_start(case.args)
    assert case.own == [True] and not case.paths.start_request.exists()


@pytest.mark.parametrize("groups, inside", [
    ("0::/user.slice/user-600.slice/user@600.service/app.slice/run-u12.service\n", True),
    ("0::/user.slice/user-600.slice/user@600.service/app.slice/job.service/tools\n", True),
    ("0::/user.slice/user-600.slice/session-5.scope\n", False),
    ("0::/user.slice/user-600.slice/user@600.service/init.scope\n", False),
    ("0::/\n", False),
], ids=["transient", "below_a_service", "login", "manager", "container"])
def test_only_a_service_takes_its_processes_along(monkeypatch, groups, inside):
    monkeypatch.setattr(gateway_start_command.Path, "read_text", lambda *_a, **_k: groups)
    assert gateway_start_command._runs_inside_a_service() is inside


def test_a_request_that_came_too_late_starts_nothing(case, monkeypatch):
    monkeypatch.setattr(case.supervisor, "_is_gateway_healthy", lambda **_k: True)
    monkeypatch.setattr(case.supervisor, "_start_gateway", lambda: pytest.fail("网关已经在了"))
    case.paths.start_request.write_text("")
    loop = threading.Thread(target=sv._monitor_until_stopped, args=(case.supervisor,))
    loop.start()
    deadline = time.monotonic() + 10
    while case.paths.start_request.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    case.supervisor._stop_requested = True
    loop.join()
    assert not case.paths.start_request.exists()
