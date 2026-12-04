from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import applied_value, parameter_registry

_GIB = 1024**3
_KEY = "gateway_subprocess_concurrency"


@pytest.mark.parametrize(
    ("visible_bytes", "requested", "effective", "reason", "expanded"),
    [
        (128 * _GIB, 0, 18, "cpu", False),
        (128 * _GIB, 30, 30, "explicit", True),
        (8_214_757_376, 30, 12, "memory", False),
        (8_214_757_376, 5, 5, "explicit", False),
        (0, 30, 18, "memory_unknown", False),
        (0, 5, 5, "explicit", False),
    ],
)
def test_tool_gate_uses_frozen_startup_setting_and_existing_memory_ceiling(
    monkeypatch, visible_bytes, requested, effective, reason, expanded
):
    monkeypatch.setattr(capacity_profile, "_PROFILE", {
        "inputs": {"memory": {"bytes": visible_bytes}, "nofile": {"usable": 8192}},
        "derived": capacity_profile.derive_capacity(18, visible_bytes, 8192),
    })
    monkeypatch.setattr(subprocess_admission, "_global_gate", None)
    config = AgentConfig(gateway_subprocess_concurrency=requested)
    capacity_profile.record_config_capacity(AgentConfig())
    runner_before = capacity_profile.runner_inflight_capacity()
    monkeypatch.setattr(subprocess_admission.health_metrics, "register_health_provider", lambda *_: None)
    capacity_profile.record_config_capacity(config)
    gate = subprocess_admission.global_subprocess_admission()

    assert gate.snapshot()["capacity"] == effective
    assert capacity_profile.capacity_profile_status()["keys"][_KEY] == {
        "requested": requested,
        "effective": effective,
        "source": "explicit" if requested else "auto",
        "reason": reason,
    }
    assert applied_value(_KEY, config)[0] == effective
    assert capacity_profile.runner_inflight_capacity() == runner_before
    calls = []
    monkeypatch.setattr(subprocess_admission.memory_headroom, "foreground_memory_headroom_low",
                        lambda: calls.append(True) or True)
    assert gate._memory_low() is expanded
    assert calls == ([True] if expanded else [])


def test_tool_gate_setting_is_deployment_only(tmp_path):
    config = AgentConfig()
    parameter = parameter_registry()[_KEY]
    assert getattr(config, _KEY) == parameter.default == 0
    assert parameter.tier == "deployment"
    assert not parameter.writable
    path = tmp_path / "agent_config.yaml"
    path.write_text(f"{_KEY}: 30\n", encoding="utf-8")
    assert load_config(path).gateway_subprocess_concurrency == 30
    for value in (-1, True, 2.5, float("inf")):
        with pytest.raises(ValueError, match=_KEY):
            AgentConfig(gateway_subprocess_concurrency=value)



def test_expanded_gate_reuses_memory_backpressure_without_losing_queued_cancellation(monkeypatch):
    class Cancelled(Exception):
        pass

    def cancel_on_queue():
        raise Cancelled

    visible_bytes = 128 * _GIB
    monkeypatch.setattr(capacity_profile, "_PROFILE", {
        "inputs": {"memory": {"bytes": visible_bytes}, "nofile": {"usable": 8192}},
        "derived": capacity_profile.derive_capacity(18, visible_bytes, 8192),
    })
    monkeypatch.setattr(capacity_profile, "is_gateway_hosted", lambda: True)
    monkeypatch.setattr(subprocess_admission, "_global_gate", None)
    monkeypatch.setattr(subprocess_admission.health_metrics, "register_health_provider", lambda *_: None)
    monkeypatch.setattr(subprocess_admission.memory_headroom, "foreground_memory_headroom_low", lambda: True)
    capacity_profile.record_config_capacity(AgentConfig(gateway_subprocess_concurrency=30))
    gate = subprocess_admission.global_subprocess_admission()

    def request_and_release(owner, **kwargs):
        lease = gate.acquire(owner, **kwargs)
        gate.release(lease)

    lease = gate.acquire("local/first")
    try:
        with ThreadPoolExecutor(max_workers=1) as other:
            request = other.submit(request_and_release, "local/second", on_queued=cancel_on_queue, timeout_seconds=1)
            with pytest.raises(Cancelled):
                request.result(timeout=2)
            assert gate.snapshot()["waiting"] == 0
            monkeypatch.setattr(subprocess_admission.memory_headroom, "foreground_memory_headroom_low", lambda: False)
            other.submit(request_and_release, "local/second", timeout_seconds=1).result(timeout=2)
    finally:
        gate.release(lease)
    assert gate.snapshot()["active"] == 0



def test_low_memory_waits_for_last_unconfirmed_physical_exit(monkeypatch):
    monkeypatch.setattr(capacity_profile, "is_gateway_hosted", lambda: True)
    gate = subprocess_admission.SubprocessAdmissionGate(capacity=2, memory_headroom_low=lambda: True)
    retained = gate.acquire("local/first")
    gate.release(retained, exit_confirmed=False)
    queued = Event()

    def request_and_release():
        lease = gate.acquire("local/second", on_queued=queued.set, timeout_seconds=3)
        gate.release(lease)

    with ThreadPoolExecutor(max_workers=1) as other:
        request = other.submit(request_and_release)
        try:
            assert queued.wait(timeout=1)
            snapshot = gate.snapshot()
            assert (snapshot["active"], snapshot["unconfirmed"], snapshot["waiting"]) == (0, 1, 1)
            assert not request.done()
        finally:
            gate.confirm_late_exit(retained)
        request.result(timeout=2)
    snapshot = gate.snapshot()
    assert (snapshot["active"], snapshot["unconfirmed"], snapshot["waiting"]) == (0, 0, 0)
