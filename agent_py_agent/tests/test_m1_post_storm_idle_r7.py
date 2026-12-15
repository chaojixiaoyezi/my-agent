"""仅在纯收尾、从未外借且全部工作已退出时，才能拆除实例的内部回指。"""
import gc
import time
import weakref
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, OwnerScopedAgentPool
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_m1_post_storm_idle_r5 import _delete, _identity, _seed, _settle


def _world(tmp_path, monkeypatch):
    cfg = AgentConfig(my_agent_home=str(tmp_path / 'home'), model_backend='echo', enable_plugins=False)
    supervisor = object.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor._owner_pool = OwnerScopedAgentPool(cfg, tmp_path, max_agents=32)
    supervisor._registry = ActiveOwnerRegistry(max_owners=32)
    supervisor._owner_schedulers = {}
    supervisor._inflight = {}
    supervisor._curator_inflight = {}
    supervisor._shutdown_control = SimpleNamespace(observe=lambda _: nullcontext())
    supervisor._owner_retire_maintenance = retire._OwnerRetireMaintenance(None)
    monkeypatch.setattr(wake, 'owner_retirement_readiness', lambda *a, **kw: wake.OwnerRetirementState.SETTLED)
    return supervisor


def _load(s, *, cancel=False):
    owner = _identity(1)
    pool = s._owner_pool
    if cancel:
        _delete(OwnerScopedAgentPool(pool._base_config, pool._root), owner)
    assert _seed(s._registry, (owner,)) == 1
    s._registry.scheduler_changes(32)
    agent = s._warm_owner(pool, owner, False)
    if cancel:
        _settle(agent)
    s._owner_schedulers[id(agent)] = gateway_loops._build_background_scheduler(agent, None)
    return owner, agent


def _release(s):
    m = s._owner_retire_maintenance
    now = time.monotonic()
    observations = retire._scan_owner_retirement(s, m, 60, now)
    ready, gate, ms = retire._verify_owner_retirement(observations, m.kept_until)
    detached = {}
    early = retire._detach_owner_retirement(s, ready, detached)
    retire._finish_owner_retirement(s, SimpleNamespace(wait=lambda: None), detached, [early, 0.], gate, ms, 60, 120, now)
    return not s._owner_pool.hard_count


def test_private_cold_cancel_releases_entire_generation_without_cycle_collection(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    owner, agent = _load(s, cancel=True)
    refs = [weakref.ref(x) for x in (agent, agent.tools, agent.scheduler_service, agent.scheduler_repository,
                                     agent.skills_service, s._owner_schedulers[id(agent)])]
    enabled = gc.isenabled()
    gc.disable()
    try:
        del agent
        assert _release(s)
        assert not s._owner_schedulers and not s._registry.contains(owner)
        assert not s._registry._closing_settlements
        assert [ref() is not None for ref in refs] == [False] * len(refs)
    finally:
        if enabled:
            gc.enable()


@pytest.mark.parametrize('read', ('get', 'peek', 'active_agents', 'hard_agents', 'get_cached_only', 'acquire'))
def test_exposed_generation_remains_usable_on_late_pin(tmp_path, monkeypatch, read):
    s = _world(tmp_path, monkeypatch)
    owner, agent = _load(s)
    pool = s._owner_pool
    if read == 'acquire':
        with pool.acquire_pinned(owner) as borrowed:
            assert borrowed is agent
            assert not _release(s)
    elif read.endswith('_agents'):
        assert getattr(pool, read)() == [agent]
    else:
        assert getattr(pool, read)(owner) is agent
    assert _release(s)
    with pool.pin(agent, touch=False):
        assert agent.tools.specs()
        assert agent.scheduler_service.repository is agent.scheduler_repository
        assert agent.skills_service.package_provider is not None


def test_background_scheduler_has_no_self_cycle_after_close(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    _, agent = _load(s)
    scheduler = weakref.ref(s._owner_schedulers[id(agent)])
    retire.release_owner_scheduler(s, id(agent))
    assert scheduler() is None
    assert agent.tools.specs()


def test_ongoing_round_check_finishes_before_detach(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    _, agent = _load(s)
    service = agent.scheduler_service
    service.round_supervision.future = SimpleNamespace(done=lambda: False)
    assert not _release(s)
    assert agent.tools.specs()
    service.round_supervision.future = None
    assert _release(s)


def test_seat_count_is_not_a_user_limit(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    owners = tuple(_identity(i) for i in range(32))
    assert _seed(s._registry, owners) == 8
    assert s._registry.record(owners[-1])
    assert s._registry.contains(owners[-1])
    assert not s._registry.settlement_only(wake._identity_cursor(owners[-1]))


def test_maintenance_reader_and_planner_pin_do_not_lose_the_close(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    pool = s._owner_pool
    owner, agent = _load(s)
    ref = weakref.ref(agent)
    with pool.maintenance_agents() as agents:
        assert agent in agents and not _release(s)
        assert pool.peek(owner, planner=True) is agent
    del agents
    with pool.pin(agent, touch=False, planner=True):
        assert not _release(s)
    del agent
    assert _release(s)
    assert ref() is None
    assert not pool._private_settlements and not pool._maintenance_readers


def test_old_close_cannot_dispose_new_owner(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    pool = s._owner_pool
    owner, agent = _load(s)
    old = weakref.ref(agent)
    del agent
    close = pool.close_idle
    replacement = []

    def arrive(entries):
        s._registry.record(owner)
        with pool.acquire_pinned(owner, foreground=True) as fresh:
            replacement.append(fresh)
            close(entries)

    monkeypatch.setattr(pool, 'close_idle', arrive)
    assert not _release(s)
    assert old() is None
    assert pool.peek(owner) is replacement[0]
    assert replacement[0].tools.specs() and s._registry.contains(owner)


def test_unconfirmed_catalog_close_does_not_clear_its_runtime(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    _, agent = _load(s)
    monkeypatch.setattr(agent.tools, 'close_mcp_clients', lambda: None)
    assert _release(s)
    assert agent.tools.specs()
    assert agent.subagents.scheduled_child_deadline.args == (agent.scheduler_repository,)
    assert agent.tools._mcp_catalog_owner is agent.tools
