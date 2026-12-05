"""进程共享的到期堆与按 owner 隔离的有界租约执行器。"""
from __future__ import annotations

import itertools
import sys
import threading
from collections import Counter, OrderedDict
from collections.abc import Callable, Hashable
from concurrent.futures import Executor, Future
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import TypeVar

from .daemon_executor import RUNTIME_DEADLINES, DeferredCall

# 单 owner 的八个慢续约仍给其他 owner 留出至少一个工位。
LEASE_RENEW_WORKER_COUNT = 9
# 同一所有者可同时占用的续租工作线程数。
LEASE_RENEW_OWNER_WORKERS = 8
# 续租调度器内所有所有者合计可排队的工作项数。
LEASE_RENEW_QUEUE_LIMIT = 4096
# 每个所有者可排队等待续租处理的工作项数。
LEASE_RENEW_OWNER_QUEUE_LIMIT = 256
# 续租工作线程空闲后可保留的时间。
LEASE_RENEW_IDLE_SECONDS = 15.0
# 调度器观察到续租积压后允许增开工位前的等待时间。
_LEASE_RENEW_SCALE_SECONDS = 0.1
# 额外续租线程在收缩前允许保持空闲的最长时间。
_LEASE_RENEW_SURPLUS_IDLE_SECONDS = 0.25
# 续租工作项可重新提交的次数上限。
LEASE_RENEW_RETRY_LIMIT = 2
# 一次续租失败后安排重试的最长延迟。
LEASE_RENEW_RETRY_DELAY_SECONDS = 0.03

_T = TypeVar("_T")
_NO_ARG = object()


@dataclass
class _OwnerWork:
    pending: OrderedDict[Future, Callable] = field(default_factory=OrderedDict)
    running: int = 0


def _run_renewal_callback(fn: Callable[..., _T], arg: object = _NO_ARG) -> _T:
    from ..io.sqlite_pool import sqlite_capacity_class

    # 必须在提交者 Context 已恢复后的 worker 里绑定；外层标记会被 Context.run 覆盖。
    with sqlite_capacity_class("renewal"):
        if arg is _NO_ARG:
            return fn()
        return fn(arg)


class _FairRenewalExecutor(Executor):
    """按 owner 轮转可运行工作；完成和取消后清理空 owner 桶。"""

    def __init__(self, *, max_workers, owner_workers, max_queued, owner_queue, idle_seconds):
        self._max_workers = max_workers
        self._owner_workers = owner_workers
        self._max_queued = max_queued
        self._owner_queue = owner_queue
        self._idle_seconds = idle_seconds
        self._cv = threading.Condition()
        self._owners: dict[object, _OwnerWork] = {}
        self._runnable: OrderedDict[object, None] = OrderedDict()
        self._threads: set[threading.Thread] = set()
        self._thread_ids = itertools.count()
        self._queued = self._active = self._eligible = 0
        self._closed = False
        self._pressure_at: float | None = None
        self._scale_call: DeferredCall | None = None
        self._counts: Counter = Counter()

    def try_submit(self, owner_key, fn, arg=_NO_ARG, /):
        """队列已满返回 None；已接收的作业使用标准 Future。"""
        call = partial(copy_context().run, _run_renewal_callback, fn, arg)
        with self._cv:
            if self._closed:
                raise RuntimeError("lease renewal executor has shut down")
            owner = self._owners.get(owner_key)
            if self._queued >= self._max_queued or (owner is not None and len(owner.pending) >= self._owner_queue):
                self._counts["queue_rejected"] += 1
                return None
            if owner is None:
                owner = self._owners[owner_key] = _OwnerWork()
            eligible = self._eligible_count(owner)
            future = Future()
            owner.pending[future] = call
            self._queued += 1
            self._counts["queue_high_water"] = max(self._counts["queue_high_water"], self._queued)
            self._update_owner(owner_key, owner, eligible)
            if not self._threads:
                try:
                    self._start_worker()
                except BaseException:
                    self._remove_pending(owner_key, future)
                    raise
            self._track_pressure()
            self._cv.notify()
        future.add_done_callback(partial(self._forget_cancelled, owner_key))
        return future

    def _start_worker(self):
        kwargs = {"context": Context()} if hasattr(sys.flags, "thread_inherit_context") else {}
        worker = threading.Thread(
            name=f"lease-renew_{next(self._thread_ids)}", target=self._work, daemon=True, **kwargs,
        )
        worker.start()
        self._threads.add(worker)

    def _demand(self):
        return min(self._max_workers, self._active + self._eligible)

    def _track_pressure(self):
        """首个工位立即启动，只有持续超过现有工位的需求才扩容。"""
        if self._closed or self._demand() <= len(self._threads):
            self._pressure_at = None
            return
        if self._pressure_at is None:
            self._pressure_at = monotonic()
        if self._scale_call is None:
            remaining = self._pressure_at + _LEASE_RENEW_SCALE_SECONDS - monotonic()
            # 不从提交者复制 owner context，且每个池最多一个等待中的扩容检查。
            call = Context().run(DeferredCall, self._scale_if_needed)
            self._scale_call = call
            try:
                LEASE_TICKS.start(call, remaining)
            except RuntimeError:
                call.cancel()
                self._scale_call = None
                self._counts["worker_start_failed"] += 1

    def _scale_if_needed(self):
        with self._cv:
            self._scale_call = None
            if self._closed or self._pressure_at is None:
                return
            if monotonic() < self._pressure_at + _LEASE_RENEW_SCALE_SECONDS:
                self._track_pressure()
                return
            target = self._demand()
            try:
                while len(self._threads) < target:
                    self._start_worker()
            except RuntimeError:
                # 保留已接收 Future，现有工位仍可继续处理。
                self._counts["worker_start_failed"] += 1
                self._pressure_at = monotonic()
            self._track_pressure()

    def submit(self, fn, /, *args, **kwargs):
        """保留原 Executor 调用形状；新调用使用显式 owner 的 try_submit。"""
        call = partial(fn, *args, **kwargs) if args or kwargs else fn
        future = self.try_submit(None, call)
        if future is None:
            raise RuntimeError("lease renewal queue is full; retry from the deadline scheduler")
        return future

    def _eligible_count(self, owner):
        return min(len(owner.pending), self._owner_workers - owner.running)

    def _update_owner(self, owner_key, owner, previous_eligible):
        eligible = self._eligible_count(owner)
        self._eligible += eligible - previous_eligible
        if eligible:
            self._runnable[owner_key] = None
        else:
            self._runnable.pop(owner_key, None)
        if not owner.pending and not owner.running:
            del self._owners[owner_key]

    def _remove_pending(self, owner_key, future):
        owner = self._owners.get(owner_key)
        if owner is not None and future in owner.pending:
            eligible = self._eligible_count(owner)
            del owner.pending[future]
            self._queued -= 1
            self._update_owner(owner_key, owner, eligible)

    def _forget_cancelled(self, owner_key, future):
        if future.cancelled():
            with self._cv:
                self._remove_pending(owner_key, future)
                self._track_pressure()

    def _take(self):
        key, _ = self._runnable.popitem(last=False)
        owner = self._owners[key]
        eligible = self._eligible_count(owner)
        future, function = owner.pending.popitem(last=False)
        owner.running += 1
        self._queued -= 1
        self._active += 1
        self._update_owner(key, owner, eligible)
        return key, owner, future, function

    def _wait_for_work(self):
        idle_since = monotonic()
        while not self._runnable and not self._closed:
            # 短暂空档只保留最后一个工位；全空超过短窗口仍会物理退场。
            quiescent = not self._active and not self._queued
            if quiescent and len(self._threads) > 1:
                return False
            # 慢任务仍在执行时保留一个空余工位，其他 owner 可以立即推进。
            warm_workers = max(1, self._active + 1)
            idle_limit = self._idle_seconds
            if quiescent or len(self._threads) > warm_workers:
                idle_limit = min(idle_limit, _LEASE_RENEW_SURPLUS_IDLE_SECONDS)
            remaining = idle_since + idle_limit - monotonic()
            if remaining <= 0 or not self._cv.wait(remaining):
                break
        return bool(self._runnable)

    def _work(self):
        while True:
            with self._cv:
                if not self._wait_for_work():
                    self._threads.remove(threading.current_thread())
                    self._cv.notify_all()
                    return
                key, owner, future, function = self._take()
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        result = function()
                    except BaseException as exc:
                        future.set_exception(exc)
                    else:
                        future.set_result(result)
                        del result
            finally:
                with self._cv:
                    eligible = self._eligible_count(owner)
                    owner.running -= 1
                    self._active -= 1
                    self._update_owner(key, owner, eligible)
                    self._track_pressure()
                    self._cv.notify_all()
                del key, owner, future, function

    def count(self, event):
        with self._cv:
            self._counts[event] += 1

    def snapshot(self):
        with self._cv:
            return {
                "workers": len(self._threads), "min_workers": 0, "max_workers": self._max_workers,
                "active": self._active, "queued": self._queued, "owners": len(self._owners),
                "owner_worker_limit": self._owner_workers, "queue_limit": self._max_queued,
                "owner_queue_limit": self._owner_queue, "idle_seconds": self._idle_seconds,
                **{name: self._counts[name] for name in (
                    "queue_rejected", "queue_high_water", "renewed", "busy_unknown", "fenced",
                    "io_error", "retries", "retry_exhausted", "worker_start_failed",
                )},
            }

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._cv:
            self._closed = True
            if self._scale_call is not None:
                self._scale_call.cancel()
                self._scale_call = None
            workers = tuple(self._threads)
            futures = [future for owner in self._owners.values() for future in owner.pending] if cancel_futures else ()
            self._cv.notify_all()
        for future in futures:
            future.cancel()
        if wait:
            for worker in workers:
                worker.join()


class RenewalRetryBudget:
    """一次心跳周期的重试预算；unknown 既不记成功也不刷新持久期限。"""

    def __init__(self):
        self._retries = 0

    def reset(self):
        self._retries = 0

    def next_delay(self, interval):
        if self._retries >= LEASE_RENEW_RETRY_LIMIT:
            self.reset()
            LEASE_RENEWS.count("retry_exhausted")
            return interval
        self._retries += 1
        LEASE_RENEWS.count("retries")
        return min(LEASE_RENEW_RETRY_DELAY_SECONDS, interval / (LEASE_RENEW_RETRY_LIMIT + 1))


LEASE_TICKS = RUNTIME_DEADLINES
LEASE_RENEWS = _FairRenewalExecutor(
    max_workers=LEASE_RENEW_WORKER_COUNT, owner_workers=LEASE_RENEW_OWNER_WORKERS,
    max_queued=LEASE_RENEW_QUEUE_LIMIT, owner_queue=LEASE_RENEW_OWNER_QUEUE_LIMIT,
    idle_seconds=LEASE_RENEW_IDLE_SECONDS,
)


def try_submit_renewal(
    owner_key: Hashable, fn: Callable[..., _T], arg: object = _NO_ARG, /,
) -> Future[_T] | None:
    """无阻塞提交一次续约，队列满时返回 None 且不启动工作。"""
    return LEASE_RENEWS.try_submit(owner_key, fn, arg)


def renewal_executor_snapshot():
    """公开聚合计数，不暴露 owner、路径或回调。"""
    return LEASE_RENEWS.snapshot()


__all__ = [
    "LEASE_RENEWS", "LEASE_RENEW_WORKER_COUNT", "LEASE_TICKS",
    "renewal_executor_snapshot", "try_submit_renewal",
]
