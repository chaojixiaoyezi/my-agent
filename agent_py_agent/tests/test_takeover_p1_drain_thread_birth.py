"""原线程池闲退、代次重生及关闭证明。"""

import copy
import threading
import time

import pytest

from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.gateway_parts.multiprocess_drain_resources import (
    DrainResource,
    executor_threads,
)


def test_idle_workers_do_not_accumulate_across_real_births():
    resource = DrainResource("control", "turnover")
    with DurableDaemonThreadPoolExecutor(
        max_workers=1, idle_timeout_seconds=0.01, initializer=resource.remember_current_thread,
    ) as pool:
        resource.bind_executor(pool)
        previous = None
        for _ in range(24):
            worker = pool.submit(threading.current_thread).result(timeout=5)
            assert resource.has_worker_birth(worker)
            assert worker is not previous
            if previous is not None:
                assert not resource.has_worker_birth(previous)
            assert len(resource._born_threads) == 1
            worker.join(timeout=5)
            assert not worker.is_alive() and not executor_threads(pool)
            previous = worker
        resource.stop()
        assert resource.observe(time.monotonic() + 1) == "settled"


def test_birth_is_owned_by_actual_worker_and_requires_original_object():
    resource = DrainResource("control", "identity")
    with DurableDaemonThreadPoolExecutor(
        max_workers=1, idle_timeout_seconds=30, initializer=resource.remember_current_thread,
    ) as pool:
        resource.bind_executor(pool)
        worker = pool.submit(threading.current_thread).result(timeout=5)
        copied = copy.copy(worker)
        assert copied.ident == worker.ident
        assert not resource.has_worker_birth(copied)
        with pytest.raises(ValueError, match="drain_duplicate_worker_birth"):
            pool.submit(resource.remember_current_thread).result(timeout=5)
        assert set(resource._born_threads) == {worker}
        resource.stop()
        assert resource.observe(time.monotonic() + 5) == "settled"
        for unproven in (copied, object()):
            with pool._shutdown_lock:
                pool._threads.add(unproven)
            try:
                assert resource.observe(time.monotonic()) == "unknown"
            finally:
                with pool._shutdown_lock:
                    pool._threads.remove(unproven)
        with pytest.raises(ValueError, match="drain_original_worker_required"):
            resource.remember_current_thread()
        assert resource.observe(time.monotonic()) == "unknown"


def test_shutdown_waits_for_unconfirmed_birth_and_pending_work():
    resource = DrainResource("control", "pending")
    initializer_entered = threading.Event()
    allow_birth = threading.Event()
    work_entered = threading.Event()
    allow_finish = threading.Event()

    def initializer():
        initializer_entered.set()
        assert allow_birth.wait(5)
        resource.remember_current_thread()

    def work():
        work_entered.set()
        assert allow_finish.wait(5)

    with DurableDaemonThreadPoolExecutor(max_workers=1, initializer=initializer) as pool:
        resource.bind_executor(pool)
        first = pool.submit(work)
        pending = pool.submit(threading.current_thread)
        try:
            assert initializer_entered.wait(5)
            resource.stop()
            assert resource.observe(time.monotonic()) == "unknown"
            allow_birth.set()
            assert work_entered.wait(5)
            assert resource.observe(time.monotonic()) == "running"
            assert not pending.done()
        finally:
            allow_birth.set()
            allow_finish.set()
        first.result(timeout=5)
        worker = pending.result(timeout=5)
        assert resource.observe(time.monotonic() + 5) == "settled"
        assert resource.has_worker_birth(worker) and not worker.is_alive()
        resource.retain_fault(RuntimeError("missing birth acknowledgement"))
        assert resource.observe(time.monotonic()) == "unknown"


def test_worker_removed_from_pool_can_still_be_physically_alive(monkeypatch):
    from agent_py_agent.agent.concurrency import daemon_executor

    original = daemon_executor._daemon_worker
    retired = threading.Event()
    allow_exit = threading.Event()
    former = []
    resource = DrainResource("control", "retiring")

    def pause_after_pool_deregistration(*args):
        original(*args)
        if threading.current_thread() in former:
            retired.set()
            assert allow_exit.wait(5)

    monkeypatch.setattr(daemon_executor, "_daemon_worker", pause_after_pool_deregistration)
    with DurableDaemonThreadPoolExecutor(
        max_workers=1, idle_timeout_seconds=0.05, initializer=resource.remember_current_thread,
    ) as pool:
        resource.bind_executor(pool)
        def first_generation():
            former.append(threading.current_thread())

        pool.submit(first_generation).result(timeout=5)
        try:
            assert retired.wait(5)
            assert former[0].is_alive() and not executor_threads(pool)
            successor = pool.submit(threading.current_thread).result(timeout=5)
            assert successor is not former[0] and resource.has_worker_birth(former[0])
            resource.stop()
            assert resource.observe(time.monotonic()) == "running"
        finally:
            allow_exit.set()
        assert resource.observe(time.monotonic() + 5) == "settled"


def test_unacknowledged_start_keeps_generic_pool_drain_unknown(monkeypatch):
    resource = DrainResource("control", "lost-ack")
    started = []
    original_start = threading.Thread.start

    def start_without_ack(thread):
        original_start(thread)
        if thread.name.startswith("birth-ack"):
            started.append(thread)
            raise RuntimeError("test lost start acknowledgement")

    monkeypatch.setattr(threading.Thread, "start", start_without_ack)
    with DurableDaemonThreadPoolExecutor(
        max_workers=1, thread_name_prefix="birth-ack", initializer=resource.remember_current_thread,
    ) as pool:
        resource.bind_executor(pool)
        with pytest.raises(RuntimeError, match="test lost start acknowledgement"):
            pool.submit(threading.current_thread)
        assert len(started) == 1
        started[0].join(timeout=5)
        assert not started[0].is_alive() and not executor_threads(pool)
        resource.stop()
        assert resource.observe(time.monotonic() + 5) == "unknown"
