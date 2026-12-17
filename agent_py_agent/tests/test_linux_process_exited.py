"""只给判活入口注入同一份进程表、出生值和信号替身，不接触真实进程。"""
from __future__ import annotations

import errno
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common import heartbeat, process_identity
from agent_py_agent.agent.gateway_parts import daemon_control, daemon_metadata
from agent_py_agent.agent.runtime_db import operations
from agent_py_agent.agent.scheduler import repository
from agent_py_agent.agent.workflows import concurrency_policy


def _stat(state="Z", *, threads=1, pid=123, comm="worker", ppid=1):
    # stat 3～22 列：第 20 列是线程数，第 22 列是出生 ticks。
    return f"{pid} ({comm}) {state} {ppid} 2 3 0 -1 0 0 0 0 0 0 0 0 0 20 -2 {threads} 0 456\n"


@pytest.fixture
def probe(monkeypatch):
    fake = SimpleNamespace(platform="linux", record=_stat(), birth=456, kill=Mock())

    def read_stat(path, **kwargs):
        assert path == "/proc/123/stat"
        return StringIO(fake.record)

    fake.open = Mock(side_effect=read_stat)
    monkeypatch.setattr(process_identity, "sys", fake)
    monkeypatch.setattr(process_identity, "open", fake.open, raising=False)
    return fake


@pytest.mark.parametrize("record", [
    _stat(), _stat("X"), _stat("X", threads=0, ppid=0), _stat(comm="a) S (b"),
])
def test_confirmed_exit(probe, record):
    probe.record = record
    assert process_identity.linux_process_exited(123) is True
    probe.open.assert_called_once()


@pytest.mark.parametrize("record", [
    _stat(threads=3), _stat("S"), _stat("R"), _stat("D"), _stat("?"),
    _stat(pid=1234), _stat(pid="0123"), _stat("S", comm="a) Z (b"),
    "123 (worker) Z 1 2 3", _stat().replace(") Z", ")Z"), _stat("ZZ"),
    _stat(ppid=-1), _stat(ppid="x"), _stat(ppid="１"), _stat(threads="?"),
    _stat(threads=-1), _stat(threads="1.0"), _stat().replace("20 -2", "bad -2"),
])
def test_no_confirmation(probe, record):
    probe.record = record
    assert process_identity.linux_process_exited(123) is False


@pytest.mark.parametrize("pid", [True, 0, -1, "123"])
def test_invalid_pid_never_opens_stat(probe, pid):
    assert process_identity.linux_process_exited(pid) is False
    probe.open.assert_not_called()


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, OSError])
def test_read_failure_is_not_death(probe, error):
    probe.open.side_effect = error
    assert process_identity.linux_process_exited(123) is False


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_only_linux_opens_stat(probe, platform):
    probe.platform = platform
    assert process_identity.linux_process_exited(123) is False
    probe.open.assert_not_called()


@pytest.fixture
def sites(probe, monkeypatch):
    probe.os = SimpleNamespace(name="posix", kill=probe.kill)
    for module in (daemon_control, daemon_metadata, operations, repository, concurrency_policy):
        monkeypatch.setattr(module, "os", probe.os)
    for module in (daemon_control, daemon_metadata, concurrency_policy):
        monkeypatch.setattr(module, "process_host_id", lambda: "fixture")
    for module in (daemon_control, daemon_metadata):
        monkeypatch.setattr(module, "_process_start_observation", lambda pid, start: probe.birth)
    for module in (operations, repository):
        monkeypatch.setattr(module, "process_start_time", lambda pid: probe.birth)
    monkeypatch.setattr(concurrency_policy, "sys", probe)
    monkeypatch.setattr(concurrency_policy, "process_birth", lambda pid: probe.birth)
    # 首探返回否；只让待验证的二探实际查这份替身表。
    monkeypatch.setattr(daemon_control, "_is_pid_alive", lambda pid: False)
    return probe


def _identity():
    return {"host_id": "fixture", "pid": 123, "start_time": 456}


def _gateway():
    return daemon_control.check_running_pid_record(_identity())


def _lease():
    return daemon_metadata.process_identity_is_live(_identity())


def _holder():
    return operations.holder_is_alive(123, "456")


def _runner():
    return repository._runner_liveness({"runner_pid": 123, "runner_start_time": "456"})


def _workflow():
    return concurrency_policy._identity_live(
        {"host_id": "fixture", "source": "kernel:linux", "pid": 123, "birth": 456}
    )


@pytest.mark.parametrize("observe,alive,dead", [
    pytest.param(_gateway, daemon_control.RunningPidReport(123, process_identity=_identity()),
                 daemon_control.RunningPidReport(None), id="01-pid"),
    pytest.param(_lease, True, False, id="02-lease"),
    pytest.param(_holder, True, False, id="03-holder"),
    pytest.param(_runner, "alive", "dead", id="04-runner"),
    pytest.param(_workflow, True, False, id="06-workflow"),
])
@pytest.mark.parametrize("record,exited", [
    pytest.param(_stat(), True, id="exited"),
    pytest.param(_stat(threads=3), False, id="leader"),
    pytest.param(_stat("R"), False, id="running"),
])
def test_matching_birth(sites, observe, alive, dead, record, exited):
    sites.record = record
    assert observe() == (dead if exited else alive)
    sites.kill.assert_called_once_with(123, 0)


def test_unreadable_stat_keeps_birth_check(sites):
    sites.open.side_effect = FileNotFoundError
    assert _gateway().pid == 123
    assert (_lease(), _holder(), _runner(), _workflow()) == (True, True, "alive", True)
    sites.birth = 457
    assert _gateway() == daemon_control.RunningPidReport(None)
    assert (_lease(), _holder(), _runner(), _workflow()) == (False, False, "dead", False)
    sites.birth = None
    assert _gateway() == daemon_control.RunningPidReport(123)
    assert (_lease(), _holder(), _runner(), _workflow()) == (None, True, "unverifiable", None)


def test_denied_probe_never_consults_stat(sites):
    sites.kill.side_effect = PermissionError(errno.EPERM, "denied")
    assert _gateway().load_error["reason"] == "liveness_unverifiable"
    assert (_lease(), _holder(), _runner(), _workflow()) == (True, True, "alive", None)
    sites.birth = 457
    assert _lease() is False
    sites.open.assert_not_called()


def test_other_probe_errors_keep_their_own_answers(sites):
    sites.kill.side_effect = OSError(errno.EIO, "error")
    assert _gateway().load_error["reason"] == "liveness_unverifiable"
    assert (_lease(), _holder(), _runner(), _workflow()) == (None, False, "unverifiable", None)
    sites.kill.side_effect = ProcessLookupError(errno.ESRCH, "absent")
    assert _gateway() == daemon_control.RunningPidReport(None)
    assert (_lease(), _holder(), _runner(), _workflow()) == (False, False, "dead", False)
    sites.open.assert_not_called()


def test_foreign_identity_never_probes(sites, monkeypatch):
    for module in (daemon_control, daemon_metadata, concurrency_policy):
        monkeypatch.setattr(module, "process_host_id", lambda: "other")
    assert _gateway().load_error["reason"] == "foreign_host"
    assert _lease() is None and _workflow() is None
    sites.kill.assert_not_called()
    sites.open.assert_not_called()


def test_windows_does_not_probe_posix(sites, monkeypatch):
    sites.os.name = "nt"
    sites.platform = "win32"
    monkeypatch.setattr(heartbeat, "windows_process_alive", lambda pid: True)
    assert _gateway() == daemon_control.RunningPidReport(None)
    assert (_lease(), _holder(), _runner(), _workflow()) == (True, True, "alive", None)
    sites.kill.assert_not_called()
    sites.open.assert_not_called()


def test_alive_first_probe_skips_recheck(sites, monkeypatch):
    monkeypatch.setattr(daemon_control, "_is_pid_alive", lambda pid: True)
    assert _gateway() == daemon_control.RunningPidReport(123, process_identity=_identity())
    sites.kill.assert_not_called()
    sites.open.assert_not_called()
