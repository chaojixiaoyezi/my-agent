"""判活只看同一数字 PID 的成功探测与退出证据，不读真实进程表。"""
from __future__ import annotations

import errno
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import inbox_fairness
from agent_py_agent.agent.local_storage import tool_operations
from agent_py_agent.agent.memory_store import curator_state
from agent_py_agent.agent.subagents.services.persistence import owner_capacity
from agent_py_agent.agent.tooling import process_launch_scope


@pytest.fixture
def probe(monkeypatch):
    fake = SimpleNamespace(name="posix", kill=Mock(), getpid=lambda: 456, exited=True, birth="100")

    def exited(pid):
        fake.kill.assert_called_once_with(pid, 0)
        return fake.exited

    fake.check = Mock(side_effect=exited)
    for site in (owner_capacity, inbox_fairness, process_launch_scope, curator_state, tool_operations):
        monkeypatch.setattr(site, "os", fake)
        monkeypatch.setattr(site, "linux_process_exited", fake.check, raising=False)
    for site in (owner_capacity, inbox_fairness, tool_operations):
        monkeypatch.setattr(site, "process_start_time", lambda pid: fake.birth)
    monkeypatch.setattr(owner_capacity, "_reservation_creator_domain", lambda: "local")
    monkeypatch.setattr(curator_state, "_local_hostname", lambda: "local")
    monkeypatch.setattr(tool_operations, "tool_operation_host_id", lambda: "local")
    return fake


def _creator_gone():
    return owner_capacity._reservation_creator_gone({
        "pid": 123, "creator_domain": "local", "creator_start_time": "100",
    })


def _inbox_gone():
    return inbox_fairness._original_process_is_gone(123, "100")


def _observed_gone():
    return process_launch_scope._observed_pid_gone(123)


def _lease_reclaimable():
    return curator_state.stale_lease_reclaimable({"host": "local", "pid": 123})


def _operation_gone():
    return not tool_operations._pid_exists(123)


@pytest.mark.parametrize("observe", [
    pytest.param(_creator_gone, id="09-creator"),
    pytest.param(_inbox_gone, id="10-inbox"),
    pytest.param(_observed_gone, id="11-observed"),
    pytest.param(_lease_reclaimable, id="12-legacy"),
    pytest.param(_operation_gone, id="13-operation"),
])
@pytest.mark.parametrize("exited", [True, False], ids=["exited", "unconfirmed"])
def test_successful_probe(probe, observe, exited):
    probe.exited = exited
    assert observe() is exited
    probe.kill.assert_called_once_with(123, 0)
    if exited:
        probe.check.assert_called_once_with(123)


@pytest.mark.parametrize("error,gone", [
    (PermissionError(errno.EPERM, "denied"), (False, False, False, False, False)),
    (ProcessLookupError(errno.ESRCH, "absent"), (True, True, True, True, True)),
    (OSError(errno.EIO, "error"), (False, False, False, False, True)),
])
def test_failed_probe_keeps_original_answers(probe, error, gone):
    probe.kill.side_effect = error
    assert (_creator_gone(), _inbox_gone(), _observed_gone(), _lease_reclaimable(), _operation_gone()) == gone
    probe.check.assert_not_called()


def test_reused_pid_keeps_birth_evidence(probe):
    probe.birth = "101"
    probe.exited = False
    assert _creator_gone()
    probe.kill.reset_mock()
    assert _inbox_gone()
    probe.kill.side_effect = PermissionError(errno.EPERM, "denied")
    assert _creator_gone()


def test_unknown_identity_keeps_only_original_absence_fallback(probe, monkeypatch):
    monkeypatch.setattr(curator_state, "process_identity_is_live", lambda identity: None)
    lease = {"host": "local", "pid": 123, "process_identity": {"host_id": "unverified"}}
    assert not curator_state.stale_lease_reclaimable(lease)
    probe.kill.side_effect = ProcessLookupError(errno.ESRCH, "absent")
    assert curator_state.stale_lease_reclaimable(lease)
    probe.check.assert_not_called()


def test_unverified_domain_foreign_host_and_current_pid_stay_protected(probe):
    assert not owner_capacity._reservation_creator_gone({"pid": 123})
    assert not curator_state.stale_lease_reclaimable({"host": "remote", "pid": 123})
    assert not curator_state.stale_lease_reclaimable({"host": "local", "pid": 456})
    holder = {"holder_host": "remote", "holder_pid": 123, "lease_expires_at": 20}
    assert tool_operations._operation_holder_is_live(SimpleNamespace(**holder), 10)
    assert not tool_operations._operation_holder_is_live(SimpleNamespace(**holder), 20)
    probe.kill.assert_not_called()
    probe.check.assert_not_called()
