"""验证连接池在并发刷新、到期及关闭时的后台调度。"""

import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import responses_ws_pool
from agent_py_agent.agent.backends.responses_ws_pool import ConnectionEntry, ResponsesSessionPool
from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.concurrency.daemon_executor import DeferredCall, SharedDeferredCalls

_MAXIMUM = 256
_HEADER = {"x-codex-turn-state": "route-token"}


class _Socket:
    def __init__(self):
        self.close_count = 0

    def close_socket(self):
        self.close_count += 1


@pytest.fixture
def scheduled_pools(monkeypatch):
    scheduler = SharedDeferredCalls("responses-ws-pool", resident=True)
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(responses_ws_pool, "time", clock)
    monkeypatch.setattr(daemon_executor, "_monotonic", clock.monotonic)
    monkeypatch.setattr(responses_ws_pool, "_POOL_EXPIRATIONS", scheduler)
    pools = [ResponsesSessionPool(), ResponsesSessionPool()]
    try:
        yield pools, scheduler, clock
    finally:
        for pool in pools:
            pool.close()
        with scheduler._cv:
            worker = scheduler._thread
            clock.now += scheduler._idle_grace + 1
            scheduler._idle_grace = 0
            scheduler._cv.notify()
        if worker is not None and worker.is_alive():
            worker.join(timeout=5)
            assert not worker.is_alive()


def _advance(clock, scheduler, now):
    # 推进虚拟时间不会缩短系统条件变量的真实等待；由测试时钟显式中断旧等待。
    with scheduler._cv:
        clock.now = now
        scheduler._cv.notify()
    settled = threading.Event()
    # 同一工作线程先执行已到期的回调，再执行这个同步点。
    scheduler.start(DeferredCall(settled.set), 0)
    assert settled.wait(timeout=5)


def test_concurrent_requests_start_at_most_one_background_thread(monkeypatch, scheduled_pools):
    pools, scheduler, _ = scheduled_pools
    ready = threading.Barrier(9, timeout=10)
    started = []
    started_lock = threading.Lock()
    request_pool = threading.local()
    start = threading.Thread.start

    def record_start(thread):
        pool = getattr(request_pool, "current", None)
        if pool is not None:
            with started_lock:
                started.append(thread)
        return start(thread)

    def request_batch(worker):
        pool = pools[worker % len(pools)]
        request_pool.current = pool
        ready.wait()
        for request in range(32):
            key = (worker, request)
            state = pool.state(key, 300, _MAXIMUM)
            pool.capture(key, state, _HEADER)
            entry = ConnectionEntry(_Socket(), state)
            pool.put(key, entry, 300, _MAXIMUM)
            assert pool.take(key, state) is entry
            assert state.turn_state_header == _HEADER["x-codex-turn-state"]
            entry.discard()

    monkeypatch.setattr(threading.Thread, "start", record_start)
    with ThreadPoolExecutor(max_workers=8) as executor:
        requests = [executor.submit(request_batch, worker) for worker in range(8)]
        ready.wait()
        for request in requests:
            request.result(timeout=10)

    with scheduler._cv:
        worker = scheduler._thread
    assert len(started) <= 1
    assert worker in started
    assert [thread for thread in started if thread.is_alive()] == [worker]


def test_background_expiry_tracks_shorter_and_longer_deadlines(scheduled_pools):
    (pool, _), scheduler, clock = scheduled_pools
    early_key, late_key = ("short",), ("long",)
    early = pool.state(early_key, 40, _MAXIMUM)
    late = pool.state(late_key, 50, _MAXIMUM)
    pool.capture(early_key, early, _HEADER)
    pool.capture(late_key, late, _HEADER)
    entry = ConnectionEntry(_Socket(), early)
    pool.put(early_key, entry, 10, _MAXIMUM)

    _advance(clock, scheduler, 109)
    assert entry.connection.close_count == 0
    assert early.turn_state_header
    _advance(clock, scheduler, 110)
    assert entry.connection.close_count == 1
    assert early.turn_state_header == ""

    assert pool.state(late_key, 50, _MAXIMUM) is late
    _advance(clock, scheduler, 151)
    assert late.turn_state_header == _HEADER["x-codex-turn-state"]
    _advance(clock, scheduler, 160)
    assert late.turn_state_header == ""
    assert pool.state(late_key, 10, _MAXIMUM) is not late


def test_background_expiry_keeps_state_refreshed_past_socket_deadline(scheduled_pools):
    (pool, _), scheduler, clock = scheduled_pools
    key = ("session",)
    state = pool.state(key, 10, _MAXIMUM)
    pool.capture(key, state, _HEADER)
    entry = ConnectionEntry(_Socket(), state)
    pool.put(key, entry, 10, _MAXIMUM)
    assert pool.state(key, 30, _MAXIMUM) is state

    _advance(clock, scheduler, 110)
    assert entry.connection.close_count == 1
    assert state.turn_state_header == _HEADER["x-codex-turn-state"]
    _advance(clock, scheduler, 130)
    assert state.turn_state_header == ""


def test_close_cancels_deadline_and_revokes_old_state(scheduled_pools):
    (pool, _), scheduler, clock = scheduled_pools
    key = ("session",)
    state = pool.state(key, 300, _MAXIMUM)
    pool.capture(key, state, _HEADER)
    entry = ConnectionEntry(_Socket(), state)
    pool.put(key, entry, 300, _MAXIMUM)

    pool.close()
    with scheduler._cv:
        assert not scheduler._pending
    assert entry.connection.close_count == 1
    assert state.turn_state_header == ""
    assert pool.take(key, state) is None
    _advance(clock, scheduler, 400)
    assert entry.connection.close_count == 1
    assert pool.state(key, 10, _MAXIMUM) is not state


def test_close_cancels_registration_before_scheduler_start(monkeypatch, scheduled_pools):
    (pool, _), scheduler, _ = scheduled_pools
    key = ("session",)
    registering = threading.Event()
    resume = threading.Event()
    start = scheduler.start

    def pause_start(call, delay):
        registering.set()
        assert resume.wait(timeout=5)
        start(call, delay)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as executor:
        patch.setattr(scheduler, "start", pause_start)
        request = executor.submit(pool.state, key, 300, _MAXIMUM)
        try:
            assert registering.wait(timeout=5)
            pool.close()
        finally:
            resume.set()
        old_state = request.result(timeout=5)

    with scheduler._cv:
        assert not scheduler._pending
        assert scheduler._thread is None
    assert pool.state(key, 10, _MAXIMUM) is not old_state


def test_failed_worker_start_can_retry_the_original_deadline(monkeypatch, scheduled_pools):
    (pool, _), scheduler, clock = scheduled_pools
    old_key, later_key = ("old",), ("later",)
    start = threading.Thread.start

    def fail_start(thread):
        if thread.name == "responses-ws-pool":
            raise RuntimeError("simulated scheduler thread start failure")
        return start(thread)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="simulated scheduler thread start failure"):
            pool.state(old_key, 10, _MAXIMUM)

    with scheduler._cv:
        assert not scheduler._pending
        assert not scheduler._heap

    old_state = pool._states[old_key]
    pool.capture(old_key, old_state, _HEADER)
    later_state = pool.state(later_key, 60, _MAXIMUM)
    pool.capture(later_key, later_state, _HEADER)
    _advance(clock, scheduler, 110)
    assert old_state.turn_state_header == ""
    assert later_state.turn_state_header == _HEADER["x-codex-turn-state"]


def test_claimed_expiry_cannot_replace_reopened_pool_deadline(monkeypatch, scheduled_pools):
    (pool, _), scheduler, clock = scheduled_pools
    key = ("session",)
    claimed = threading.Event()
    resume = threading.Event()
    timed_out = threading.Event()
    next_call = scheduler._next_call
    old_callback = None

    def pause_claimed_callback():
        pair = next_call()
        if pair is not None and pair[0] is old_callback:
            claimed.set()
            if not resume.wait(timeout=10):
                timed_out.set()
        return pair

    monkeypatch.setattr(scheduler, "_next_call", pause_claimed_callback)
    old_state = pool.state(key, 10, _MAXIMUM)
    old_callback = pool._timer.fn
    with scheduler._cv:
        clock.now = 110
        scheduler._cv.notify()
    try:
        assert claimed.wait(timeout=5)
        pool.close()
        state = pool.state(key, 50, _MAXIMUM)
        assert state is not old_state
        pool.capture(key, state, _HEADER)
        replacement = pool._timer
    finally:
        resume.set()

    _advance(clock, scheduler, 111)
    assert not timed_out.is_set()
    assert pool._timer is replacement
    with scheduler._cv:
        assert set(scheduler._pending) == {replacement}
    _advance(clock, scheduler, 160)
    assert state.turn_state_header == ""


class _RequestScope:
    pass


@pytest.mark.parametrize("first_operation", ["state", "put"])
def test_schedule_does_not_hold_request_context(first_operation, monkeypatch, scheduled_pools):
    (pool, _), scheduler, _ = scheduled_pools
    context = ContextVar("request_scope")
    key = ("session",)
    started_without_pool_lock = []
    start = threading.Thread.start

    def record_start(thread):
        if thread.name == "responses-ws-pool":
            started_without_pool_lock.append(not pool._lock.locked())
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", record_start)
    if first_operation == "put":
        state = pool.state(key, 300, _MAXIMUM)
        old_call = pool._timer
    value = _RequestScope()
    reference = weakref.ref(value)
    token = context.set(value)
    try:
        if first_operation == "state":
            pool.state(key, 300, _MAXIMUM)
        else:
            pool.put(key, ConnectionEntry(_Socket(), state), 150, _MAXIMUM)
            assert pool._timer is not old_call
    finally:
        context.reset(token)
    del value, token
    gc.collect()

    assert started_without_pool_lock == [True]
    assert reference() is None
    with scheduler._cv:
        assert len(scheduler._pending) == 1
