from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import dataclass
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.managed_owner_runtime import ManagedOwnerPool, _Entry
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, OwnerScopedAgentPool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


@dataclass
class _Clock:
    now: float = 100.0

    def monotonic(self):
        return self.now


def _world(tmp_path, monkeypatch, *, idle=60, ordinary=8, managed=0):
    clock = _Clock()
    monkeypatch.setattr(owner_retention.time, "monotonic", clock.monotonic)
    config = SimpleNamespace(owner_agent_idle_seconds=idle)
    pool = OwnerScopedAgentPool(config, tmp_path)
    managed_pool = ManagedOwnerPool(tmp_path, host_options=config)
    registry = ActiveOwnerRegistry()
    schedulers = {}
    owners = []

    def agent_for(uid):
        home = tmp_path / uid
        home.mkdir(exist_ok=True)
        agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home))
        schedulers[id(agent)] = object()
        return agent

    pool._builder = lambda _cfg, _root, owner, _workspace: agent_for(owner.owner_id)
    for index in range(ordinary):
        owner = OwnerIdentity.provider_user("test", f"ordinary-{index}")
        registry.record(owner)
        pool.get(owner)
        owners.append(owner)
    for index in range(managed):
        uid = f"managed-{index}"
        registry.record(OwnerIdentity(provider="local", owner_kind="user", owner_id=uid))
        key = (uid, "generation-1")
        agent = agent_for(uid)
        entry = _Entry(key, agent, ExitStack(), used_at=clock.now)
        with managed_pool._lock:
            managed_pool._entries[key] = entry
            managed_pool._idle_scan[key] = None
            managed_pool._by_agent[id(agent)] = entry
    supervisor = SimpleNamespace(
        _base_agent=SimpleNamespace(config=config), _owner_pool=pool, _managed_owner_pool=managed_pool,
        _registry=registry, _owner_schedulers=schedulers, _curator_inflight={}, _next_owner_retire_at=0,
        _active_threads_for_owner=lambda _key: False,
    )
    return supervisor, pool, managed_pool, registry, owners, clock


def _tick(supervisor):
    owner_retention.tick_owner_retirement(supervisor, slow_seconds=0)


def test_single_flight_slow_owner_facts_close_and_trim_leave_main_tick_free(tmp_path, monkeypatch, caplog):
    supervisor, pool, managed, _, owners, clock = _world(tmp_path, monkeypatch, managed=2)
    clock.now = 200
    check_entered, allow_check, close_entered, allow_close, trim_entered, allow_trim = (Event() for _ in range(6))
    checked, trim_calls = [], []
    main_thread = get_ident()

    def hard_facts(home, **_kwargs):
        assert get_ident() != main_thread
        checked.append(home.name)
        check_entered.set()
        assert allow_check.wait(5)
        return owner_wake_discovery.OwnerRetirementState.SETTLED

    def close_mcp():
        assert get_ident() != main_thread
        close_entered.set()
        assert allow_close.wait(5)

    def trim(pad):
        assert get_ident() != main_thread
        trim_calls.append(pad)
        trim_entered.set()
        assert allow_trim.wait(5)

    pool.peek(owners[0]).tools = SimpleNamespace(close_mcp_clients=close_mcp)
    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", hard_facts)
    monkeypatch.setattr(owner_retention, "_glibc_malloc_trim", lambda: trim)
    monkeypatch.setattr(owner_retention.gc, "collect", lambda: pytest.fail("默认不能显式执行全量 GC"))
    try:
        _tick(supervisor)
        assert check_entered.wait(5)
        maintenance = supervisor._owner_retire_maintenance
        checking = maintenance.future
        _tick(supervisor)
        assert maintenance.future is checking and not checking.done()
        assert pool.active_count() == 8 and managed.gauges()["cached"] == 2
        allow_check.set()
        checking.result(timeout=5)
        assert checked[:4] == ["ordinary-0", "managed-0", "ordinary-1", "managed-1"]
        _tick(supervisor)
        assert close_entered.wait(5)
        finishing = maintenance.future
        _tick(supervisor)
        assert maintenance.future is finishing and not finishing.done()
        assert pool.active_count() == managed.gauges()["cached"] == 0
        allow_close.set()
        assert trim_entered.wait(5)
        _tick(supervisor)
        assert maintenance.future is finishing and not finishing.done()
        clock.now = 210
        allow_trim.set()
        finishing.result(timeout=5)
        _tick(supervisor)
        assert supervisor._next_owner_retire_at == 215 and trim_calls == [0]
        assert "GATEWAY_OWNER_RETIRE_SLOW" in caplog.text and "released=10" in caplog.text
    finally:
        allow_check.set()
        allow_close.set()
        allow_trim.set()
        owner_retention.shutdown_owner_retirement(supervisor)


@pytest.mark.parametrize("interleaving", ["pin", "touch", "registry", "lane", "curator", "generation"])
def test_owner_retirement_revalidates_after_slow_facts(tmp_path, monkeypatch, interleaving):
    supervisor, pool, managed, registry, owners, clock = _world(tmp_path, monkeypatch, ordinary=1, managed=1)
    clock.now = 200
    entered, allow = Event(), Event()

    def hard_facts(_home, **_kwargs):
        entered.set()
        assert allow.wait(5)
        return owner_wake_discovery.OwnerRetirementState.SETTLED

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", hard_facts)
    monkeypatch.setattr(owner_retention, "_glibc_malloc_trim", lambda: None)
    owner = owners[0]
    ordinary_agent = pool.peek(owner)
    with ExitStack() as stack:
        stack.callback(owner_retention.shutdown_owner_retirement, supervisor)
        stack.callback(allow.set)
        _tick(supervisor)
        assert entered.wait(5)
        clock.now += 0.001
        if interleaving == "pin":
            stack.enter_context(pool.pin(ordinary_agent, touch=False))
        elif interleaving == "touch":
            pool.get(owner)
        elif interleaving == "registry":
            registry.record(owner)
        elif interleaving == "lane":
            supervisor._owner_retirement_busy = lambda agent_id: agent_id == id(ordinary_agent)
        elif interleaving == "curator":
            supervisor._curator_inflight[id(ordinary_agent)] = Future()
        else:
            with managed._lock:
                old_key = next(iter(managed._entries))
                old = managed._retire_locked(old_key)
                new_key = (old_key[0], "generation-2")
                fresh = _Entry(new_key, SimpleNamespace(), ExitStack(), used_at=clock.now)
                managed._entries[new_key] = fresh
                managed._idle_scan[new_key] = None
                managed._by_agent[id(fresh.agent)] = fresh
            managed.close_idle([old])
        allow.set()
        maintenance = supervisor._owner_retire_maintenance
        maintenance.future.result(timeout=5)
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        if interleaving == "generation":
            assert managed.hard_agents() == [fresh.agent]
            assert registry.snapshot()[0].owner_id == "managed-0"
        else:
            assert pool.peek(owner) is ordinary_agent and registry.snapshot() == [owner]
            assert id(ordinary_agent) in supervisor._owner_schedulers


def test_pressure_trim_retains_short_interval_and_accounts_for_duration(tmp_path, monkeypatch):
    supervisor, pool, _, _, _, clock = _world(tmp_path, monkeypatch, idle=600, ordinary=2)
    trims, evictions = [], []
    gate = SimpleNamespace(refresh=lambda: None, under_memory_pressure=lambda: True,
                           note_owner_pressure_evictions=evictions.append)
    monkeypatch.setattr(owner_retention, "memory_admission_gate", lambda: gate)
    monkeypatch.setattr(owner_retention, "OWNER_MEMORY_PRESSURE_SCAN_COUNT", 1)
    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", lambda _home, **_kwargs: owner_wake_discovery.OwnerRetirementState.SETTLED)
    clock.now = 200

    def trim(pad):
        trims.append(pad)
        clock.now += 2

    monkeypatch.setattr(owner_retention, "_glibc_malloc_trim", lambda: trim)
    try:
        for now in (200, 218):
            clock.now = now
            _tick(supervisor)
            maintenance = supervisor._owner_retire_maintenance
            maintenance.future.result(timeout=5)
            _tick(supervisor)
            maintenance.future.result(timeout=5)
            _tick(supervisor)
        assert pool.active_count() == 0 and evictions == [1, 1] and trims == [0]
        clock.now = 401.99
        owner_retention._trim_heap_after_release(supervisor, owner_retention.OWNER_MEMORY_PRESSURE_TRIM_SECONDS)
        assert trims == [0]
        clock.now = 402
        owner_retention._trim_heap_after_release(supervisor, owner_retention.OWNER_MEMORY_PRESSURE_TRIM_SECONDS)
        assert trims == [0, 0]
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)


def test_retirement_page_shares_one_entry_budget_and_rotates_across_both_pools(tmp_path, monkeypatch):
    supervisor, pool, managed, _, _, clock = _world(tmp_path, monkeypatch, ordinary=3, managed=3)
    checked = []
    monkeypatch.setattr(owner_retention, "STORAGE_LANE_SLICE_ENTRIES", 3)

    def keep(home, **_kwargs):
        checked.append(home.name)
        return owner_wake_discovery.OwnerRetirementState.PRESENT

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", keep)
    try:
        for now in (200, 205):
            clock.now = now
            _tick(supervisor)
            maintenance = supervisor._owner_retire_maintenance
            maintenance.future.result(timeout=5)
            _tick(supervisor)
            maintenance.future.result(timeout=5)
        assert checked == ["ordinary-0", "managed-0", "ordinary-1", "managed-1", "ordinary-2", "managed-2"]
        assert pool.active_count() == managed.gauges()["cached"] == 3
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)


def test_cache_hit_publishes_touch_before_lock_external_home_check(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent import owner_scoped_pool

    supervisor, pool, _, registry, owners, clock = _world(tmp_path, monkeypatch, ordinary=1)
    clock.now = 200
    owner = owners[0]
    original = pool.peek(owner)
    lookup_entered, finish_lookup = Event(), Event()

    def check_home(_agent):
        lookup_entered.set()
        assert finish_lookup.wait(5)
        return None

    monkeypatch.setattr(owner_scoped_pool, "_missing_owner_home", check_home)
    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", lambda _home, **_kwargs: owner_wake_discovery.OwnerRetirementState.SETTLED)
    with ThreadPoolExecutor(max_workers=1) as callers:
        try:
            _tick(supervisor)
            maintenance = supervisor._owner_retire_maintenance
            maintenance.future.result(timeout=5)
            clock.now += 1
            lookup = callers.submit(pool.get, owner)
            assert lookup_entered.wait(5)
            _tick(supervisor)
            maintenance.future.result(timeout=5)
            assert pool.peek(owner) is original and registry.snapshot() == [owner]
        finally:
            finish_lookup.set()
            owner_retention.shutdown_owner_retirement(supervisor)
        assert lookup.result(timeout=5) is original
