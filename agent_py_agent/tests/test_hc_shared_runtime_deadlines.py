"""共用期限堆保留对其他 owner、墙钟与控制观察的进展。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from agent_py_agent.agent.concurrency.daemon_executor import RUNTIME_DEADLINES, DeferredCall
from agent_py_agent.agent.concurrency.lease_scheduler import LEASE_TICKS, _FairRenewalExecutor
from agent_py_agent.agent.scheduler.timer_service import TimerService
from agent_py_agent.agent.tooling.liveness import ActivityHeartbeat


def test_eight_blocked_renewals_do_not_block_deadlines_or_other_owner():
    pool = _FairRenewalExecutor(max_workers=9, owner_workers=8, max_queued=32, owner_queue=16, idle_seconds=.1)
    first_eight = threading.Barrier(9, timeout=15)
    release = threading.Event()
    wall_hint = threading.Event()
    display_hint = threading.Event()
    displayed_by = []
    timer = TimerService(resample_seconds=.02)

    def hold_renewal():
        first_eight.wait()
        assert release.wait(15)

    def display(_payload):
        displayed_by.append(threading.current_thread().name)
        display_hint.set()

    beat = ActivityHeartbeat({}, sink=display, interval_seconds=.02)
    try:
        assert LEASE_TICKS is RUNTIME_DEADLINES
        original = [pool.try_submit("held owner", hold_renewal) for _ in range(8)]
        first_eight.wait()
        timer.bind("runtime_wake", wall_hint)
        timer.schedule(("other", "runtime_wake"), time.time() + .02)
        timer.start()
        beat.start()
        assert wall_hint.wait(5)
        assert display_hint.wait(5)
        other = pool.try_submit("other", lambda: threading.current_thread().name)
        assert other.result(timeout=5).startswith("lease-renew")
        assert all(not item.done() for item in original)
        assert displayed_by and all(name.startswith("execution-liveness-sink") for name in displayed_by)
        assert sum(item.name == "runtime-deadline" for item in threading.enumerate()) == 1
    finally:
        release.set()
        timer.stop(1)
        beat.close()
        pool.shutdown()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_child_can_schedule_but_does_not_inherit_parent_deadline():
    code = """
import os, threading, time
from agent_py_agent.agent.concurrency.daemon_executor import RUNTIME_DEADLINES, DeferredCall
from agent_py_agent.agent.scheduler.timer_service import TimerService
source_pid = os.getpid()
timer = TimerService(resample_seconds=.1)
timer.start()
r, w = os.pipe()
parent_own = threading.Event()
def original():
    os.write(w, b'p' if os.getpid() == source_pid else b'x')
    parent_own.set()
RUNTIME_DEADLINES.start(DeferredCall(original), .2)
pid = os.fork()
if pid == 0:
    fresh = threading.Event()
    timer.bind("runtime_wake", fresh)
    timer.schedule(("child", "runtime_wake"), time.time() + .02)
    timer.start()
    if not fresh.wait(2):
        os._exit(11)
    os.write(w, b'c')
    time.sleep(.35)
    os._exit(0)
got, status = os.waitpid(pid, 0)
assert got == pid and os.waitstatus_to_exitcode(status) == 0, status
assert parent_own.wait(2)
os.close(w)
data = os.read(r, 20)
os.close(r)
timer.stop(2)
assert sorted(data) == [99, 112], data
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_large_finite_deadline_does_not_stop_other_runtime_waiters():
    unexpected = threading.Event()
    ordinary = threading.Event()
    far = DeferredCall(unexpected.set)
    near = DeferredCall(ordinary.set)
    RUNTIME_DEADLINES.start(far, threading.TIMEOUT_MAX * 10)
    try:
        RUNTIME_DEADLINES.start(near, .02)
        assert ordinary.wait(3)
        assert not unexpected.is_set()
    finally:
        near.cancel()
        far.cancel()



def test_quiescent_renewal_pool_releases_last_worker_and_accepts_next_lease():
    pool = _FairRenewalExecutor(max_workers=9, owner_workers=8, max_queued=32, owner_queue=16, idle_seconds=30)
    try:
        first = pool.try_submit("first", lambda: threading.current_thread().name)
        first_name = first.result(timeout=5)
        deadline = time.monotonic() + 2
        while pool.snapshot()["workers"]:
            assert time.monotonic() < deadline
            time.sleep(.01)
        second = pool.try_submit("second", lambda: threading.current_thread().name)
        second_name = second.result(timeout=5)
        assert first_name.startswith("lease-renew") and second_name.startswith("lease-renew")
        assert second_name != first_name
    finally:
        pool.shutdown()
