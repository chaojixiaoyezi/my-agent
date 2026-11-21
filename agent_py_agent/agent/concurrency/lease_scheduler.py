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
from typing import ParamSpec, TypeVar

from .daemon_executor import SharedDeferredCalls

# 单 owner 的八个慢续约仍给其他 owner 留出至少一个工位。
LEASE_RENEW_WORKER_COUNT = 9
LEASE_RENEW_OWNER_WORKERS = 8
LEASE_RENEW_QUEUE_LIMIT = 4096
LEASE_RENEW_OWNER_QUEUE_LIMIT = 256
LEASE_RENEW_IDLE_SECONDS = 15.0
LEASE_RENEW_RETRY_LIMIT = 2
LEASE_RENEW_RETRY_DELAY_SECONDS = 0.03

_P = ParamSpec("_P")
_T = TypeVar("_T")


@dataclass
class _OwnerWork:
    pending: OrderedDict[Future, Callable] = field(default_factory=OrderedDict)
    running: int = 0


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
        self._counts: Counter = Counter()

    def try_submit(self, owner_key, fn, /, *args, **kwargs):
        """队列已满返回 None；已接收的作业使用标准 Future。"""
        call = partial(copy_context().run, fn, *args, **kwargs)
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
            if len(self._threads) < min(self._max_workers, self._active + self._eligible):
                kwargs = {"context": Context()} if hasattr(sys.flags, "thread_inherit_context") else {}
                worker = threading.Thread(
                    name=f"lease-renew_{next(self._thread_ids)}", target=self._work, daemon=True, **kwargs,
                )
                self._threads.add(worker)
                try:
                    worker.start()
                except BaseException:
                    self._threads.remove(worker)
                    self._remove_pending(owner_key, future)
                    raise
            self._cv.notify()
        future.add_done_callback(partial(self._forget_cancelled, owner_key))
        return future

    def submit(self, fn, /, *args, **kwargs):
        """保留原 Executor 调用形状；新调用使用显式 owner 的 try_submit。"""
        future = self.try_submit(None, fn, *args, **kwargs)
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

    def _work(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._runnable or self._closed, self._idle_seconds)
                if not self._runnable:
                    self._threads.remove(threading.current_thread())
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
                    self._cv.notify()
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
                    "io_error", "retries", "retry_exhausted",
                )},
            }

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._cv:
            self._closed = True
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


LEASE_TICKS = SharedDeferredCalls("lease-scheduler")
LEASE_RENEWS = _FairRenewalExecutor(
    max_workers=LEASE_RENEW_WORKER_COUNT, owner_workers=LEASE_RENEW_OWNER_WORKERS,
    max_queued=LEASE_RENEW_QUEUE_LIMIT, owner_queue=LEASE_RENEW_OWNER_QUEUE_LIMIT,
    idle_seconds=LEASE_RENEW_IDLE_SECONDS,
)


def try_submit_renewal(
    owner_key: Hashable, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs,
) -> Future[_T] | None:
    """无阻塞提交一次续约，队列满时返回 None 且不启动工作。"""
    return LEASE_RENEWS.try_submit(owner_key, fn, *args, **kwargs)


def renewal_executor_snapshot():
    """公开聚合计数，不暴露 owner、路径或回调。"""
    return LEASE_RENEWS.snapshot()


__all__ = [
    "LEASE_RENEWS", "LEASE_RENEW_WORKER_COUNT", "LEASE_TICKS",
    "renewal_executor_snapshot", "try_submit_renewal",
]
