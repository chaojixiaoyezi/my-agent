"""监护者从原配置启动，并以自己持有的子进程和出生身份确认退出。"""
import copy
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.agent.gateway_parts.daemon_control import RunningPidReport
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    home = tmp_path / "home"
    config = tmp_path / "agent.yaml"
    config.write_text(f'model_backend: echo\nmy_agent_home: "{home}"\ngateway_workspace: "{paths.root}"\n')
    agent = SimpleNamespace(config=SimpleNamespace(config_path=str(config)), home_paths=SimpleNamespace(root=home))
    instance = sv.GatewaySupervisor(str(config), agent=agent)
    instance._paths = paths
    monkeypatch.setattr(sv, 'get_running_pid_report', lambda *a, **kw: RunningPidReport(None))
    return instance


@pytest.mark.parametrize("fault", ["missing", "symlink", "gateway_changed", "read_changed"])
def test_uncertain_configuration_does_not_spawn(supervisor, tmp_path, monkeypatch, fault):
    config = tmp_path / "agent.yaml"
    if fault == "missing":
        config.unlink()
    elif fault == "symlink":
        original = config.rename(tmp_path / "original.yaml")
        config.symlink_to(original)
    elif fault == "gateway_changed":
        config.write_text(f'gateway_workspace: "{tmp_path / "other"}"\n')
    else:
        original = sv._configuration_bytes
        def replace_after_read(instance):
            raw = original(instance)
            config.write_bytes(raw + b"# changed during start\n")
            return raw
        monkeypatch.setattr(sv, "_configuration_bytes", replace_after_read)
    monkeypatch.setattr(sv, "_spawn_gateway_process", lambda *a: pytest.fail("uncertain startup spawned a child"))
    assert sv.start_gateway(supervisor) is None


def test_fresh_start_uses_public_gateway_cli(supervisor, monkeypatch):
    seen = []
    process = SimpleNamespace(pid=os.getpid())
    monkeypatch.setattr(sv, "_spawn_gateway_process", lambda sup, argv, *args: seen.append(argv) or process)
    monkeypatch.setattr(sv, "_wait_for_gateway_start", lambda sup, child: 777 if child is process else None)
    assert sv.start_gateway(supervisor) == 777
    assert json.loads(supervisor._paths.pid.read_bytes())["status"] == "starting"
    assert seen == [[sys.executable, "-m", "agent_py_agent", "--config", supervisor.config_path, "gateway", "run"]]


def test_stop_refuses_replacement_pid_record(supervisor, monkeypatch):
    original = {"host_id": "synthetic-host", "pid": 51001, "start_time": "first"}
    write_json_file_atomic(supervisor._paths.pid, {**original, "start_time": "second", "kind": "my-agent-gateway"})
    monkeypatch.setattr(sv, "get_running_pid_report", lambda *a, **kw: RunningPidReport(original["pid"]))
    monkeypatch.setattr(sv, "_write_supervisor_stop_request", lambda *a: pytest.fail("replacement received a stop request"))
    monkeypatch.setattr(sv, "terminate_pid", lambda *a: pytest.fail("replacement received a signal"))
    assert not sv.stop_gateway(supervisor, expected_identity=original)


def _waiting_child(code=0):
    # 由父进程关管道明确退出，取出生身份时不依赖调度时机。
    return subprocess.Popen(
        [sys.executable, "-B", "-c", f"import sys; sys.stdin.buffer.read(); raise SystemExit({code})"],
        stdin=subprocess.PIPE,
    )


@pytest.mark.parametrize('code', [0, 3])
@pytest.mark.skipif(os.name != "posix", reason="POSIX zombie and kill(0) semantics")
def test_original_child_wait_reaps_exit_instead_of_kill0_liveness(tmp_path, code):
    from agent_py_agent.agent.tooling.process_registry import observe_owned_posix_root

    process = _waiting_child(code)
    agent = SimpleNamespace(config=SimpleNamespace(config_path=str(tmp_path/'unused.yaml')))
    supervisor = sv.GatewaySupervisor(str(tmp_path/'unused.yaml'), agent=agent)
    sv.retain_spawned_gateway(supervisor, process)
    child = supervisor._gateway_child
    try:
        process.stdin.close()
        deadline = time.monotonic()+5
        while observe_owned_posix_root(process) is not True:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        os.kill(process.pid, 0)
        # b9f27025d 起 Linux 还会核对 /proc 的退出证据；其他 POSIX 仍只看 kill(0)。
        # 观察退出不代替父进程回收，后面仍须由原 Popen 取回真实退出码。
        expected_exit = sys.platform.startswith("linux")
        assert sv.wait_for_pid_exit(process.pid, 0) is expected_exit
        assert child.process is process and process.returncode is None
        assert sv.wait_spawned_gateway_exit(supervisor, process.pid, child.identity, 1) is True
        assert process.returncode == code
        assert daemon_metadata.process_identity_is_live(child.identity) is False
    finally:
        process.stdin.close()
        process.wait(timeout=5)


@pytest.mark.parametrize('fault', ['other_process', 'copied_record', 'wrong_identity', 'timeout'])
def test_original_child_reference_and_birth_are_not_replaceable(tmp_path, fault):
    process = _waiting_child()
    other = _waiting_child()
    agent = SimpleNamespace(config=SimpleNamespace(config_path=str(tmp_path/'unused.yaml')))
    supervisor = sv.GatewaySupervisor(str(tmp_path/'unused.yaml'), agent=agent)
    sv.retain_spawned_gateway(supervisor, process)
    child = supervisor._gateway_child
    try:
        if fault == 'other_process':
            with pytest.raises(ValueError):
                sv.require_ready_child(supervisor, other, child.identity)
            assert sv.wait_spawned_gateway_exit(supervisor, other.pid, child.identity, 0) is None
        elif fault == 'copied_record':
            supervisor._gateway_child = copy.copy(child)
            with pytest.raises(ValueError):
                sv.require_ready_child(supervisor, process, child.identity)
            assert sv.wait_spawned_gateway_exit(supervisor, process.pid, child.identity, 0) is None
        elif fault == 'wrong_identity':
            wrong = {**child.identity, 'start_time': 'wrong-birth'}
            with pytest.raises(ValueError):
                sv.require_ready_child(supervisor, process, wrong)
            assert sv.wait_spawned_gateway_exit(supervisor, process.pid, wrong, 0) is None
        else:
            sv.require_ready_child(supervisor, process, child.identity)
            assert sv.wait_spawned_gateway_exit(supervisor, process.pid, child.identity, 0) is False
            assert supervisor._gateway_child is child and child.process is process
    finally:
        process.stdin.close()
        other.stdin.close()
        process.wait(timeout=5)
        other.wait(timeout=5)


def test_spawned_child_is_retained_even_when_readiness_times_out(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path/'fresh')
    paths.root.mkdir()
    config = tmp_path/'agent.yaml'
    home = tmp_path/'home'
    config.write_text(f'model_backend: echo\nmy_agent_home: "{home}"\ngateway_workspace: "{paths.root}"\n')
    agent = SimpleNamespace(config=SimpleNamespace(config_path=str(config)), home_paths=SimpleNamespace(root=home))
    supervisor = sv.GatewaySupervisor(str(config), agent=agent)
    supervisor._paths = paths
    process = _waiting_child()
    monkeypatch.setattr(sv, 'get_running_pid_report', lambda *a, **kw: RunningPidReport(None))
    monkeypatch.setattr(sv, '_spawn_gateway_process', lambda *a: process)
    monkeypatch.setattr(sv, '_wait_for_gateway_start', lambda *a: None)
    try:
        assert sv.start_gateway(supervisor) is None
        child = getattr(supervisor, '_gateway_child', None)
        assert child is not None and child.process is process
        assert child is supervisor._gateway_child_origin
    finally:
        process.stdin.close()
        process.wait(timeout=5)
