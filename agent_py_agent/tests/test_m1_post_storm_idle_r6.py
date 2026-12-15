"""纯取消仍走统一的发现、原调度器与退场车道；资格不代替持久事实。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.gateway_parts.request_worker import _record_active_owner
from agent_py_agent.agent.owner_scoped_pool import (
    ActiveOwnerRegistry,
    OwnerScopedAgentPool,
    discovery_record_scope,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


def _owner(i):
    return OwnerIdentity.provider_user("feishu", f"ou_round_{i}")


def _seed(registry, owners, **extra):
    page = SimpleNamespace(hard_owners=owners, settling_owners=owners, soft_owners=(), **extra)
    with discovery_record_scope():
        return wake.record_discovery_page(registry, page)


def _setup(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(retire.time, "monotonic", lambda: clock.now)
    config = SimpleNamespace(owner_agent_idle_seconds=60)
    pool = OwnerScopedAgentPool(config, tmp_path)
    pool._builder = lambda cfg, root, owner, roots: SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=root / owner.owner_id))
    registry = ActiveOwnerRegistry(max_owners=64)
    supervisor = SimpleNamespace(
        _owner_pool=pool, _registry=registry, _curator_inflight={}, _owner_schedulers={},
        _active_threads_for_owner=lambda identity: False,
    )
    maintenance = retire._OwnerRetireMaintenance(None)
    supervisor._owner_retire_maintenance = maintenance
    return clock, pool, registry, supervisor, maintenance


def test_cold_budget_is_bounded_until_detach_and_close(tmp_path, monkeypatch):
    clock, pool, registry, supervisor, maintenance = _setup(tmp_path, monkeypatch)
    registry._settlement_limit = 8  # 此处固定小池，覆盖排队被新入站打断后仍分批轮转。
    owners = tuple(_owner(i) for i in range(32))
    assert _seed(registry, owners) == 8
    _, _, checks = registry.scheduler_changes(64)
    assert len(checks) == 8
    for owner in checks.values():
        pool.get(owner, touch=False)
    clock.now += 6
    observations = retire._scan_owner_retirement(supervisor, maintenance, 60, clock.now)
    assert len(observations) == 8
    monkeypatch.setattr(wake, "owner_retirement_readiness", lambda *a, **kw: wake.OwnerRetirementState.SETTLED)
    ready, gate, elapsed = retire._verify_owner_retirement(observations, maintenance.kept_until)
    detached = {}
    retire._detach_owner_retirement(supervisor, ready, detached)
    assert not pool.active_count()
    assert not registry.scheduler_changes(64)[2]
    _record_active_owner(SimpleNamespace(_active_owner_registry=registry), owners[-1])
    assert tuple(registry.scheduler_changes(64)[2].values()) == (owners[-1],)
    retire._finish_owner_retirement(supervisor, SimpleNamespace(wait=lambda: None), detached, [0, 0.0],
                                   gate, elapsed, 60, 120, clock.now)
    assert tuple(registry.scheduler_changes(64)[2].values()) == owners[8:16]


def test_only_verified_cold_work_gets_a_short_recheck(tmp_path, monkeypatch):
    clock, pool, registry, supervisor, maintenance = _setup(tmp_path, monkeypatch)
    cold, foreground = _owner(1), _owner(2)
    _seed(registry, (cold, foreground))
    registry.record(foreground)
    for owner in (cold, foreground):
        pool.get(owner, touch=False)
    clock.now += 6
    scan = lambda: retire._scan_owner_retirement(supervisor, maintenance, 60, clock.now)  # noqa: E731
    first = scan()
    assert [row.owner for row in first] == [wake._identity_cursor(cold)]
    monkeypatch.setattr(wake, "owner_retirement_readiness", lambda *a, **kw: wake.OwnerRetirementState.PRESENT)
    assert not retire._verify_owner_retirement(first, maintenance.kept_until)[0]
    clock.now += retire._OWNER_RETIRE_PERIOD_SECONDS
    second = scan()
    assert len(second) == 1
    clock.now += .001
    _record_active_owner(SimpleNamespace(_active_owner_registry=registry), cold)
    assert not retire._detach_owner_retirement(supervisor, second, {})
    assert pool.active_count() == 2 and registry.contains(cold)


@pytest.mark.parametrize("cause", ("wake", "task", "unconfirmed"))
def test_uncertain_recheck_does_not_turn_an_existing_seat_into_activity(tmp_path, monkeypatch, cause):
    first, waiting = _owner(1), _owner(2)
    registry = ActiveOwnerRegistry(max_owners=16)
    registry._settlement_limit = 1
    _seed(registry, (first, waiting))
    registry.scheduler_changes(16)
    monkeypatch.setattr(wake, "_owner_runtime_wake_due", lambda *args: True if cause == "wake" else None)
    monkeypatch.setattr(wake, "_has_due_scheduler_fact", lambda *a, **kw: "settling")
    monkeypatch.setattr(wake, "_has_unfinished_task_ledger", lambda *a, **kw: cause == "task")
    assert wake._owner_fact_kind(tmp_path) == ("hard" if cause != "unconfirmed" else "settling")
    if cause == "unconfirmed":
        _seed(registry, (first, waiting))
        assert not registry.scheduler_changes(16)[2]
    else:
        with discovery_record_scope():
            wake.record_discovery_page(registry, wake.OwnerWakeDiscoveryPage(
                (waiting,), None, 1, hard_owners=(waiting,)))
        assert registry.contains(waiting)


def test_cold_settlement_never_hides_a_retryable_notice(monkeypatch, tmp_path):
    from agent_py_agent.agent.scheduler import monitor_attention, repository

    owner = {"id": wake._pending_owner_id(tmp_path)}
    job = {"job_id": "example", "owner": owner, "status": "deleted", "next_run_at": 0,
           "cancel_pending_run_ids": ["cancel"]}
    monkeypatch.setattr(repository, "parse_scheduler_job", lambda row, owner: (row, ""))
    monkeypatch.setattr(repository, "validate_scheduler_store", lambda store, *a: store)
    monkeypatch.setattr(monitor_attention, "retryable_notices", lambda row, **kw: ({"retry_at": 0},))
    assert not wake._only_deleted_cancellations({"owner": owner, "jobs": {"example": job}, "runs": {}}, tmp_path)


def test_capacity_and_runtime_reclaim_have_a_continuation_after_a_slow_close(tmp_path, monkeypatch):
    from agent_py_agent.agent.contracts.owner_capacity_residual import (
        OWNER_CAPACITY_DATABASE_NAME,
        owner_capacity_directory,
    )
    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.runtime_db import recovery_guard
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    clock, pool, _, supervisor, maintenance = _setup(tmp_path, monkeypatch)
    paths = SimpleNamespace(owner_home_dir=tmp_path, owner_workspace_dir=tmp_path / "workspace")
    runtime = runtime_db_path(tmp_path)
    capacity = owner_capacity_directory(paths.owner_workspace_dir) / OWNER_CAPACITY_DATABASE_NAME
    manager = SimpleNamespace(home_paths=paths, runtime_db=SimpleNamespace(db_path=runtime))
    agent = SimpleNamespace(home_paths=paths, subagents=manager)
    calls = []
    monkeypatch.setattr(pool, "close_idle", lambda items: setattr(clock, "now", clock.now + 1))
    monkeypatch.setattr(sqlite_pool, "invalidate", calls.append)
    monkeypatch.setattr(recovery_guard, "retire_parked_runtime_connections", calls.append)
    retire._finish_owner_retirement(supervisor, SimpleNamespace(wait=lambda: None), {pool: [agent]},
                                   [0, 0.0], None, 0, 60, 120, clock.now)
    assert not calls
    assert set(maintenance.pending_databases) == {("capacity", capacity), ("runtime", runtime)}
    retire._finish_parked_databases(maintenance.pending_databases)
    assert set(calls) == {runtime, capacity} and not maintenance.pending_databases
