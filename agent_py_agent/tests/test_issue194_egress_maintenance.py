"""宿主审计的物理维护走基主已准入、已到期的原维护拍。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import egress_audit
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundCommitRefused,
    BackgroundShutdown,
)
from agent_py_agent.agent.gateway_parts import multiprocess_mode
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import OwnerMaintenanceResult
from agent_py_agent.cli import gateway_loops


@pytest.fixture
def scope(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "private-home")
    agent = SimpleNamespace(home_paths=home, config=SimpleNamespace(owner_maintenance_scan_interval_seconds=60))
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda _context: agent)
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.compact_operations.idle_compact_maintenance_tick",
                        lambda *_args, **_kwargs: None)
    control = BackgroundShutdown()
    controller = gateway_loops._GatewayOwnerMaintenanceController(SimpleNamespace(background_shutdown=control))
    return home, controller, control


def _due(*, hold=False):
    return OwnerMaintenanceResult(
        True, "success", SimpleNamespace(legal_hold=hold),
        apply_outcome="applied", epoch=1,
    )


def _tick(controller, *, remaining=10.0):
    reports = []
    controller._maintain_base_owner(200_000, reports, time.monotonic() + remaining)
    return reports


def test_base_due_maintains_existing_host_database_inside_commit_without_deleting_rows(scope, monkeypatch):
    home, controller, control = scope
    store = egress_audit.EgressAuditStore(home.root)
    with monkeypatch.context() as old:
        old.setattr(egress_audit.time, "time", lambda: 1.0)
        for owner in ("local/main", "local/other"):
            store.append_broker_decision(owner_id=owner, decision="allow", code="EGRESS_ALLOWED", policy_mode="allowlist")
    originals = store.page()["entries"]
    assert {row["owner_id"] for row in originals} == {"local/main", "local/other"}
    original_step = egress_audit.EgressAuditStore.maintenance_step
    calls = []

    def maintenance(self, **options):
        assert tuple(control._committing.values()) == ("local/main",)
        calls.append((self.path, options))
        return original_step(self, **options)

    monkeypatch.setattr(egress_audit.EgressAuditStore, "maintenance_step", maintenance)
    report = _due()
    monkeypatch.setattr(gateway_loops, "run_owner_retention_if_due", lambda *_args, **_kwargs: report)
    assert _tick(controller) == [report]
    assert calls == [(store.path, {"owner_id": "local/main"})]
    assert store.page()["entries"] == originals
    assert not control._committing


@pytest.mark.parametrize("case", ["not_due", "carried", "hold", "unknown", "budget", "worker"])
def test_unproven_or_ineligible_base_tick_does_not_maintain(scope, monkeypatch, case):
    _home, controller, _control = scope
    report = _due()
    if case == "not_due":
        report = OwnerMaintenanceResult(False, "not_due")
    elif case == "carried":
        report = OwnerMaintenanceResult(True, "success", apply_outcome="applied", epoch=1, carried=True)
    elif case == "hold":
        report = OwnerMaintenanceResult(True, "success", SimpleNamespace(legal_hold=True),
                                        apply_outcome="legal_hold", epoch=1)
    elif case == "unknown":
        report = OwnerMaintenanceResult(True, "policy_unavailable", apply_outcome="refused", epoch=1)
    elif case == "worker":
        monkeypatch.setattr(multiprocess_mode, "current_worker_partition", lambda: object())

    def forbidden(*_args, **_kwargs):
        pytest.fail("ineligible tick entered shared audit maintenance")

    monkeypatch.setattr(egress_audit.EgressAuditStore, "maintenance_step", forbidden)
    monkeypatch.setattr(gateway_loops, "run_owner_retention_if_due", lambda *_args, **_kwargs: report)
    assert _tick(controller, remaining=-1 if case == "budget" else 10) == [report]


def test_due_does_not_create_an_absent_host_audit_database(scope, monkeypatch):
    home, controller, _control = scope
    report = _due()
    monkeypatch.setattr(gateway_loops, "run_owner_retention_if_due", lambda *_args, **_kwargs: report)
    assert _tick(controller) == [report]
    assert not egress_audit.EgressAuditStore(home.root).path.parent.exists()


def test_draining_cannot_enter_base_retention_or_audit_maintenance(scope, monkeypatch):
    _home, controller, control = scope
    control.stopping = True

    def forbidden(*_args, **_kwargs):
        pytest.fail("draining gateway entered owner or audit maintenance")

    monkeypatch.setattr(egress_audit.EgressAuditStore, "maintenance_step", forbidden)
    monkeypatch.setattr(gateway_loops, "run_owner_retention_if_due", forbidden)
    with pytest.raises(BackgroundCommitRefused):
        _tick(controller)
    assert not control._committing
