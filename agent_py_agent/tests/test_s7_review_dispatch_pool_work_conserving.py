"""T7-04/T7-05：受管后台派工池工作保守、交接失败必落定且不停摆、停机取消归还工位；排队中的启动不被当成残留。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background.dispatch_pool import (
    BackgroundDispatchRejectedError,
    ManagedBackgroundDispatchPool,
)
from agent_py_agent.agent.common.queued_launch_registry import queued_launch_held
from agent_py_agent.agent.subagents.process_control import background_start_record_stale


# 函数用途: 建一个不看内存余量的小池。
def _pool(workers):
    return ManagedBackgroundDispatchPool(max_workers=workers, max_queued=16, resident_core=False,
                                         memory_headroom_low=lambda: False)


# 类用途: 可控的阻塞作业：开跑时记一笔，等测试放行才结束。
class _Job:
    # 函数用途: 初始化开跑与放行信号。
    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()

    # 函数用途: 作业体：标记开跑，等放行。
    def __call__(self):
        self.started.set()
        self.release.wait(10)


# 函数用途: 遗留的饥饿记录（owner 已不在排队）不能让空闲工位闲着：同一 owner 的第二个作业照样立即开工。
def test_stale_starvation_does_not_leave_idle_workers():
    pool = _pool(2)
    pool._fair.note_full("owner/ghost", 0, 0, time.monotonic())
    first, second = _Job(), _Job()
    try:
        assert pool.submit(owner_key="owner/a", launch_id="bg-1", fn=first).status == "started"
        assert first.started.wait(5)
        assert pool.submit(owner_key="owner/a", launch_id="bg-2", fn=second).status == "started"
        assert second.started.wait(5)
    finally:
        first.release.set()
        second.release.set()
        assert pool.wait_idle(5)
        pool.shutdown()


# 函数用途: 池满被拒的 owner 不在排队，不能登记成饥饿 owner（否则会在保留期内压住别人的出队与开工）。
def test_pool_full_rejection_records_no_starvation():
    pool = ManagedBackgroundDispatchPool(max_workers=1, max_queued=0, resident_core=False,
                                         memory_headroom_low=lambda: False)
    blocker = _Job()
    try:
        pool.submit(owner_key="owner/a", launch_id="bg-1", fn=blocker)
        assert blocker.started.wait(5)
        with pytest.raises(BackgroundDispatchRejectedError):
            pool.submit(owner_key="owner/b", launch_id="bg-2", fn=lambda: None)
        assert "owner/b" not in pool._fair._starved
    finally:
        blocker.release.set()
        assert pool.wait_idle(5)
        pool.shutdown()


# 函数用途: 排队作业交接执行器失败时调用落定回调，并继续把后面的排队作业开出去，不停在 active=0、queued>0。
def test_failed_hand_off_is_settled_and_queue_keeps_draining():
    pool = _pool(1)
    blocker, survivor = _Job(), _Job()
    settled = []
    real_submit = pool._executor.submit
    failures = {"left": 1}

    # 函数用途: 第一次交接排队作业时模拟起线程失败，之后照常提交。
    def flaky_submit(fn, job):
        if job.launch_id == "bg-2" and failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("can't start new thread")
        return real_submit(fn, job)

    try:
        assert pool.submit(owner_key="owner/a", launch_id="bg-1", fn=blocker).status == "started"
        assert blocker.started.wait(5)
        assert pool.submit(owner_key="owner/b", launch_id="bg-2", fn=lambda: None,
                           on_rejected=settled.append).status == "queued"
        assert pool.submit(owner_key="owner/c", launch_id="bg-3", fn=survivor).status == "queued"
        pool._executor.submit = flaky_submit
        blocker.release.set()
        assert survivor.started.wait(5)
        assert len(settled) == 1 and isinstance(settled[0], RuntimeError)
    finally:
        blocker.release.set()
        survivor.release.set()
        assert pool.wait_idle(5)
        snap = pool.snapshot()
        assert (snap["active"], snap["queued"]) == (0, 0)
        pool.shutdown()


# 函数用途: 执行器停机取消了还没开跑的 Future 时，作业占的工位归还，wait_idle 不会永远等。
def test_cancelled_future_returns_the_worker():
    pool = _pool(1)

    # 函数用途: 模拟停机竞态：交出去的作业 Future 立即被取消。
    def cancelled_submit(_fn, _job):
        future = Future()
        future.cancel()
        return future

    pool._executor.submit = cancelled_submit
    assert pool.submit(owner_key="owner/a", launch_id="bg-1", fn=lambda: None).status == "started"
    snap = pool.snapshot()
    assert (snap["active"], snap["dropped_on_shutdown"]) == (0, 1)
    assert pool.wait_idle(0.5)
    pool.shutdown()


# 函数用途: T7-05：排队中的进程内启动没有 pid 也没有心跳，记录再旧也不判残留；Q-01：出队开跑后池仍持有到作业结束
#   （批内 runner 可能还在准入闸门排队），作业结束后才回到心跳/时效判定。
def test_queued_launch_is_not_reclaimed_as_stale():
    pool = _pool(1)
    blocker, queued = _Job(), _Job()
    task = SimpleNamespace(attributes={})
    record = {"launch_id": "bg-q", "updated_at": time.time() - 3600}
    try:
        pool.submit(owner_key="owner/a", launch_id="bg-1", fn=blocker)
        assert blocker.started.wait(5)
        assert pool.submit(owner_key="owner/b", launch_id="bg-q", fn=queued).status == "queued"
        assert queued_launch_held("bg-q") and background_start_record_stale(task, record) is False
        blocker.release.set()
        assert queued.started.wait(5)
        assert queued_launch_held("bg-q") and background_start_record_stale(task, record) is False
        queued.release.set()
        assert pool.wait_idle(5)
        assert not queued_launch_held("bg-q") and background_start_record_stale(task, record) is True
    finally:
        blocker.release.set()
        queued.release.set()
        assert pool.wait_idle(5)
        pool.shutdown()
    pool2 = _pool(1)
    blocker2 = _Job()
    try:
        pool2.submit(owner_key="owner/a", launch_id="bg-1b", fn=blocker2)
        assert blocker2.started.wait(5)
        pool2.submit(owner_key="owner/b", launch_id="bg-dropped", fn=lambda: None)
        assert queued_launch_held("bg-dropped")
    finally:
        pool2.shutdown()
        blocker2.release.set()
    assert not queued_launch_held("bg-dropped")
