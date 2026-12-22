"""合成空载：租用、待规划活动、到期索引以及调度器退场的交接。"""
from concurrent.futures import Future
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.managed_owner_runtime import ManagedOwnerPool, _Entry
from agent_py_agent.agent.owner_scoped_pool import discovery_record_scope
from agent_py_agent.agent.scheduler import (
    SchedulerDueIndex,
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_r5_idle_owner_sync import _key, _user
from agent_py_agent.tests.test_r5_idle_owner_sync import case as case
from agent_py_agent.tests.test_r5_idle_scaling_gate import _IdleScheduler


def _quiet(sup, pool, n=24):
    owners = [_user(i) for i in range(n)]
    with discovery_record_scope():
        for owner in owners:
            pool.get(owner)
            sup._registry.record(owner)
    for _ in range(3):
        sup._sync_owner_schedulers()
    sup._base_agent.config.background_owner_workers = 4
    planned = []
    sup._plan_owner_threads = lambda key, *a, **kw: planned.append(key) or []
    return owners, planned


@pytest.mark.parametrize("leased", [False, True])
def test_shared_capacity_is_not_a_lease_and_managed_pin_is(case, tmp_path, leased):
    sup, pool, _ = case
    sup._sync_owner_schedulers()
    sup._wake_event = SimpleNamespace(is_set=lambda: False)
    managed = sup._managed_owner_pool = ManagedOwnerPool(tmp_path, host_options={}, shared_pool=pool)
    agent = SimpleNamespace(config=SimpleNamespace(), scheduler_repository=None)
    identity = id(agent)
    with ExitStack() as slot:
        managed._reserve_shared(slot)
        entry = _Entry(("synthetic", "generation"), agent, slot)
        managed._entries[entry.key] = managed._by_agent[identity] = entry
        scheduler = sup._owner_schedulers[identity] = sup._new_owner_scheduler(agent)
        sup._scheduler_order[identity] = scheduler, managed
        seen = {}
        sup._plan_owner_threads = lambda key, *a, active_agents, **kw: seen.update({key: active_agents}) or []
        cap = sup._base_agent.config.background_idle_owner_max_backoff_seconds
        sup._owner_signature_probes = {identity: float("inf"), "base": float("inf")}
        sup._idle_rotation = ((sup._registry.activity_revision(), cap), 2, float("inf"))
        assert pool.pinned_count == 1 and not entry.pins
        if leased:
            with managed.pin(agent), managed.pin_background(agent):
                sup._submit_ready_thread_ticks()
                assert seen.get(identity) == {identity}
            assert not entry.pins
        else:
            sup._submit_ready_thread_ticks()
            # 新成员由统一就绪索引首拍规划；共享容量凭证不能被当作任何 owner 的租用。
            assert not any(seen.values())
    assert not pool.pinned_count


@pytest.mark.parametrize("arrival", ["new", "promote", "return", "cold"])
def test_active_arrival_precedes_idle_tail(case, arrival):
    sup, pool, _ = case
    _, planned = _quiet(sup, pool)
    owner = _user(99)
    if arrival == "cold":
        submitted = {}
        sup._get_owner_warmup_executor = lambda: SimpleNamespace(submit=lambda *args: submitted)
        sup._settle_owner_warmups = lambda warm: None
        sup._registry.record(owner)
        sup._sync_owner_schedulers()
        assert _key(owner) in sup._owner_warmups
    agent = pool.get(owner)
    if arrival == "cold":
        sup._owner_warmups[_key(owner)] = SimpleNamespace(
            result=lambda: agent, cancelled=lambda: False, exception=lambda: None)
        sup._settle_owner_warmups = lambda warm: warm.clear()
    else:
        if arrival == "promote":
            sup._registry.record(owner, hard=False)
        if arrival == "return":
            sup._registry.record(owner)
            sup._sync_owner_schedulers()
            assert sup._registry.discard_idle(_key(owner), float("inf"))
            sup._sync_owner_schedulers()
        sup._registry.record(owner)
    sup._sync_owner_schedulers()
    sup._submit_ready_thread_ticks()
    assert id(agent) in planned and len(set(planned)) == len(planned) == 4


@pytest.mark.parametrize("mode", ["burst", "debt", "deadline", "retry"])
def test_unspent_activations_survive_limited_planning(case, mode, monkeypatch):
    sup, pool, _ = case
    owners, planned = _quiet(sup, pool)
    targets = owners[-3:]
    if mode == "debt":
        sup._base_agent.config.background_owner_workers = 1
        sup._rotation_due = True
    if mode == "deadline":
        clock = [100.0]
        monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 500.0))

        def slow(key, *args, **kw):
            planned.append(key)
            clock[0] += 2
            return []
        sup._plan_owner_threads = slow
    if mode == "retry":
        peek = pool.peek

        def interrupt(owner):
            if owner == targets[-1]:
                raise RuntimeError("synthetic transient")
            return peek(owner)
        monkeypatch.setattr(pool, "peek", interrupt)
        monkeypatch.setattr(loops, "_print_gateway_loop_error", lambda *_: None)
    for owner in targets:
        sup._registry.record(owner)
    sup._sync_owner_schedulers()
    if mode == "retry":
        monkeypatch.setattr(pool, "peek", peek)
        sup._sync_owner_schedulers()
    for _ in range(6 if mode in ("deadline", "debt") else 2):
        sup._submit_ready_thread_ticks()
    assert {id(pool.peek(owner)) for owner in targets} <= set(planned)
    assert len(set(planned)) == len(planned)


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), _user(0)])
def test_due_claim_runs_during_unchanged_disk_backoff(case, identity, tmp_path, monkeypatch):
    sup, pool, context = case
    home = resolve_owner_home(tmp_path / "home", identity)
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    repo = SchedulerRepository(home.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
                               owner_id=home.owner_id, due_owner_id=identity.owner_id, due_index=index)
    now = int(loops.time.time())
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="scheduled", prompt="synthetic", thread_id="scheduled",
        schedule={"kind": "at", "at": datetime.fromtimestamp(now, timezone.utc).isoformat(), "timezone": "UTC"},
        now=now - 60,
    ))
    context.agent.scheduler_repository = SimpleNamespace(due_index=index)
    main = identity == OwnerIdentity.local_main()
    if main:
        scheduler, key = sup._base_scheduler, loops._BASE_SCHEDULER_KEY
    else:
        agent = pool.get(identity)
        with discovery_record_scope():
            sup._registry.record(identity)
        sup._sync_owner_schedulers()
        key = id(agent)
        scheduler = sup._owner_schedulers[key]
    scheduler.scheduler_service.repository = repo
    sup._wake_event = SimpleNamespace(is_set=lambda: False)
    clock = [100.0]
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: now - 100 + clock[0]))
    clock[0] = 99.9
    sup.tick()
    assert sup._owner_next_check_at[key] > 100
    reserved = []
    scheduler.prepare_tick = lambda *, now, **kw: reserved.extend(repo.reserve_due_runs(now=now, limit=1))
    clock[0] = 100
    due = loops._GatewaySchedulerDueController(context)
    due._legacy_repair_done = True
    assert due.tick(now=now) == 0
    sup.tick()
    assert [run["job_id"] for run in reserved] == [job["job_id"]]
    assert OwnerIdentity.local_main() not in sup._registry.snapshot()


def test_due_main_jumps_a_full_idle_rotation(case):
    sup, pool, context = case
    _, planned = _quiet(sup, pool)
    sup._scheduler_order.move_to_end("base")
    main = OwnerIdentity.local_main()
    context.agent.scheduler_repository = SimpleNamespace(due_index=SimpleNamespace(claim_due_owners=lambda **kw: [main]))
    due = loops._GatewaySchedulerDueController(context)
    due._legacy_repair_done = True
    assert due.tick() == 0
    sup._sync_owner_schedulers()
    sup._submit_ready_thread_ticks()
    assert "base" in planned and main not in sup._registry.snapshot()


def test_wakeless_disk_edit_is_visible_on_the_next_tick(case, monkeypatch, tmp_path):
    sup, pool, _ = case
    owner = _user(1)
    target = pool.get(owner)
    with discovery_record_scope():
        sup._registry.record(owner)
    clock = [100.0]
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 500.0))
    sup._wake_event = None
    sup._base_scheduler.scheduler_service.repository = SimpleNamespace(store_path=tmp_path / "main")
    target.scheduler_repository = SimpleNamespace(store_path=tmp_path / "scoped")
    sup.tick()
    calls = []
    monkeypatch.setattr(_IdleScheduler, "prepare_tick", lambda scheduler, **kw: calls.append(scheduler.runtime.agent))
    clock[0] += 0.1
    target.scheduler_repository.store_path.write_text("{}")
    sup.tick()
    assert calls == [target]


@pytest.mark.parametrize("exit_at", ["shutdown", "last_lane", "shutdown_busy"])
def test_detached_scheduler_closes_once_and_drops_repair_state(case, exit_at):
    sup, pool, _ = case
    owner = _user(1)
    agent = pool.get(owner)
    sup._registry.record(owner)
    sup._sync_owner_schedulers()
    identity = id(agent)
    scheduler = sup._owner_schedulers.pop(identity)
    assert sup._registry.discard_idle(_key(owner), float("inf"))
    closed = []
    scheduler.close_gateway_ready_planning = lambda: closed.append(identity)
    maps = (sup._learning_repair_pending, sup._scheduler_history_pending, sup._scheduler_history_results)
    for mapping in maps:
        mapping[id(scheduler)] = scheduler
    if exit_at != "shutdown":
        lane = (identity, "synthetic")
        sup._inflight[lane] = finished = Future()
        finished.set_result([])
        sup._retire_agents_by_lane = {lane: identity}
        sup._retire_lane_counts = {identity: 1}
        sup._sync_owner_schedulers()
        assert not closed and identity in sup._retiring_schedulers
        if exit_at == "last_lane":
            sup._collect_finished_ticks()
    if exit_at != "last_lane":
        sup.shutdown()
    assert closed == [identity] and all(id(scheduler) not in mapping for mapping in maps)
    assert identity not in sup._scheduler_order and identity not in sup._retiring_schedulers


def test_due_batch_uses_only_its_registry_entries(case, monkeypatch):
    sup, _, context = case
    registry = sup._registry
    for i in range(40):
        registry.record(_user(i), hard=i != 2)
    rows = [_user(i) for i in (1, 2, 40, 40)]
    context.agent.scheduler_repository = SimpleNamespace(due_index=SimpleNamespace(claim_due_owners=lambda **kw: rows))
    due = loops._GatewaySchedulerDueController(context)
    due._legacy_repair_done = True
    copies = []
    snapshot = registry.snapshot
    monkeypatch.setattr(registry, "snapshot", lambda: copies.append(True) or snapshot())
    assert due.tick() == 1
    assert not copies and registry.scheduler_owner(_key(_user(2))) == _user(2)
