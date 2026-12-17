"""进程、时钟和停止请求均为替身；只执行产品的判活、等待和停止分支。"""
from __future__ import annotations

from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common import process_identity
from agent_py_agent.agent.gateway_parts import process_control
from agent_py_agent.cli import adapter_daemon


def _stat(state, comm="worker"):
    return f"123 ({comm}) {state} 1 2 3 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 456\n"


@pytest.fixture
def probe(monkeypatch):
    process = SimpleNamespace(record=_stat("S"), elapsed=0.0, kill=Mock())

    def read_stat(path, **kwargs):
        assert path == "/proc/123/stat"
        return StringIO(process.record)

    def advance(seconds):
        process.elapsed += seconds

    process.open = Mock(side_effect=read_stat)
    clock = SimpleNamespace(monotonic=lambda: process.elapsed, sleep=advance)
    monkeypatch.setattr(process_control, "time", clock)
    monkeypatch.setattr(process_control, "os", SimpleNamespace(name="posix", kill=process.kill))
    monkeypatch.setattr(process_identity, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process_identity, "open", process.open, raising=False)
    return process


@pytest.mark.parametrize("state", ["Z", "X"])
def test_terminal_process_is_gone_even_when_kill_zero_succeeds(probe, state):
    probe.record = _stat(state)
    assert process_control.is_pid_alive(123) is False
    probe.kill.assert_called_once_with(123, 0)
    probe.open.assert_called_once()


@pytest.mark.parametrize("state", ["S", "R", "D"])
def test_running_process_is_alive(probe, state):
    probe.record = _stat(state)
    assert process_control.is_pid_alive(123) is True


def test_parentheses_in_comm_do_not_supply_the_state(probe):
    probe.record = _stat("S", "a) Z (b")
    assert process_control.is_pid_alive(123) is True


@pytest.mark.parametrize("record", [
    "", "123 (worker", "123 worker) Z 1 2", "124 (worker) Z 1 2", "123 (worker)Z 1 2",
    "123 (worker) Z", "123 (worker) X ? 2", _stat("ZZ"), _stat("?"),
])
def test_ambiguous_observation_keeps_kill_zero_answer(probe, record):
    probe.record = record
    assert process_control.is_pid_alive(123) is True


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError, OSError])
def test_unreadable_stat_is_not_proof_of_exit(probe, error):
    probe.open.side_effect = error
    assert process_control.is_pid_alive(123) is True


@pytest.mark.parametrize("error,alive", [(PermissionError, True), (ProcessLookupError, False)])
def test_unsuccessful_kill_zero_never_checks_stat(probe, error, alive):
    probe.kill.side_effect = error
    assert process_control.is_pid_alive(123) is alive
    probe.open.assert_not_called()


def test_darwin_never_opens_stat(probe):
    process_identity.sys.platform = "darwin"
    probe.record = _stat("Z")
    assert process_control.is_pid_alive(123) is True
    probe.kill.assert_called_once_with(123, 0)
    probe.open.assert_not_called()


def test_wait_finishes_as_soon_as_process_becomes_a_zombie(probe):
    probe.open.side_effect = [StringIO(_stat("S")), StringIO(_stat("Z"))]
    assert process_control.wait_for_pid_exit(123, 5.0) is True
    assert probe.open.call_count == 2
    assert 0 < probe.elapsed <= 0.5


def test_adapter_stop_succeeds_without_escalating_after_exit(probe, monkeypatch, tmp_path):
    request = adapter_daemon.AdapterStopRequest(
        SimpleNamespace(stop_timeout=5.0), SimpleNamespace(root=tmp_path), tmp_path / "adapter.pid", 123,
    )

    def request_stop(paths, *, pid):
        assert paths is request.gpaths and pid == request.pid
        probe.record = _stat("Z", "a) S (b")

    terminate, remove = Mock(), Mock()
    monkeypatch.setattr(adapter_daemon, "_write_stop_request", request_stop)
    monkeypatch.setattr(adapter_daemon, "terminate_pid", terminate)
    monkeypatch.setattr(adapter_daemon, "remove_pid_file_if_owned", remove)
    assert process_control.is_pid_alive(request.pid) is True
    assert adapter_daemon.stop_adapter_daemon(request) == 0
    terminate.assert_not_called()
    remove.assert_called_once_with(request.pid_file)
