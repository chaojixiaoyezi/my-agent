from __future__ import annotations

import subprocess
import sys
import threading
import time
from concurrent.futures.thread import BrokenThreadPool
from queue import Empty

import pytest

from agent_py_agent.agent.concurrency import daemon_executor as module
from agent_py_agent.agent.concurrency.lifo_work_queue import CancellableWorkQueue


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.005)


@pytest.mark.parametrize("cancellable_queue", [False, True])
def test_three_bursts_retire_actual_workers_and_reinitialize(monkeypatch, cancellable_queue):
    monkeypatch.setattr(module, "DURABLE_EXECUTOR_IDLE_TIMEOUT_SECONDS", 0.04, raising=False)
    local = threading.local()
    initializer_threads = []

    def initialize(value):
        local.value = value
        initializer_threads.append(threading.current_thread())

    pool = module.DurableDaemonThreadPoolExecutor(4, "drain", initialize, ("owner",))
    if cancellable_queue:
        pool._work_queue = CancellableWorkQueue()

    def handle(barrier, release):
        barrier.wait(5)
        assert release.wait(5)
        worker = threading.current_thread()
        assert worker.daemon and local.value == "owner"
        return worker

    with pool:
        assert not pool._threads
        for _ in range(3):
            barrier = threading.Barrier(5)
            release = threading.Event()
            try:
                futures = [pool.submit(handle, barrier, release) for _ in range(4)]
                barrier.wait(5)
                assert len(pool._threads) == 4
            finally:
                release.set()
            workers = {future.result(5) for future in futures}
            assert len(workers) == 4
            for worker in workers:
                worker.join(5)
                assert not worker.is_alive()
            assert not pool._threads
    assert len(set(initializer_threads)) == 12


def test_submit_at_timeout_never_strands_work():
    class ControlledTimeoutQueue(CancellableWorkQueue):
        def get(self, block=True, timeout=None):
            if block and not first_timeout.is_set():
                first_timeout.set()
                assert release_timeout.wait(5)
                raise Empty
            return super().get(block, timeout)

    first_timeout, release_timeout = threading.Event(), threading.Event()
    with module.DurableDaemonThreadPoolExecutor(1) as pool:
        pool._work_queue = ControlledTimeoutQueue()
        try:
            first = pool.submit(threading.current_thread).result(5)
            assert first_timeout.wait(5)
            late = pool.submit(threading.current_thread)
        finally:
            release_timeout.set()
        assert late.result(5) is first


def test_shutdown_wait_joins_active_worker_and_cancels_queued_futures():
    started, release, finished = (threading.Event() for _ in range(3))
    pool = module.DurableDaemonThreadPoolExecutor(1)
    pool._work_queue = CancellableWorkQueue()

    def busy():
        started.set()
        assert release.wait(5)

    active = pool.submit(busy)
    assert started.wait(5)
    manually_cancelled = pool.submit(pytest.fail, "cancelled queue item ran")
    assert manually_cancelled.cancel()
    pool._work_queue.discard(manually_cancelled)
    pending = pool.submit(pytest.fail, "shutdown-cancelled queue item ran")

    def shutdown():
        pool.shutdown(wait=True, cancel_futures=True)
        finished.set()

    closer = threading.Thread(target=shutdown, daemon=True)
    closer.start()
    try:
        wait_until(pending.cancelled)
        assert not finished.is_set()
        with pytest.raises(RuntimeError, match="after shutdown"):
            pool.submit(lambda: None)
    finally:
        release.set()
        closer.join(5)
    assert finished.is_set()
    assert active.result(5) is None


def test_initializer_failure_retains_broken_pool_contract():
    def broken():
        raise ValueError("initializer refused")

    with module.DurableDaemonThreadPoolExecutor(2, initializer=broken) as pool:
        with pytest.raises(BrokenThreadPool):
            pool.submit(lambda: None).result(5)
        with pytest.raises(BrokenThreadPool):
            pool.submit(lambda: None)


def test_deferred_scheduler_retains_pending_obligation_then_restarts():
    scheduler = module.SharedDeferredCalls("retiring-deadline")
    callback_entered, release, observed = (threading.Event() for _ in range(3))
    seen = []

    def active():
        seen.append(threading.current_thread())
        callback_entered.set()
        assert release.wait(5)

    retiring = module.DeferredCall(active)
    far = module.DeferredCall(lambda: pytest.fail("cancelled deadline ran"))
    scheduler.start(far, 3600)
    scheduler.start(retiring, 0)
    assert callback_entered.wait(5)
    original = seen[0]
    try:
        far.cancel()
        later = module.DeferredCall(lambda: (seen.append(threading.current_thread()), observed.set()))
        scheduler.start(later, 0)
        assert original.is_alive()
    finally:
        release.set()
    assert observed.wait(5)
    original.join(5)
    assert not original.is_alive()
    assert seen == [original, original]

    observed.clear()
    scheduler.start(later, 0)
    assert observed.wait(5)
    assert seen[2] is not original
    seen[2].join(5)
    assert not seen[2].is_alive()


def test_deferred_cancel_last_distant_deadline_wakes_retirement():
    scheduler = module.SharedDeferredCalls("last-distant-deadline")
    distant = module.DeferredCall(lambda: pytest.fail("cancelled deadline ran"))
    scheduler.start(distant, 3600)
    thread = next(thread for thread in threading.enumerate() if thread.name == "last-distant-deadline")
    distant.cancel()
    thread.join(5)
    assert not thread.is_alive()


def test_wedged_daemon_job_cannot_hold_process_exit():
    script = """
import threading
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
entered = threading.Event()
def active():
    entered.set()
    threading.Event().wait()
pool = DurableDaemonThreadPoolExecutor(1)
pool.submit(active)
assert entered.wait(5)
pool.shutdown(wait=False)
print('daemon-exit-ready', flush=True)
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=12, check=True)
    assert result.stdout == "daemon-exit-ready\n"
