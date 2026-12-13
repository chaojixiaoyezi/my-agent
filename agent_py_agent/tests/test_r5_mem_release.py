"""r5-mem: an idle owner that retires must give back its agent and the scheduler state built for it.

Synthetic owners and temporary homes only; the pool, registry, supervisor and retirement steps are the product code.
"""
import gc
import time
import weakref
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.owner_wake_discovery import OwnerRetirementState
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops


class _Ref(SimpleNamespace):
    """Weak-referenceable stand-in for an owner agent or its scheduler."""


def _settled(*_args, **_kwargs):
    return OwnerRetirementState.SETTLED


def _supervisor_with_idle_owner(tmp_path, monkeypatch, readiness=_settled):
    config = AgentConfig(owner_agent_idle_seconds=60)
    closed = []

    def build_scheduler(agent, _channels):
        scheduler = _Ref(runtime=SimpleNamespace(agent=agent))
        scheduler.close_gateway_ready_planning = lambda: closed.append(id(agent))
        return scheduler

    monkeypatch.setattr(gateway_loops, "_build_background_scheduler", build_scheduler)
    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", readiness)
    supervisor = gateway_loops._BackgroundMainSupervisor(
        SimpleNamespace(agent=SimpleNamespace(config=config, delivery_service=object())))
    pool = supervisor._owner_pool = OwnerScopedAgentPool(config, tmp_path)
    home = tmp_path / "owner-home"
    home.mkdir()
    pool._builder = lambda *_args, **_kwargs: _Ref(
        home_paths=SimpleNamespace(owner_home_dir=home), tools=SimpleNamespace(close_mcp_clients=lambda: None))
    owner = OwnerIdentity.provider_user("feishu", "ou_r5mem_idle_owner")
    supervisor._registry.record(owner)
    agent = pool.get(owner)
    scheduler = supervisor._new_owner_scheduler(agent)
    supervisor._owner_schedulers[id(agent)] = scheduler
    # The owner's scheduler queued learning and history maintenance before the owner went quiet.
    supervisor._learning_repair_pending[id(scheduler)] = scheduler
    supervisor._scheduler_history_pending[id(scheduler)] = (scheduler, None)
    with pool._lock:
        for key in pool._last_used:
            pool._last_used[key] -= 120
    return supervisor, pool, owner, agent, scheduler, closed


def _verified_candidates(supervisor, maintenance=None):
    maintenance = maintenance or owner_retention._OwnerRetireMaintenance(executor=None)
    rows = owner_retention._scan_owner_retirement(supervisor, maintenance, 60, time.monotonic())
    candidates, _, _ = owner_retention._verify_owner_retirement(rows, maintenance.kept_until)
    return candidates


def _detach(supervisor, candidates):
    detached = {}
    owner_retention._detach_owner_retirement(supervisor, candidates, detached)
    for pool, entries in detached.items():
        pool.close_idle(entries)
    return sum(map(len, detached.values()))


def test_retired_owner_agent_and_scheduler_state_are_released(tmp_path, monkeypatch):
    supervisor, pool, owner, agent, scheduler, closed = _supervisor_with_idle_owner(tmp_path, monkeypatch)
    agent_ref, scheduler_ref, agent_id = weakref.ref(agent), weakref.ref(scheduler), id(agent)
    try:
        assert _detach(supervisor, _verified_candidates(supervisor)) == 1
        del agent, scheduler
        gc.collect()
        assert closed == [agent_id]
        assert not supervisor._owner_schedulers
        assert not supervisor._learning_repair_pending and not supervisor._scheduler_history_pending
        assert scheduler_ref() is None and agent_ref() is None
        # The same user returns: a fresh agent loads and gets its own scheduler on the next sync.
        returned = pool.get(owner)
        assert returned is not None and pool.peek(owner) is returned
        supervisor._registry.record(owner)
        supervisor._sync_owner_schedulers()
        assert supervisor._owner_schedulers[id(returned)].runtime.agent is returned
    finally:
        supervisor.shutdown()


def test_message_arriving_while_owner_retires_is_served_by_the_kept_owner(tmp_path, monkeypatch):
    supervisor, pool, owner, agent, scheduler, closed = _supervisor_with_idle_owner(tmp_path, monkeypatch)
    try:
        candidates = _verified_candidates(supervisor)
        assert len(candidates) == 1
        # A new message leases the owner between the readiness check and the detach step.
        with pool.acquire_pinned(owner) as served:
            assert served is agent
            assert _detach(supervisor, candidates) == 0
        assert pool.peek(owner) is agent and not pool.idle_candidates(60)
        assert supervisor._owner_schedulers[id(agent)] is scheduler
        assert supervisor._learning_repair_pending[id(scheduler)] is scheduler
        assert closed == []
    finally:
        supervisor.shutdown()


@pytest.mark.parametrize(
    "first, retried", [(OwnerRetirementState.UNKNOWN, True), (OwnerRetirementState.PRESENT, False)])
def test_undecided_check_is_retried_next_pass_but_owner_with_work_cools_down(tmp_path, monkeypatch, first, retried):
    # UNKNOWN: the check ran out of its slice budget before a verdict. PRESENT: the owner still has work.
    verdicts = [first, OwnerRetirementState.SETTLED]
    supervisor, *_ = _supervisor_with_idle_owner(tmp_path, monkeypatch, lambda *_args, **_kwargs: verdicts.pop(0))
    maintenance = owner_retention._OwnerRetireMaintenance(executor=None)
    try:
        assert _verified_candidates(supervisor, maintenance) == []
        assert bool(maintenance.kept_until) is not retried
        assert len(_verified_candidates(supervisor, maintenance)) == int(retried)
    finally:
        supervisor.shutdown()
