from __future__ import annotations

import gc
import threading
import time
import weakref
from contextvars import ContextVar

from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.tooling import liveness


def _liveness_threads():
    return [thread for thread in threading.enumerate() if thread.name.startswith("execution-liveness-")]


def _eventually(predicate, *, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_two_hundred_live_observers_dispatch_with_constant_threads_and_retire():
    all_pulsed = threading.Event()
    lock = threading.Lock()
    ids = set()
    scopes = set()
    context = ContextVar("heartbeat_test_owner", default=None)
    peaks = []
    count = 200

    def sink(event):
        with lock:
            ids.add(event["call_id"])
            scopes.add(context.get())
            peaks.append(len(_liveness_threads()))
            if len(ids) == count:
                all_pulsed.set()

    token = context.set("request-context")
    beats = [
        liveness.ActivityHeartbeat({"call_id": index}, sink=sink, interval_seconds=0.02)
        for index in range(count)
    ]
    try:
        for beat in beats:
            beat.start()
        assert all_pulsed.wait(4)
        assert max(peaks) <= liveness._DISPLAY_WORKERS + 1
        assert scopes == {None}
    finally:
        context.reset(token)
        for beat in beats:
            assert beat.close()

    _eventually(lambda: not _liveness_threads())
    with liveness._DEADLINES.condition:
        assert not liveness._DEADLINES._pending
        assert not liveness._DEADLINES._heap


def test_slow_owner_sink_does_not_block_another_owner_or_cancel():
    received = threading.Event()
    slow_entered = threading.Event()
    release_slow = threading.Event()
    slow_done = threading.Event()
    token = CancellationToken()
    published_after_cancel = []

    def slow_sink(event, *, still_current):
        slow_entered.set()
        try:
            assert release_slow.wait(5)
            if still_current():
                published_after_cancel.append(event)
        finally:
            slow_done.set()

    slow = liveness.ActivityHeartbeat({"call_id": "one"}, interval_seconds=0.01,
                                      cancellation_token=token, guarded_sink=slow_sink)
    fast = liveness.ActivityHeartbeat({"call_id": "two"}, sink=lambda _event: received.set(),
                                      interval_seconds=0.01)
    try:
        slow.start()
        assert slow_entered.wait(2)
        fast.start()
        assert received.wait(2)
        token.cancel()
        assert not slow.is_current()
        before_close = time.monotonic()
        assert not slow.close()
        assert time.monotonic() - before_close < 0.5
        assert not slow_done.is_set()
    finally:
        release_slow.set()
        fast.close()
        if slow_entered.is_set():
            assert slow_done.wait(2)
        assert slow.close()
    assert not published_after_cancel


def test_rapid_long_deadline_retirement_drops_observers_and_sink_references():
    def create_and_close():
        class Sink:
            def __call__(self, event):
                raise AssertionError("long deadline fired")

        sink = Sink()
        beat = liveness.ActivityHeartbeat({"call_id": "retired"}, sink=sink, interval_seconds=120)
        beat.start()
        assert beat.close()
        return weakref.ref(beat), weakref.ref(sink)

    refs = [create_and_close() for _ in range(200)]
    gc.collect()
    assert all(beat() is None and sink() is None for beat, sink in refs)
    with liveness._DEADLINES.condition:
        assert not liveness._DEADLINES._pending
        assert not liveness._DEADLINES._heap
