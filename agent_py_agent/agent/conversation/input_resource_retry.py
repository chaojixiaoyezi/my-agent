"""为原资源锁的可中断重试计算受模型请求剩余时间约束的截止点。"""
import time
from collections.abc import Callable
from typing import TypeVar

from ..backends.request_scope import provider_request_timeout

# 同一次输入安全点的总等待预算，provider剩余时间只能进一步缩短。
INPUT_RESOURCE_RETRY_BUDGET_SECONDS = 5.0
# 事务退出后的资源忙检查间隔，等待仍可被原停止信号立即打断。
INPUT_RESOURCE_RETRY_INTERVAL_SECONDS = 0.05


def input_resource_deadline():
    started = time.monotonic()
    try:
        remaining = provider_request_timeout(INPUT_RESOURCE_RETRY_BUDGET_SECONDS)
    except TimeoutError:
        remaining = 0.0
    return started + min(INPUT_RESOURCE_RETRY_BUDGET_SECONDS, max(0.0, remaining))


_ReadResult = TypeVar("_ReadResult")


def read_after_contention(read: Callable[[], _ReadResult], error_type, transient) -> _ReadResult:
    """只在无锁、无事务时按原请求预算等待一次只读操作可用。"""
    deadline = None
    while True:
        try:
            return read()
        except error_type as exc:
            if not transient(exc):
                raise
            from ..common.cancellation import raise_if_cancelled
            from ..concurrency.interrupt import wait_interruptibly
            from ..concurrency.lock_order import held_locks
            from ..concurrency.retry import retry_remaining_seconds
            from ..io.sqlite_pool import thread_holds_sqlite_transaction

            if held_locks() or thread_holds_sqlite_transaction():
                raise
            raise_if_cancelled()
            if deadline is None:
                deadline = input_resource_deadline()
                remaining = retry_remaining_seconds()
                if remaining is not None:
                    deadline = min(deadline, time.monotonic() + remaining)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            wait_interruptibly(min(remaining, INPUT_RESOURCE_RETRY_INTERVAL_SECONDS))
            raise_if_cancelled()
            if time.monotonic() >= deadline:
                raise
