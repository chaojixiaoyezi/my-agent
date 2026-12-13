"""空闲退避仍响应入站、磁盘变化、日程和最早的冷却到期。"""

from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.cli import gateway_loops as loops


@pytest.fixture(params=[("local", "main", "main"), ("feishu", "user", "idle")])
def planner(request, tmp_path, monkeypatch):
    key = request.param
    config = SimpleNamespace(my_agent_owner_provider=key[0], my_agent_owner_kind=key[1], my_agent_owner_id=key[2],
                             background_idle_owner_max_backoff_seconds=16)
    root = tmp_path / ("owners/local/main" if key[0] == "local" else "owners/providers/feishu/users/idle")
    root.mkdir(parents=True)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owner_home_dir=root, owner_id=key[2]))
    scheduler = SimpleNamespace(store=SimpleNamespace(wake_queue_dir=root, storage=SimpleNamespace(root=root)),
                                runtime=SimpleNamespace(agent=agent))
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = agent
    supervisor._registry = SimpleNamespace(_lock=nullcontext(), _activity_at={}, _recorded_at={})
    supervisor._wake_event = Event()
    supervisor._lane_retry = loops.BackgroundLaneRetry()
    clock = [100.0]
    monkeypatch.setattr(loops.time, "monotonic", lambda: clock[0])
    return supervisor, scheduler, key, clock


def test_backoff_skips_stats_until_disk_probe_or_activity(planner, monkeypatch):
    supervisor, scheduler, key, clock = planner
    probes = []
    signature = supervisor._owner_planner_signature

    def probe(scheduler):
        probes.append(clock[0])
        return signature(scheduler)

    monkeypatch.setattr(supervisor, "_owner_planner_signature", probe)

    def check(active=False):
        return supervisor._owner_plan_backoff_state(key, scheduler, active=active)

    supervisor._note_owner_plan(key, check()[2], 16, clock[0])
    clock[0] += 1
    assert check()[0] and probes == [100]
    (scheduler.store.wake_queue_dir / "urgent").mkdir()
    clock[0] += 1
    assert not check()[0] and probes == [100, 102]
    supervisor._note_owner_plan(key, check()[2], 16, clock[0])
    supervisor._registry._activity_at[key] = clock[0]
    assert not check()[0]
    supervisor._note_owner_plan(key, check()[2], 16, clock[0])
    supervisor._wake_event.set()
    (scheduler.store.wake_queue_dir / "normal").mkdir()
    assert not check()[0]
    supervisor._wake_event.clear()
    supervisor._note_owner_plan(key, check()[2], 16, clock[0])
    assert not check(active=True)[0]
    supervisor._retain_owner_planner_scopes(set())
    assert not check()[0]


def test_paged_cooling_respects_retry_and_schedule(planner, monkeypatch):
    supervisor, scheduler, key, clock = planner
    scheduler.prepare_tick = lambda **kw: None
    scheduler.ready_thread_ids = lambda **kw: ["later", "first"]
    scheduler.gateway_ready_planning_incomplete = lambda: False
    supervisor._owner_idle_streaks = {key: 5}
    for thread, delay in (("later", 12), ("first", 5)):
        supervisor._lane_retry.failed(str(key), thread, RuntimeError(), delay=delay)
    monkeypatch.setattr(supervisor, "_thread_lane_can_retry", lambda *a: False)
    monkeypatch.setattr(supervisor, "_planner_sqlite_scope", lambda key: nullcontext())
    schedule = [True, True, None]

    def read_schedule(owner_home, owner_id, store_root, *, planner_deadline):
        assert clock[0] < planner_deadline <= 110
        return tuple(schedule)

    monkeypatch.setattr(loops, "owner_wake_schedule", read_schedule)

    def plan():
        supervisor._owner_next_check_at = {}
        assert supervisor._plan_owner_threads(key, scheduler, 3, active_threads=set(), active_agents=set(),
                                              planned_at=500, planned_mono=clock[0], deadline=110) == []
        return supervisor._owner_next_check_at[key]

    assert plan() == 105
    schedule[2] = 502
    assert plan() == 102
    schedule[0] = False
    assert plan() == 0
    clock[0] = 105
    assert supervisor._owner_plan_backoff_state(key, scheduler, active=False)[3]
