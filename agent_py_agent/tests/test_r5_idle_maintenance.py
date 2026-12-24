"""空载维护只计实际访问量；用产品路径、登记本、实例池和控制回执，不启动网关。"""
import time
from collections import OrderedDict
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import owner_retention as retirement
from agent_py_agent.agent.gateway_parts import request_context as history
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, OwnerScopedAgentPool
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry
from agent_py_agent.tests.test_s4_5g_idle_floor import DAY, _full_pass, _receipt, _settle_directory


def _world(tmp_path, size):
    config = SimpleNamespace(owner_agent_pool_max_agents=size, background_owner_workers=4)
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = SimpleNamespace(config=config)
    supervisor._base_scheduler = SimpleNamespace(runtime=SimpleNamespace(agent=supervisor._base_agent))
    supervisor._registry = ActiveOwnerRegistry(max_owners=size)
    supervisor._owner_pool = pool = OwnerScopedAgentPool(config, tmp_path)
    supervisor._managed_owner_pool = None
    supervisor._ensure_managed_owner_pool = lambda: None
    supervisor._owner_schedulers = {}
    supervisor._inflight = {}
    supervisor._curator_inflight = {}
    supervisor._lane_retry = BackgroundLaneRetry()
    supervisor._new_owner_scheduler = lambda agent: SimpleNamespace(runtime=SimpleNamespace(agent=agent))
    supervisor._shutdown_control = SimpleNamespace(stopping=False, observe=lambda _repo: nullcontext())
    supervisor._learning_repair_pending = OrderedDict()
    supervisor._scheduler_history_pending = OrderedDict()
    supervisor._scheduler_history_results = {}
    planned = []
    supervisor._plan_owner_threads = lambda key, *_args, **_kwargs: planned.append(key) or []
    supervisor._submit_thread_candidates = lambda rows, **_kw: None

    def build(_config, root, owner, _workspace):
        paths = resolve_owner_home_location(root, owner)
        paths.owner_home_dir.mkdir(parents=True)
        return SimpleNamespace(home_paths=paths)

    pool._builder = build
    owners = [OwnerIdentity.local_main()] + [
        OwnerIdentity.provider_user("feishu", f"example-{i}") for i in range(1, size)
    ]
    agents = []
    for owner in owners:
        agents.append(pool.get(owner))
        supervisor._registry.record(owner)
    for _ in range(2 * size // 4 + 2):
        supervisor._sync_owner_schedulers()
        supervisor._submit_ready_thread_ticks()
    assert len(supervisor._owner_schedulers) == size
    assert set(planned) == {loops._BASE_SCHEDULER_KEY, *map(id, agents)}
    planned.clear()
    return supervisor, owners, agents, planned


@pytest.mark.parametrize("size", [20, 200])
def test_tick_does_not_rematerialize_resident_tables(tmp_path, monkeypatch, size):
    supervisor, _owners, agents, planned = _world(tmp_path, size)
    copies = []

    def count(source, method):
        original = getattr(source, method)

        def snapshot():
            rows = original()
            copies.append(len(rows))
            return rows
        monkeypatch.setattr(source, method, snapshot)

    count(supervisor._registry, "snapshot")
    count(supervisor._registry, "hard_snapshot")
    count(supervisor._owner_pool, "hard_agents")
    supervisor._sync_owner_schedulers()
    supervisor._submit_ready_thread_ticks()
    with supervisor._observe_background_repair(supervisor._owner_schedulers[id(agents[-1])]) as ready:
        assert ready
        assert supervisor._owner_pool.pinned_count == 1
    assert supervisor._owner_pool.pinned_count == 0
    assert len(planned) <= 4
    assert sum(copies) == 0


def test_activity_bypasses_rotation_and_forced_reload_forgets_old_scheduler(tmp_path):
    supervisor, owners, agents, planned = _world(tmp_path, 40)
    last = next(i for i, agent in enumerate(agents) if id(agent) not in list(supervisor._scheduler_order)[:5])
    supervisor._registry.record(owners[last])
    supervisor._sync_owner_schedulers()
    supervisor._submit_ready_thread_ticks()
    assert id(agents[last]) in planned
    planned.clear()
    owner = owners[last]
    old = agents[last]
    supervisor._owner_pool._builder = lambda *_: SimpleNamespace(home_paths=old.home_paths)
    fresh = supervisor._owner_pool.get(owner, force_reload=True)
    supervisor._registry.record(owner)
    supervisor._sync_owner_schedulers()
    supervisor._submit_ready_thread_ticks()
    assert id(old) not in supervisor._owner_schedulers and id(old) not in planned
    assert id(fresh) in planned


@pytest.mark.parametrize("size", [20, 200])
def test_delayed_history_deadlines_do_not_walk_all_jobs(tmp_path, monkeypatch, size):
    queue = type(history._HISTORY_REPAIR_QUEUE)()
    monkeypatch.setattr(history, "_HISTORY_REPAIR_QUEUE", queue)
    monkeypatch.setattr(history, "_HISTORY_REPAIR_RUNNING", set())
    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: 100.0))
    reads = []

    class Deadline(float):
        def __le__(self, other):
            reads.append(1)
            return super().__le__(other)

        def __lt__(self, other):
            reads.append(1)
            return super().__lt__(other)

    for i in range(size):
        queue[("store", str(i))] = (object(), 1, Deadline(101 + i), "")
    reads.clear()
    assert not history.gateway_history_repairs_due()
    assert history.gateway_history_repair_due_seconds() == 1
    visits = len(reads)
    ran = []
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path))
    assert history._schedule_history_repair(store, "new")
    assert history.gateway_history_repairs_due()
    monkeypatch.setattr(history, "_maintain_history_repair", lambda job: ran.append(job[0][1]))
    assert history.maintain_gateway_history_repairs(limit=1) == 1
    assert ran == ["new"] and history.gateway_history_repair_due_seconds() == 1
    assert visits <= 4


@pytest.mark.parametrize("size", [20, 200])
def test_damaged_receipts_have_bounded_steady_rechecks(tmp_path, size):
    paths = gateway_paths_from_root(tmp_path)
    now = DAY * 100
    for i in range(size):
        _receipt(paths, f"damaged-{i}", updated_at=now).write_bytes(b"{")
    _settle_directory(paths)
    _full_pass(paths, now=now, max_entries=256)
    repeat = ops.prune_terminal_control_operations(paths, now=now, retention_days=7, max_entries=256, max_ms=5000)
    fresh = _receipt(paths, "late", updated_at=now - DAY * 30)
    _settle_directory(paths)
    _full_pass(paths, now=now, max_entries=256)
    assert not fresh.exists()
    assert repeat["examined"] <= 8


def test_one_retirement_check_does_not_drain_all_old_negative_entries():
    kept = OrderedDict((i, 0.0) for i in range(200))
    retirement._verify_owner_retirement([], kept)
    assert 0 < 200 - len(kept) <= 16


def test_sustained_activity_keeps_every_other_owner_in_rotation(tmp_path):
    supervisor, owners, agents, planned = _world(tmp_path, 40)
    for _ in range(24):
        supervisor._registry.record(owners[0])
        supervisor._sync_owner_schedulers()
        previous = len(planned)
        supervisor._submit_ready_thread_ticks()
        assert len(set(planned[previous:])) == 4
        assert id(agents[0]) in planned[previous:]
    assert set(planned) == {loops._BASE_SCHEDULER_KEY, *map(id, agents)}


def test_overflow_and_lost_notices_recover_from_current_pool(tmp_path, monkeypatch):
    supervisor, owners, agents, planned = _world(tmp_path, 20)
    pool = supervisor._owner_pool
    pool._builder = lambda _config, root, owner, _workspace: SimpleNamespace(
        home_paths=resolve_owner_home_location(root, owner))
    for _ in range(3):
        for owner in owners:
            pool.get(owner, force_reload=True)
    assert len(pool._scheduler_exits.gone) == 20
    current = set(map(id, pool.hard_agents()))
    assert not current.intersection(map(id, agents))
    now = [100_000_000.0]
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    for _ in range(12):
        now[0] += 2
        supervisor._sync_owner_schedulers()
        supervisor._submit_ready_thread_ticks()
    assert set(supervisor._owner_schedulers) == current
    assert set(planned) == current | {loops._BASE_SCHEDULER_KEY}
    assert len(pool._scheduler_exits.watch) == 20
    assert set(supervisor._scheduler_order) == current | {loops._BASE_SCHEDULER_KEY}


def test_repair_pin_requires_current_generation_and_does_not_touch_idle(tmp_path):
    supervisor, owners, agents, _ = _world(tmp_path, 20)
    pool, original = supervisor._owner_pool, agents[-1]
    scheduler = supervisor._owner_schedulers[id(original)]
    owner = owners[-1]
    key = owner.provider, owner.owner_kind, owner.owner_id
    used = pool._last_used[key]
    with supervisor._observe_background_repair(scheduler) as ready:
        assert ready and pool.detach_idle(key, original, used) is None
    assert pool._last_used[key] == used
    assert pool.detach_idle(key, original, used) is original
    with supervisor._observe_background_repair(scheduler) as ready:
        assert not ready
    assert pool.pinned_count == 0


def test_real_registry_stale_page_cannot_requeue_a_discarded_owner():
    registry = ActiveOwnerRegistry(max_owners=20)
    for i in range(40):
        registry.record(OwnerIdentity.provider_user("feishu", f"owner-{i}"))
    arrivals, gone, first = registry.scheduler_changes(16, audit=True)
    assert len(first) == 16 and not gone
    assert len(arrivals) == len(registry._audit) == 20
    keys = list(first)[1:]
    assert registry.discard_idle(keys[0], float("inf"))
    registry.retry_scheduler_checks(reversed(keys), first=True)
    resumed = registry.scheduler_changes(16)[2]
    assert list(resumed)[:14] == keys[1:]
    assert keys[0] not in resumed and keys[0] not in registry._checks


def test_history_due_order_updates_and_running_duplicate_do_not_starve_peers(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    queue = history._HistoryRepairQueue()
    for i in range(64):
        queue[("store", i)] = (object(), 1, 164.0 - i, "")
    for i in range(0, 64, 3):
        queue[("store", i)] = (object(), 2, 80.0 + i, "")
    for i in range(2, 64, 4):
        del queue[("store", i)]
    blocked = {("store", 0)}
    while len(queue) > 1:
        clock[0] += 5
        expected = sorted((row[2], key) for key, row in queue.items() if key not in blocked and row[2] <= clock[0])
        jobs = queue.take(4, clock[0], blocked)
        assert [key for key, _, _ in jobs] == [key for _, key in expected[:4]]
        assert len(queue._order) == len(queue._positions) == len(queue)
        assert queue.next_due() == 80.0
        assert clock[0] < 300
    assert queue.take(1, clock[0], set())[0][0] == ("store", 0)
    assert queue.next_due() is None


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "example")])
def test_learning_skips_only_complete_empty_page_and_rechecks_new_change(tmp_path, monkeypatch, identity):
    from agent_py_agent.agent.conversation import session_tasks as tasks

    clock = [1.0]
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    root = resolve_owner_home_location(tmp_path, identity).owner_home_dir / "tasks"
    root.mkdir(parents=True)
    page = dict(items=[], next_cursor=None, coverage="complete", load_errors=[])
    store = SimpleNamespace(storage=SimpleNamespace(session_tasks_dir=root),
                            session_tasks=SimpleNamespace(list_page=lambda: None, pending_learning_page=lambda **_: page))
    host = SimpleNamespace(conversation_store=store, subagents=SimpleNamespace(runtime_db=object()))
    tasks.repair_pending_completed_task_learning_wakes(host, deadline=100.0)
    assert not tasks.completed_learning_repair_due(host)
    time.sleep(0.02)  # 文件夹的时间一格是几毫秒
    (root / "new-task.json").write_text("{}")
    assert tasks.completed_learning_repair_due(host)
    page["coverage"] = "partial"
    tasks.repair_pending_completed_task_learning_wakes(host, deadline=100.0)
    assert tasks.completed_learning_repair_due(host)
    page["coverage"] = "complete"
    tasks.repair_pending_completed_task_learning_wakes(host, deadline=100.0)
    assert not tasks.completed_learning_repair_due(host)
    clock[0] += 6.0
    assert tasks.completed_learning_repair_due(host)


@pytest.mark.parametrize("size", [20, 200])
def test_planning_does_not_walk_pins_or_lanes_or_cap_free_slots(tmp_path, size):
    supervisor, _, agents, _ = _world(tmp_path, size)
    visits = []

    class Indexed(dict):
        def __iter__(self):
            pytest.fail("逐拍枚举全部租用或在途车道")

        items = values = keys = __iter__

        def get(self, key, default=None):
            visits.append(key)
            return super().get(key, default)

    supervisor._owner_pool._pins = Indexed({id(agent): 1 for agent in agents})
    supervisor._inflight = Indexed({(id(agent), "active"): object() for agent in agents})
    supervisor._active_by_owner = {id(agent): {"active"} for agent in agents}
    supervisor._base_agent.config.background_owner_workers = size + 24
    planned = []

    def observe(key, *_args, active_agents, active_threads, **_kw):
        planned.append(key)
        if key == loops._BASE_SCHEDULER_KEY:
            assert not active_agents and not active_threads
        else:
            assert active_agents == {key} and active_threads == {"active"}
        return []

    supervisor._plan_owner_threads = observe
    supervisor._submit_ready_thread_ticks()
    assert len(set(planned)) == len(planned) == min(size + 1, 24)
    assert len(visits) <= len(planned)


@pytest.mark.parametrize("index", [0, 1])
def test_busy_exit_reaps_last_lane_and_both_retry_indexes(tmp_path, index):
    supervisor, owners, agents, _ = _world(tmp_path, 20)
    owner, agent = owners[index], agents[index]
    key = id(agent)
    retry = supervisor._lane_retry
    retry.failed(str(key), "active", RuntimeError("synthetic"), delay=60)
    retry.failed("base", "sibling", RuntimeError("synthetic"), delay=60)
    supervisor._active_by_owner = {}
    supervisor._executor = SimpleNamespace(submit=lambda *_: SimpleNamespace(done=lambda: True, result=list))
    scheduler = supervisor._owner_schedulers[key]
    closed = []
    scheduler.close_gateway_ready_planning = lambda: closed.append(key)
    loops._BackgroundMainSupervisor._submit_thread_candidates(
        supervisor, [(key, scheduler, ["active"])], available=1)
    assert supervisor._registry.discard_idle((owner.provider, owner.owner_kind, owner.owner_id), float("inf"))
    supervisor._sync_owner_schedulers()
    assert key in supervisor._retiring_schedulers and key not in supervisor._scheduler_order
    assert not closed and retry.count(str(key)) == 1
    supervisor._collect_finished_ticks()
    assert closed == [key] and not supervisor._retiring_schedulers
    assert key not in supervisor._owner_schedulers and not supervisor._active_by_owner
    assert retry.count(str(key)) == 0 and retry.cooling(str(key)) == set()
    assert retry.cooling("base") == {"sibling"}
    retry.succeeded("base", "sibling")
    assert not retry.has_failures() and not retry._owner_threads


def test_single_slot_activity_leaves_every_other_turn_for_rotation(tmp_path):
    supervisor, owners, agents, planned = _world(tmp_path, 20)
    supervisor._base_agent.config.background_owner_workers = 1
    for _ in range(2 * (len(owners) + 1)):
        supervisor._registry.record(owners[0])
        supervisor._sync_owner_schedulers()
        supervisor._submit_ready_thread_ticks()
    assert len(planned) == 42
    assert set(planned) == {loops._BASE_SCHEDULER_KEY, *map(id, agents)}
    assert planned.count(id(agents[0])) >= 21
