"""只运行合成登记、调度到期与后台主拍；不执行车道或启动 Gateway。"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.owner_scoped_pool import (
    ActiveOwnerRegistry,
    OwnerScopedAgentPool,
    discovery_record_scope,
)
from agent_py_agent.agent.scheduler import (
    SchedulerDueIndex,
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_r5_idle_scaling_gate import _IdleScheduler, _isolate


def _key(owner):
    return owner.provider, owner.owner_kind, owner.owner_id


def _user(n):
    return OwnerIdentity.provider_user("feishu", f"sync-{n}")


@pytest.fixture
def case(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), gateway_port=0, model_backend="echo",
                         owner_agent_pool_max_agents=64, owner_agent_idle_seconds=0,
                         enable_self_learning=False, memory_curator_enabled=False)
    base = SimpleNamespace(config=config, delivery_service=None, scheduler_repository=None)
    context = SimpleNamespace(agent=base)
    sup = loops._BackgroundMainSupervisor(context)
    sup._next_wake_rescan_at = float("inf")
    sup._managed_owner_pool = SimpleNamespace(handles=lambda _: False, hard_agents=tuple)
    pool = sup._owner_pool = OwnerScopedAgentPool(config, tmp_path, max_agents=64)

    def build(_config, _root, owner, _workspace):
        cfg = SimpleNamespace(my_agent_owner_provider=owner.provider, my_agent_owner_kind=owner.owner_kind,
                              my_agent_owner_id=owner.owner_id)
        return SimpleNamespace(config=cfg, scheduler_repository=None)

    pool._builder = build
    try:
        yield sup, pool, context
    finally:
        sup.shutdown()


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), _user(1)])
def test_new_due_registration_reaches_the_next_main_tick(case, identity, tmp_path, monkeypatch):
    sup, pool, context = case
    owner = resolve_owner_home(tmp_path / "home", identity)
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    repo = SchedulerRepository(owner.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
                               owner_id=owner.owner_id, due_owner_id=identity.owner_id, due_index=index)
    now = int(loops.time.time())
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="scheduled", prompt="synthetic", thread_id="due-thread",
        schedule={"kind": "at", "at": datetime.fromtimestamp(now - 1, timezone.utc).isoformat(), "timezone": "UTC"},
        now=now - 60,
    ))
    base = context.agent
    base.scheduler_repository = SimpleNamespace(due_index=index)
    scoped = identity != OwnerIdentity.local_main()
    target = pool.get(identity) if scoped else base
    target.scheduler_repository = repo
    due = loops._GatewaySchedulerDueController(context)
    due._legacy_repair_done = True
    assert due.tick(now=now) == int(scoped)
    reserved = []

    def reserve(scheduler, *, now, **kwargs):
        if scheduler.runtime.agent is target:
            reserved.extend(repo.reserve_due_runs(now=now, limit=1))

    monkeypatch.setattr(_IdleScheduler, "prepare_tick", reserve)
    sup.tick()
    assert [run["job_id"] for run in reserved] == [job["job_id"]]
    if scoped:
        assert id(target) in sup._owner_schedulers
        assert sup._registry.discard_idle(_key(identity), float("inf"))
        sup.tick()
        assert pool.peek(identity) is target  # 登记丢失即退调度器，不必等池逐出。
        assert not sup._owner_schedulers
    else:
        assert not sup._owner_schedulers


def test_stable_sync_never_enumerates_or_renews_residents(case, monkeypatch):
    sup, pool, _ = case
    owner = _user(1)
    agent = pool.get(owner)
    sup._registry.record(owner)
    sup.tick()
    assert id(agent) in sup._owner_schedulers
    for obj, name in ((pool, "hard_agents"), (pool, "peek"), (sup._registry, "snapshot"),
                      (sup._registry, "hard_snapshot")):
        monkeypatch.setattr(obj, name, lambda *_: pytest.fail("unchanged membership was scanned"))
    with discovery_record_scope():
        sup._registry.record(owner)
    sup.tick()


def test_soft_promotion_eviction_and_reentry_are_immediate(case):
    sup, pool, _ = case
    sup._registry = ActiveOwnerRegistry(max_owners=1)
    first, second = _user(1), _user(2)
    sup._registry.record(first, hard=False)
    sup._sync_owner_schedulers()
    assert not sup._owner_schedulers
    a, b = pool.get(first), pool.get(second)
    for owner, agent in ((first, a), (second, b), (first, a)):
        sup._registry.record(owner)
        sup._sync_owner_schedulers()
        assert list(sup._owner_schedulers) == [id(agent)]


def test_pool_reload_without_record_replaces_exact_scheduler_and_cleans_up(case):
    sup, pool, _ = case
    owner = _user(1)
    a = pool.get(owner)
    sup._registry.record(owner)
    sup.tick()
    old = sup._owner_schedulers[id(a)]
    closed = []
    old.close_gateway_ready_planning = lambda: closed.append(True)
    sup._scheduler_history_results[id(old)] = object()
    b = pool.get(owner, force_reload=True)
    sup.tick()
    assert a is not b and list(sup._owner_schedulers) == [id(b)]
    assert closed == [True] and id(old) not in sup._scheduler_history_results
    assert id(a) not in sup._owner_planner_sqlite_scopes


def test_failed_scheduler_retries_and_departure_waits_for_its_lane(case, monkeypatch):
    sup, pool, _ = case
    owner = _user(1)
    agent = pool.get(owner)
    sup._registry.record(owner)
    build = sup._new_owner_scheduler
    attempts = []

    def flaky(agent):
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("synthetic")
        return build(agent)

    monkeypatch.setattr(sup, "_new_owner_scheduler", flaky)
    sup._sync_owner_schedulers()
    assert not sup._owner_schedulers
    sup._sync_owner_schedulers()
    assert id(agent) in sup._owner_schedulers
    lane = id(agent), "thread"
    sup._inflight[lane] = object()
    try:
        assert sup._registry.discard_idle(_key(owner), float("inf"))
        sup._sync_owner_schedulers()
        assert id(agent) in sup._owner_schedulers
    finally:
        sup._inflight.pop(lane)
    sup._sync_owner_schedulers()
    assert not sup._owner_schedulers and len(attempts) == 2


def test_idle_rotation_wakes_for_activity_expiry_and_hints(case, monkeypatch, tmp_path):
    sup, pool, context = case
    owner = _user(1)
    agent = pool.get(owner)
    # 只验证静默驻留的轮转；真实活动有独立优先级，无提示源的磁盘变化不得跳拍。
    with discovery_record_scope():
        sup._registry.record(owner)
    sup._wake_event = SimpleNamespace(is_set=lambda: False)
    clock = [100.0]
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 500.0))
    sup._base_scheduler.scheduler_service.repository = SimpleNamespace(store_path=tmp_path / "base")
    agent.scheduler_repository = SimpleNamespace(store_path=tmp_path / "scoped")
    observed = []
    plan = sup._plan_owner_threads

    def trace(key, *args, **kwargs):
        observed.append(key)
        return plan(key, *args, **kwargs)

    monkeypatch.setattr(sup, "_plan_owner_threads", trace)
    sup.tick()
    assert observed == ["base", id(agent)]
    observed.clear()
    sup.tick()
    assert not observed
    clock[0] = 101.0
    sup.tick()
    assert observed == ["base", id(agent)]
    observed.clear()
    sup._wake_event = SimpleNamespace(is_set=lambda: True)
    sup.tick()
    assert observed == ["base", id(agent)]
    observed.clear()
    sup._wake_event = None
    sup._registry.record(owner)
    sup.tick()
    assert id(agent) in observed and sup._owner_next_check_at[id(agent)] == 0


def test_paced_audit_reaches_every_key_without_refreshing_lru():
    registry = ActiveOwnerRegistry(max_owners=19)
    owners = [_user(i) for i in range(19)]
    for owner in owners:
        registry.record(owner)
    first, gone, checks = registry.scheduler_changes(16)
    assert len(first) == 19 and not gone and len(checks) == 16
    assert len(registry.scheduler_changes(16)[2]) == 3
    assert registry.scheduler_changes(16) == ({}, {}, {})
    audited = set()
    for _ in range(2):
        page = registry.scheduler_changes(16, audit=True)[2]
        assert len(page) == 16
        audited.update(page)
    assert audited == {_key(owner) for owner in owners}
    assert registry.hard_snapshot() == owners
    for i in range(19, 219):
        registry.record(_user(i))
    arrivals, gone, checks = registry.scheduler_changes(16)
    assert len(arrivals) == 19 and not gone and len(checks) == 16


def test_cold_queue_has_two_slots_and_late_results_do_not_resurrect_discarded_owners(case, monkeypatch):
    sup, pool, _ = case
    submitted, done = [], []

    def submit(_warm, target, owner, _managed):
        submitted.append(owner)
        return SimpleNamespace(cancelled=lambda: False, exception=lambda: None, result=lambda: target.peek(owner))

    def settle(warmups):
        for owner in done:
            pool.get(owner)
            warmups.pop(_key(owner))
        done.clear()

    monkeypatch.setattr(sup, "_get_owner_warmup_executor", lambda: SimpleNamespace(submit=submit))
    monkeypatch.setattr(sup, "_settle_owner_warmups", settle)
    owners = [_user(n) for n in range(5)]
    for owner in owners:
        sup._registry.record(owner)
    sup._sync_owner_schedulers()
    assert submitted == owners[:2] and not sup._owner_schedulers
    sup._registry.discard_idle(_key(owners[0]), float("inf"))
    done.extend(owners[:2])
    sup._sync_owner_schedulers()
    assert list(sup._owner_schedulers) == [id(pool.peek(owners[1]))]
    sup._sync_owner_schedulers()
    assert submitted == owners[:4]
    done.extend(owners[2:4])
    sup._sync_owner_schedulers()
    sup._sync_owner_schedulers()
    assert submitted == owners
    done.append(owners[-1])
    sup._sync_owner_schedulers()
    assert not sup._owner_warmups
    assert set(sup._owner_schedulers) == {id(pool.peek(o)) for o in owners[1:]}


def test_hot_arrival_order_survives_validation_backlog_and_next_cold_is_not_delayed(case, monkeypatch):
    sup, pool, _ = case
    owners = [_user(n) for n in range(37)]
    agents = [pool.get(owner) for owner in owners]
    for owner in owners:
        sup._registry.record(owner)
    sup._sync_owner_schedulers()
    expected = [id(agent) for agent in agents]
    assert list(sup._owner_schedulers) == expected
    assert list(sup._scheduler_order) == ["base", *expected]
    submitted = []

    def submit(_warm, target, owner, _managed):
        submitted.append(owner)
        agent = target.get(owner)
        return SimpleNamespace(cancelled=lambda: False, exception=lambda: None, result=lambda: agent)

    monkeypatch.setattr(sup, "_get_owner_warmup_executor", lambda: SimpleNamespace(submit=submit))
    monkeypatch.setattr(sup, "_settle_owner_warmups", lambda warmups: warmups.clear())
    cold = _user(100)
    sup._registry.record(cold)
    sup._sync_owner_schedulers()
    assert submitted == [cold]
    assert list(sup._scheduler_order) == ["base", *expected, id(pool.peek(cold))]


def test_mid_sync_pool_replacement_drops_old_member_before_planning(case, monkeypatch):
    sup, pool, _ = case
    first, second = _user(1), _user(2)
    old = pool.get(first)
    sup._registry.record(first)
    sup._sync_owner_schedulers()
    pool.get(second)
    sup._registry.record(second)
    new = []
    build = sup._new_owner_scheduler

    def replace(agent):
        if not new:
            new.append(pool.get(first, force_reload=True))
        return build(agent)

    monkeypatch.setattr(sup, "_new_owner_scheduler", replace)
    sup._sync_owner_schedulers()
    assert id(old) not in sup._owner_schedulers and id(old) not in sup._scheduler_order
    sup._sync_owner_schedulers()
    assert id(new[0]) in sup._owner_schedulers and len(sup._owner_schedulers) == 2


def test_retirement_that_already_popped_scheduler_releases_planning_state(case):
    sup, pool, _ = case
    owner = _user(1)
    agent = pool.get(owner)
    sup._registry.record(owner)
    sup.tick()
    assert sup._registry.discard_idle(_key(owner), float("inf"))
    scheduler = sup._owner_schedulers.pop(id(agent))
    sup._learning_repair_pending[id(scheduler)] = scheduler
    sup._scheduler_history_pending[id(scheduler)] = scheduler
    closed = []
    scheduler.close_gateway_ready_planning = lambda: closed.append(1)
    sup.tick()
    assert not sup._learning_repair_pending and not sup._scheduler_history_pending
    assert id(agent) not in sup._owner_planner_sqlite_scopes
    assert closed == [1] and list(sup._scheduler_order) == ["base"]
