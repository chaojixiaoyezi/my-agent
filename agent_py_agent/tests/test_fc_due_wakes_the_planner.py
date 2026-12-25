"""日程到点、有人被叫醒时，歇着的后台主循环要马上起来规划，不能歇满那一拍。只用合成目录。"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.wake_event import WakeableEvent
from agent_py_agent.agent.local_storage import owner_read_index
from agent_py_agent.agent.scheduler import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_planner_ready import OwnerReadiness, OwnerSchedulers
from agent_py_agent.tests.test_gateway_cold_wake_slices import _context

OWNERS = [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "due-person")]
_REST_SECONDS = 20.0  # 一拍歇这么久；叫得醒就几毫秒，叫不醒就看得出来
_SOON_SECONDS = 5.0


@pytest.fixture(params=[True, False], ids=["busy", "idle"])
def busy(request):
    return request.param


def _supervisor(context, hints, busy):
    sup = object.__new__(loops._BackgroundMainSupervisor)
    sup._base_agent = SimpleNamespace(config=SimpleNamespace(background_idle_owner_max_backoff_seconds=120))
    sup._registry = context.agent._active_owner_registry
    sup._shutdown_control = SimpleNamespace(stopping=False)
    sup._wake_rescan_interval = 120
    sup._owner_schedulers = OwnerSchedulers()
    sup._curator_inflight = sup._curator_owner_inflight = sup._curator_retire_futures = ()
    sup._curator_pending_teardowns = sup._owner_warmups = ()
    sup._inflight = {("somebody", "is-running"): object()} if busy else {}
    sup._next_heartbeat_at = time.time() + 120
    sup._next_curator_run_at = sup._next_wake_rescan_at = time.monotonic() + 120
    sup._planner_ready = OwnerReadiness()
    hints.bind_controller("runtime_wake", sup)
    return sup


@contextmanager
def _loop(sup, beat):
    """真的主循环，只把一拍里做的事换成 beat。"""
    beats, stop = [], WakeableEvent()

    def tick():
        beats.append(time.monotonic())
        return beat(len(beats))

    sup.tick = tick
    thread = threading.Thread(target=loops._run_background_main_ticks, args=(sup, stop, _REST_SECONDS))
    thread.start()
    try:
        yield beats
    finally:
        stopped = time.monotonic()
        stop.set()
        thread.join(_REST_SECONDS * 2)
        assert not thread.is_alive() and time.monotonic() - stopped < _SOON_SECONDS, "停机要马上结束这一歇"


def _until(done):
    deadline = time.monotonic() + _SOON_SECONDS
    while not done() and time.monotonic() < deadline:
        time.sleep(0.005)
    return done()


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(owner_read_index, "_SCHEDULE_CHANGES", OrderedDict())
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    try:
        yield tmp_path, context, hints
    finally:
        hints.close()


@pytest.mark.parametrize("owner", OWNERS)
def test_a_due_schedule_is_planned_without_waiting_for_the_next_beat(world, owner, busy):
    root, context, hints = world
    key = (owner.provider, owner.owner_kind, owner.owner_id)
    index = context.agent.scheduler_repository.due_index
    resolved = resolve_owner_home(root, owner)
    repo = SchedulerRepository(resolved.scheduler_dir, owner_provider=key[0], owner_kind=key[1],
                               owner_id=resolved.owner_id, due_owner_id=key[2], due_index=index)
    now = time.time()
    repo.create_job(SchedulerJobCreateRequest(
        name="every-minute", prompt="look", thread_id="fixture", now=now,
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": now, "timezone": "UTC"},
    ))
    due_lane = loops._GatewaySchedulerDueController(context)
    hints.bind_controller("scheduler_due", due_lane)
    due_lane._repair_projection_page = due_lane._repair_legacy_once = lambda *_: None
    sup, planned = _supervisor(context, hints, busy), []

    def beat(_):
        planned.extend(sup._registry.take_planner_due(4))
        sup._registry.take_planner_activity(4)
        sup._registry.take_main_activity()

    with _loop(sup, beat) as beats:
        assert _until(lambda: beats)
        due_lane.tick(now=now + 61)
        assert _until(lambda: planned), "到点的人还在等主循环歇满"
    assert planned == [key]


@pytest.mark.parametrize("owner", OWNERS)
def test_somebody_who_is_woken_is_planned_without_waiting_for_the_next_beat(world, owner, busy):
    root, context, hints = world
    sup, planned = _supervisor(context, hints, busy), []

    def beat(_):
        planned.extend(hints.take_planner_runtime(4)[0])

    with _loop(sup, beat) as beats:
        assert _until(lambda: beats)
        hints._runtime_changed(resolve_owner_home(root, owner).home_dir / "runtime.db", 1)
        assert _until(lambda: planned), "被叫醒的人还在等主循环歇满"
    assert planned == [(owner.provider, owner.owner_kind, owner.owner_id)]


def test_one_call_costs_one_early_beat_even_if_nobody_could_be_taken(world):
    _, context, hints = world
    sup = _supervisor(context, hints, True)
    with _loop(sup, lambda _: None) as beats:
        assert _until(lambda: beats)
        sup._registry.claim_scheduler_due(("feishu", "user", "due-person"), (1.0, 1.0, 0.0), 31.0)
        hints.planner_bell.set()
        assert _until(lambda: len(beats) == 2)
        time.sleep(0.3)
        assert len(beats) == 2, "没有空位取人时不能一直转"


def test_no_hints_means_the_plain_rhythm(world, monkeypatch):
    """提示设施起不来时，主循环照旧按自己的节拍看，不拿一个没人会响的铃来等。"""
    _, context, hints = world
    sup, errors = _supervisor(context, hints, True), []
    sup.poll_interval = 0.01
    sup.shutdown = lambda: None
    beats, stop = [], WakeableEvent()

    def tick():
        beats.append(sup._wake_event)
        if len(beats) == 3:
            stop.set()

    sup.tick = tick
    context.cold_start_ready_event = None
    monkeypatch.setattr(loops, "_BackgroundMainSupervisor", lambda _: sup)
    monkeypatch.setattr(loops, "_start_lane", lambda *_: None)
    monkeypatch.setattr(loops._OwnerWakeHints, "start", lambda _: (_ for _ in ()).throw(RuntimeError("no room")))
    monkeypatch.setattr(loops, "_print_gateway_loop_error", lambda context, *_: errors.append(context))
    loops._gateway_background_main_loop(context, stop)
    assert beats == [None, None, None] and errors == ["gateway_owner_wake_hints.initialize"]
