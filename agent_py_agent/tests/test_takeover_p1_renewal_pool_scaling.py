from __future__ import annotations

import threading
import time

from agent_py_agent.agent.concurrency import lease_scheduler


def _new_pool(*, idle_seconds=1):
    return lease_scheduler._FairRenewalExecutor(
        max_workers=9, owner_workers=8, max_queued=32, owner_queue=16,
        idle_seconds=idle_seconds,
    )


def _wait_until(predicate, limit=3):
    end = time.monotonic() + limit
    while not predicate():
        assert time.monotonic() < end
        time.sleep(0.005)


def test_short_renewal_bursts_drain_on_same_worker_before_growth(monkeypatch):
    now = [1.0]
    deadlines = []

    def schedule(call, delay):
        deadlines.append((call, delay))

    monkeypatch.setattr(lease_scheduler, "monotonic", lambda: now[0])
    monkeypatch.setattr(lease_scheduler.LEASE_TICKS, "start", schedule)

    with _new_pool() as pool:
        born = []
        start_worker = pool._start_worker

        def observe_birth():
            start_worker()
            born.append(len(pool._threads))

        monkeypatch.setattr(pool, "_start_worker", observe_birth)
        previous_workers = set()
        for _ in range(3):
            # 固定到期批次，worker 在整个提交批之后才能领取。
            with pool._cv:
                burst = [pool.try_submit("same-owner", threading.current_thread) for _ in range(10)]
                assert pool.snapshot()["workers"] == 1
            workers = {future.result(2) for future in burst}
            assert len(workers) == 1, "同一到期批次使用了额外续租工位"
            worker, = workers
            assert worker not in previous_workers
            previous_workers.add(worker)
            # 全空的独立批次会物理退场。同一批仍必须只出生一个工位。
            worker.join(2)
            assert not worker.is_alive()
            assert pool.snapshot()["workers"] == pool.snapshot()["active"] == 0
            assert len(deadlines) == 1
            callback, delay = deadlines.pop()
            assert 0 < delay <= lease_scheduler._LEASE_RENEW_SCALE_SECONDS * 1.01
            now[0] += delay
            callback.context.run(callback.fn)
            assert pool.snapshot()["workers"] == 0
        assert born == [1, 1, 1]
        assert pool.snapshot()["queue_high_water"] == 10


def test_real_blocked_work_keeps_cross_owner_capacity_then_retires_surplus():
    entered = set()
    condition = threading.Condition()
    release = threading.Event()

    def block(index):
        with condition:
            entered.add((index, threading.current_thread()))
            condition.notify()
        assert release.wait(5)
        return index

    pool = _new_pool(idle_seconds=2)
    try:
        slow = [pool.try_submit("held-owner", block, i) for i in range(8)]
        with condition:
            assert condition.wait_for(lambda: len(entered) == 8, timeout=2)
        assert len({worker for _, worker in entered}) == 8
        with pool._cv:
            others = [pool.try_submit(owner, str, owner) for owner in ("second-owner", "third-owner")]
        assert [future.result(2) for future in others] == ["second-owner", "third-owner"]
        assert not release.is_set()
        _wait_until(lambda: pool.snapshot()["active"] == 8, limit=2)
        assert pool.snapshot()["workers"] == 9
        with pool._cv:
            cohort = tuple(pool._threads)
        release.set()
        assert [future.result(2) for future in slow] == list(range(8))
        _wait_until(lambda: pool.snapshot()["workers"] == 0
                    and all(not worker.is_alive() for worker in cohort), limit=1.5)
        state = pool.snapshot()
        assert state["min_workers"] == state["active"] == state["queued"] == state["owners"] == 0
        restarted = pool.try_submit("later-owner", threading.current_thread).result(2)
        assert restarted not in cohort
        restarted.join(2)
        assert not restarted.is_alive()
        assert pool.snapshot()["workers"] == 0
    finally:
        release.set()
        pool.shutdown()
