"""单线程、假时钟；只检查规划与提示，不启动运行车道。"""
import os
from collections import OrderedDict
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.local_storage import owner_read_index as index
from agent_py_agent.agent.owner_scoped_pool import (
    ActiveOwnerRegistry,
    OwnerScopedAgentPool,
    discovery_record_scope,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops


@pytest.fixture
def planner(tmp_path, monkeypatch):
    clock = [100.]
    monkeypatch.setattr(index, "_SCHEDULE_CHANGES", OrderedDict())
    monkeypatch.setattr(loops, "time", NS(monotonic=lambda: clock[0], time=lambda: 1000.))
    sup = object.__new__(loops._BackgroundMainSupervisor)
    sup._base_agent = NS(config=NS(background_idle_owner_max_backoff_seconds=16, background_owner_workers=1))
    sup._registry = ActiveOwnerRegistry(max_owners=256)
    sup._lane_retry = loops.BackgroundLaneRetry()
    sup._owner_schedulers, sup._inflight = {}, {}
    sup._planner_sqlite_scope = lambda key: nullcontext()
    sup._thread_lane_can_retry = lambda *args: True
    visited, submitted = [], []
    plan = sup._plan_owner_threads

    def count(key, *args, **kwargs):
        visited.append(key)
        return plan(key, *args, **kwargs)

    sup._plan_owner_threads = count
    sup._submit_thread_candidates = lambda rows, **kw: submitted.extend(key for key, _, ids in rows if ids)

    def add(i, delay=16., *, owner=None):
        key = i or loops._BASE_SCHEDULER_KEY
        if owner is None:
            owner = OwnerIdentity.local_user(f"idle-{i}") if i else OwnerIdentity.local_main()
        config = NS(my_agent_owner_provider=owner.provider, my_agent_owner_kind=owner.owner_kind,
                    my_agent_owner_id=owner.owner_id)
        root = tmp_path / f"store-{i}"
        scheduler = NS(runtime=NS(agent=NS(config=config)), prepare_tick=lambda **kw: None,
                       store=NS(storage=NS(root=root), wake_queue_dir=root / "wake_queue"),
                       ready_thread_ids=lambda **kw: ["ordinary"])
        if i:
            sup._owner_schedulers[key] = scheduler
        else:
            sup._base_scheduler = scheduler
        signature = sup._owner_plan_backoff_state(key, scheduler, active=False)[2]
        sup._note_owner_plan(key, signature, delay, clock[0])
        return owner

    return NS(sup=sup, add=add, clock=clock, visits=visited, submitted=submitted)


def test_sleepers_cost_no_per_tick_walk(planner):
    p = planner
    for i in range(200):
        p.add(i)
    p.sup._submit_ready_thread_ticks()
    p.visits.clear()
    for _ in range(4):
        p.sup._submit_ready_thread_ticks()
        assert not p.sup._thread_plan_remaining
    assert len(p.visits) == 0, len(p.visits)


@pytest.mark.parametrize("reason", ["activity", "due", "schedule"])
def test_one_slot_behind_two_hundred_sleepers(planner, reason):
    p = planner
    for i in range(200):
        p.add(i)
    owner = p.add(200, 1. if reason == "due" else 16.)
    p.sup._submit_ready_thread_ticks()
    assert not p.submitted
    p.visits.clear()
    if reason == "activity":
        p.sup._registry.record(owner)
    elif reason == "schedule":
        index.note_pending_projection_dirty(p.sup._owner_schedulers[200].store.storage.root, "schedule")
    p.clock[0] += 1.
    p.sup._submit_ready_thread_ticks()
    assert (len(p.visits), p.submitted) == (1, [200])


def test_discovery_is_not_activity_and_retirement_cancels_due(planner):
    p = planner
    p.add(0)
    owner = p.add(1, 1.)
    p.sup._submit_ready_thread_ticks()
    with discovery_record_scope():
        p.sup._registry.record(owner)
    p.visits.clear()
    p.sup._submit_ready_thread_ticks()
    assert not p.visits
    p.sup._owner_schedulers.pop(1)
    p.clock[0] += 1.
    p.sup._submit_ready_thread_ticks()
    assert not p.visits and 1 not in p.sup._owner_next_check_at
    p.add(1)
    p.sup._registry.record(owner)
    p.sup._submit_ready_thread_ticks()
    assert p.submitted == [1]


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
def test_portable_schedule_and_refused_evidence(tmp_path, monkeypatch, owner):
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    root = tmp_path / "store"
    policies = root / "progress_policies"
    policies.mkdir(parents=True)
    (policies / "p.json").write_text('{"policy_id":"p","thread_id":"t","next_due_at":1004}')
    home = NS(owner_home_dir=tmp_path, owner_id=owner)
    scheduler = NS(runtime=NS(agent=NS(home_paths=home)), store=NS(storage=NS(root=root)))
    sup = object.__new__(loops._BackgroundMainSupervisor)

    def delay():
        return sup._owner_plan_idle_delay(scheduler, 16, 1000, frozenset(), paged=True)

    assert wake.owner_wake_schedule(tmp_path, owner, root) == (True, False, 1004)
    assert delay() == 4

    original = os.lstat

    def unavailable(target, *args, **kw):
        if str(target) == str(policies):
            raise PermissionError("synthetic directory unavailable")
        return original(target, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", unavailable)
        assert delay() == 0
    assert delay() == 4


def test_schedule_note_129_keeps_other_verified_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_PENDING_DIRTY", OrderedDict())
    monkeypatch.setattr(wake, "_PLANNER_SCHEDULES", OrderedDict())
    roots = [tmp_path / f"store-{i}" for i in range(129)]
    for root in roots[:-1]:
        index.note_pending_projection_dirty(root, "schedule")
        assert wake.owner_wake_schedule(tmp_path, root.name, root) == (True, False, None)
    index.note_pending_projection_dirty(roots[-1], "schedule")
    reused = sum(wake.owner_wake_schedule(tmp_path, root.name, root, advance=False)[0] for root in roots[:-1])
    assert reused == 128
    index.note_pending_projection_dirty(roots[0], "schedule")
    assert wake.owner_wake_schedule(tmp_path, roots[0].name, roots[0], advance=False) == (False, False, None)
    assert wake.owner_wake_schedule(tmp_path, roots[1].name, roots[1], advance=False) == (True, False, None)


def test_evicted_generation_never_reuses_an_old_blank_stamp(tmp_path):
    root = tmp_path / "first"
    before = index.pending_schedule_stamp(root)
    index.note_pending_projection_dirty(root, "schedule")
    for i in range(index.MAX_SCHEDULE_ROOT_COUNT + 1):
        other = tmp_path / f"store-{i}"
        index.note_pending_projection_dirty(other, "schedule")
        index.pending_schedule_stamp(other)
    assert len(index._SCHEDULE_STAMPS) == len(index._SCHEDULE_CHANGES) == index.MAX_SCHEDULE_ROOT_COUNT
    assert index.pending_schedule_stamp(root) != before


def test_idle_does_not_rebuild_membership_or_retention(planner, monkeypatch):
    p = planner
    for i in range(200):
        p.add(i)
    p.sup._submit_ready_thread_ticks()
    p.visits.clear()

    def walked(*args, **kw):
        pytest.fail("unchanged owner table walked")

    for operation in ("__iter__", "items", "keys", "values"):
        monkeypatch.setattr(type(p.sup._owner_schedulers), operation, walked)
    monkeypatch.setattr(p.sup, "_retain_owner_planner_scopes", walked)
    p.sup._submit_ready_thread_ticks()
    assert not p.visits


def test_active_beats_simultaneous_probes_and_retains_round_robin(planner):
    p = planner
    for i in range(200):
        p.add(i)
    owner = p.add(200)
    p.add(201, 2.)
    p.sup._submit_ready_thread_ticks()
    p.visits.clear()
    p.clock[0] += 2.
    p.sup._registry.record(owner)
    for _ in range(4):
        p.sup._submit_ready_thread_ticks()
    assert p.visits == [200, 201, 200, 201] == p.submitted
    p.sup._thread_plan_order.rotate(-p.sup._thread_plan_order.index(201))
    p.sup._submit_ready_thread_ticks()
    assert p.visits[-1] == 201


def _fake_notices():
    hints = object.__new__(loops._OwnerWakeHints)
    hints._due_work_lock = nullcontext()
    hints._closed_event = NS(is_set=lambda: False)
    hints._runtime_notices = OrderedDict()
    hints._planner_runtime = OrderedDict()
    hints._planner_overflow = False
    hints._runtime_discovered = OrderedDict()
    hints._runtime_verified = OrderedDict()
    hints._runtime_notice_inflight = None
    hints._runtime_work_event = NS(set=lambda: None)
    hints._due_work_limit = 1
    hints.events = {"runtime_wake": NS(set=lambda: None)}
    hints.planner_bell = NS(set=lambda: None)
    return hints


@pytest.mark.parametrize("kind", ["missing", "overflow", "reconnect", "keyed"])
def test_paced_probe_fallback_and_runtime_notice(planner, kind):
    p = planner
    p.add(0)
    p.add(1)
    p.add(2)
    p.sup._submit_ready_thread_ticks()
    p.visits.clear()
    directory = p.sup._owner_schedulers[2].store.wake_queue_dir
    directory.mkdir(parents=True)
    if kind == "missing":
        p.clock[0] += 2.
    else:
        hints = p.sup._wake_hints = _fake_notices()
        if kind == "reconnect":
            event = [True]
            p.sup._wake_event = NS(is_set=lambda: bool(event), clear=event.clear)
            p.sup._next_wake_rescan_at = 200.
            p.sup._wake_rescan_interval = 30.
            p.sup._maybe_seed_wake_pending_owners()
            assert not event
        elif kind == "overflow":
            for i in (3, 4):
                hints._enqueue_runtime_notice(("local", "user", f"idle-{i}"), directory, i, changed=True)
        else:
            owner = ("local", "user", "idle-2")
            hints._runtime_verified[owner] = object()
            hints._enqueue_runtime_notice(owner, directory, 1, changed=True)
            assert owner not in hints._runtime_verified
    count = 1 if kind == "keyed" else 3
    for i in range(count):
        p.sup._submit_ready_thread_ticks()
        assert len(p.visits) == i + 1
    assert p.submitted == [2]


def test_deadline_order_stays_bounded_through_replacement(planner):
    p = planner
    p.add(0)
    for i in range(1, 32):
        p.add(i, (i * 7 % 31 + 1) / 32.)
    p.sup._submit_ready_thread_ticks()
    p.visits.clear()
    for i in (2, 5, 8, 16, 20):
        p.sup._owner_schedulers.pop(i)
        p.sup._submit_ready_thread_ticks()
        p.add(i)
        p.sup._submit_ready_thread_ticks()
    ready = p.sup._planner_ready
    assert len(ready.deadlines.rows) == len(ready.deadlines.positions) == len(ready.probes) == 32
    p.clock[0] += 1.
    expected = sorted((i for i in range(1, 32) if i not in {2, 5, 8, 16, 20}), key=lambda i: i * 7 % 31)
    for _ in expected:
        p.sup._submit_ready_thread_ticks()
        del p.sup._owner_schedulers[p.visits[-1]]
    assert p.visits == expected


def test_retry_projection_is_owner_local_and_bounded():
    retry = loops.BackgroundLaneRetry()
    for i in range(1025):
        retry.failed(str(i), "topic", RuntimeError(), delay=60)
    assert not retry.count("0") and retry.count("1") == 1
    assert retry.cooling("1") == {"topic"}
    retry.discard_owner("1")
    retry.succeeded("2", "topic")
    assert not retry.cooling("1") and not retry.count("2")
    assert retry.count("3") == 1
    assert len(retry._owner_threads) == len(retry._failures) == 1022


def test_new_pin_reaches_sleeping_owner_without_a_pool_scan(planner):
    p = planner
    p.add(0)
    p.add(1)
    pool = p.sup._owner_pool = object.__new__(OwnerScopedAgentPool)
    pool._lock, pool._pins, pool._planner_pins, pool._shared_slots = nullcontext(), {}, OrderedDict(), 0
    p.sup._submit_ready_thread_ticks()
    p.visits.clear()
    agent = p.sup._owner_schedulers[1].runtime.agent
    pool._pin_result_locked(agent, pin=True)
    p.sup._submit_ready_thread_ticks()
    assert p.visits == p.submitted == [1]
    assert not pool.take_planner_pins(1)


def test_disabling_backoff_uses_available_slice_immediately(planner):
    p = planner
    p.add(0)
    p.add(1)
    p.sup._submit_ready_thread_ticks()
    p.sup._base_agent.config.background_idle_owner_max_backoff_seconds = 0
    p.sup._submit_ready_thread_ticks()
    p.sup._submit_ready_thread_ticks()
    assert p.visits == p.submitted == ["base", 1]


def test_existing_lane_wakes_owner_for_its_other_thread(planner):
    p = planner
    for i in range(201):
        p.add(i)
    p.sup._base_agent.config.background_owner_workers = 2
    p.sup._base_agent.config.background_threads_per_owner = 2
    p.sup._submit_ready_thread_ticks()
    p.sup._inflight[(200, "running")] = object()
    p.sup._submit_ready_thread_ticks()
    assert p.visits == p.submitted == [200]


def test_simultaneous_deadlines_finish_a_wave_before_repeats(planner):
    p = planner
    for i in range(9):
        p.add(i, 1.)
    p.sup._base_agent.config.background_owner_workers = 2
    p.sup._submit_ready_thread_ticks()
    p.clock[0] += 1.
    for _ in range(9):
        before = len(p.visits)
        p.sup._submit_ready_thread_ticks()
        assert len(p.visits) - before == 2
    assert p.visits == p.submitted == ["base", *range(1, 9)] * 2


def test_soft_prefix_and_duplicate_notices_fill_all_free_slots(planner):
    p = planner
    p.sup._base_agent.config.background_owner_workers = 3
    owners = [p.add(i) for i in range(4)]
    p.sup._submit_ready_thread_ticks()
    p.sup._inflight[(3, "running")] = object()
    p.sup._registry.record(OwnerIdentity.local_user("soft"), hard=False)
    for owner in owners[:2]:
        p.sup._registry.record(owner)
    index.note_pending_projection_dirty(p.sup._base_scheduler.store.storage.root, "schedule")

    def submit(rows, *, available):
        assert available == 3 - len(p.sup._inflight)
        for key, _, threads in rows:
            for thread in threads:
                p.sup._inflight[(key, thread)] = object()

    p.sup._submit_thread_candidates = submit
    p.sup._submit_ready_thread_ticks()
    assert p.visits == ["base", 1]
    assert set(p.sup._inflight) == {(3, "running"), ("base", "ordinary"), (1, "ordinary")}
    assert not p.sup._thread_plan_remaining


def test_repeat_hint_keeps_its_place_in_the_current_rotation(planner):
    p = planner
    first = p.add(0, 0.)
    p.add(1, 0.)
    p.sup._submit_ready_thread_ticks()
    p.sup._registry.record(first)
    p.sup._submit_ready_thread_ticks()
    assert p.visits == ["base", 1] and p.sup._thread_plan_remaining
    p.sup._submit_ready_thread_ticks()
    assert p.visits == ["base", 1, "base"] and not p.sup._thread_plan_remaining
