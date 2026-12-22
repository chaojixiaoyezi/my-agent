"""Daemon-backed executor for durable, fenced work that may be abandoned.

The standard ``ThreadPoolExecutor`` registers non-daemon workers in CPython's
global exit hook.  Consequently, ``shutdown(wait=False)`` still cannot let the
interpreter exit while one worker is stuck in a provider or tool call.

The shared daemon pool preserves normal executor behavior, but workers are daemon threads and are not
registered in the global join table.  It is only appropriate when the work has
an authoritative durable lease/attempt record so a later process can recover it
and a stale worker is fenced from committing.  A pool whose accepted work must
finish before a normal exit passes ``join_at_exit=True`` and keeps the standard rule.
"""

from __future__ import annotations

import heapq
import itertools
import math
import os
import sys
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor, _base
from concurrent.futures import thread as futures_thread
from contextvars import Context, copy_context
from queue import Empty

# 共用调度线程用导入时绑定的单调钟（同 threading.Timer）：调用方或测试替换 time.monotonic 只改它自己的计时，拨不动全进程的到期堆。
from time import monotonic as _monotonic

from .lifo_work_queue import CancellableWorkQueue

# measured: 12-21 Linux，25 个窗口跑 6 分钟：30 秒改 1 秒，负载期平均常驻少 15%，每次答复的 CPU 不变；0.2 秒再少 11%，但 CPU 多 5%。
# 持久执行池的空闲工位默认保留时间。
DURABLE_EXECUTOR_IDLE_TIMEOUT_SECONDS = 1.0
# measured: S4-1h 60 会话门，1 秒宽限下每分钟约重建 9 次。
# 进程级延迟任务执行工位（每个调度器一条线程）的空闲保留时间。
RESIDENT_SCHEDULER_IDLE_GRACE_SECONDS = 30.0
# 非驻留延迟任务执行工位在空闲后回收前的等待时间。
DEFERRED_SCHEDULER_IDLE_GRACE_SECONDS = 1.0


def gateway_worker_idle_timeout(config) -> float:
    """将 Gateway 部署配置转换为执行器空闲预算；0 表示一直等到关闭。"""
    seconds = getattr(config, "gateway_worker_idle_retire_seconds", DURABLE_EXECUTOR_IDLE_TIMEOUT_SECONDS)
    return threading.TIMEOUT_MAX if seconds == 0 else seconds


def _take_until_drained(executor_ref, queue, credit):
    """非驻留工位不登记等待者。与 submit 共用原退役临界区，避免并发入队时遗漏最后一个任务。"""
    try:
        return queue.get_nowait() if credit is None else queue.get_after_worker_start(credit)
    except Empty:
        executor = executor_ref()
        if executor is None:
            return None
        with executor._shutdown_lock:
            try:
                return queue.get_nowait()
            except Empty:
                # 关停前入队的工作仍须取完。关停后线程集合留给 shutdown 的 join。
                if not executor._shutdown:
                    executor._threads.discard(threading.current_thread())
                return None


# LLM: 持久池工位循环：取项执行，空闲到期时在 _shutdown_lock 内复查队列后退役，关停时走标准哨兵退场。
# 函数用途: 运行持久守护池的一个工位线程直到退役或关停。
def _daemon_worker(executor_ref, queue, worker_context, initializer, initargs, idle_timeout, startup_credit=None):
    try:
        if worker_context is not None:
            worker_context.initialize()
        elif initializer is not None:
            initializer(*initargs)
    except BaseException:
        if startup_credit is not None:
            queue.cancel_worker_start(startup_credit)
        _base.LOGGER.critical("Exception in initializer:", exc_info=True)
        executor = executor_ref()
        if executor is not None:
            executor._initializer_failed()
        return

    try:
        # 空闲工位不常驻：3.14t 的每个线程各带一张引用计数表、一份跑过函数的字节码副本和自己的堆，闲着也不归还忙时的峰值。
        # measured: 12-21 Linux，40 个窗口停下 16 分钟后，每个闲置工位仍占约 7 MiB，所以空闲到期就退役（取活循环，不是重试）。
        while True:
            try:
                if idle_timeout == 0:
                    item = _take_until_drained(executor_ref, queue, startup_credit)
                    startup_credit = None
                    if item is None:
                        return
                elif startup_credit is None:
                    item = queue.get_nowait()
                else:
                    credit, startup_credit = startup_credit, None
                    item = queue.get_after_worker_start(credit)
            except Empty:
                if executor_ref() is None:
                    return
                try:
                    item = queue.get(block=True, timeout=idle_timeout)
                except Empty:
                    executor = executor_ref()
                    if executor is None:
                        return
                    # submit 先在同一把锁内入队再扩容。到期时重新取一次，
                    # 让已经入队的任务有 worker，或先注销自己再放行 submit。
                    with executor._shutdown_lock:
                        try:
                            item = queue.get_nowait()
                        except Empty:
                            # shutdown(wait=True) 随后会遍历线程集合。关停后只走
                            # 标准哨兵退场路径，保持该集合稳定，供调用者 join。
                            if not executor._shutdown:
                                executor._threads.discard(threading.current_thread())
                                return
                            continue
                    del executor

            if item is not None:
                if worker_context is None:
                    item.run()
                else:
                    item.run(worker_context)
                del item
                continue

            executor = executor_ref()
            if futures_thread._shutdown or executor is None or executor._shutdown:
                if executor is not None:
                    executor._shutdown = True
                queue.put(None)
                return
            del executor
    except BaseException:
        _base.LOGGER.critical("Exception in worker", exc_info=True)
    finally:
        if worker_context is not None:
            worker_context.finalize()


class DurableDaemonThreadPoolExecutor(ThreadPoolExecutor):
    """让已排空的线程退休，且进程退出时不等待卡住的持久租约工作。"""

    def __init__(
        self, max_workers=None, thread_name_prefix="", initializer=None, initargs=(), *,
        idle_timeout_seconds: float | None = None,
        account_worker_start: bool = False,
        join_at_exit: bool = False,
    ):
        super().__init__(max_workers, thread_name_prefix, initializer, initargs)
        # 进程正常退出时等已接受的工作做完，与标准库线程池相同；空闲工位由标准库退出钩子放一个空项叫醒，不拖延退出。
        self._join_at_exit = join_at_exit
        # 最近空闲的工位先接活。标准库队列先进先出，小流量会轮流唤醒每个工位，谁也等不到空闲到期。
        self._work_queue = CancellableWorkQueue()
        # 短执行片和长期同步运输有不同的复用窗口，由构造该池的宿主决定。
        timeout = DURABLE_EXECUTOR_IDLE_TIMEOUT_SECONDS if idle_timeout_seconds is None else idle_timeout_seconds
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("idle_timeout_seconds must be finite and non-negative")
        self._idle_timeout = timeout
        self._next_worker = itertools.count()
        # 用户 initializer 可能长时间持有启动阶段，不能把它计为即将可用的队列工位。
        self._account_worker_start = account_worker_start and initializer is None
        # T4-05：本线程正在本池 submit 里扩容时，扩容失败先记在这里，由 submit 决定撤回作业还是按已提交返回。
        self._submit_expansion = threading.local()

    # LLM: T4-05：标准库 submit 先把作业放进队列、再扩容；扩容抛错（起线程失败）时作业已在队列里，调用方却按“没交出去”
    #   回滚登记、归还额度，作业之后仍会被已有工位执行（额度重复归还、单飞被打破）。这里让提交原子化：扩容失败时取消
    #   本次作业的 Future；取消成功（还没有工位领走）就原样上抛，作业永不执行；已被工位领走（取消失败）说明作业确实在跑，
    #   记一条告警后按提交成功返回（KeyboardInterrupt 一类非 Exception 仍上抛）。不复制标准库 submit（3.12 与 3.14
    #   构造作业项的方式不同），只截住它调用的扩容。
    # 函数用途: 原子地提交作业：要么返回一个会执行的 Future，要么抛错且作业不会执行。
    def submit(self, fn, /, *args, **kwargs):
        state = self._submit_expansion
        state.active, state.error = True, None
        try:
            future = super().submit(fn, *args, **kwargs)
        finally:
            state.active = False
        error, state.error = state.error, None
        if error is not None:
            if future.cancel() or not isinstance(error, Exception):
                raise error
            _base.LOGGER.warning("Durable executor expansion failed after a worker took the work", exc_info=error)
        return future

    def saturated(self) -> bool:
        """仅作调度提示。扩容已到顶且没有多余等待工位时，调用方可直接接手短任务。"""
        return len(self._threads) >= self._max_workers and not self._work_queue.has_spare_worker()

    # LLM: T4-05：在本池 submit 里调用时把扩容失败交给 submit（见上）；工位线程里的补扩容照旧上抛给调用方处理。
    # 函数用途: 按需为本池补一个工位线程。
    def _adjust_thread_count(self) -> None:
        state = self._submit_expansion
        if not getattr(state, "active", False):
            self._start_worker_if_needed()
            return
        try:
            self._start_worker_if_needed()
        except BaseException as error:  # noqa: BLE001 交给 submit 撤回作业后原样上抛
            state.error = error

    # 函数用途: 队列里的作业多于空闲工位、且未到上限时起一个守护工位线程（起线程失败原样上抛）。
    def _start_worker_if_needed(self) -> None:
        if len(self._threads) >= self._max_workers:
            return
        queue = self._work_queue
        credit = None
        if self._account_worker_start:
            credit = queue.try_reserve_worker_start()
            if credit is None:
                return
        elif not queue.needs_worker():
            return

        def weakref_callback(_, work_queue=queue) -> None:
            work_queue.put(None)

        try:
            # 3.14 的 WorkItem.run 使用 WorkerContext，旧版使用独立 initializer。
            create_context = getattr(self, "_create_worker_context", None)
            context = create_context() if create_context is not None else None
            initializer = self._initializer if context is None else None
            initargs = self._initargs if context is None else ()
            kwargs = {"context": Context()} if hasattr(sys.flags, "thread_inherit_context") else {}
            timeout = None if self._idle_timeout == threading.TIMEOUT_MAX else self._idle_timeout
            args = (weakref.ref(self, weakref_callback), queue, context, initializer, initargs, timeout)
            if credit is not None:
                args += (credit,)
            thread = threading.Thread(
                name=f"{self._thread_name_prefix or self}_{next(self._next_worker)}",
                target=_daemon_worker,
                args=args,
                daemon=not self._join_at_exit,
                **kwargs,
            )
            thread.start()
            if self._join_at_exit:
                futures_thread._threads_queues[thread] = queue
        except BaseException:
            if credit is not None:
                queue.cancel_worker_start(credit)
            raise
        self._threads.add(thread)


class JobEndedError(RuntimeError):
    """一个作业没有按普通异常结束，例如插件或参数解析器调用了 sys.exit。"""


def job_result(future):
    """共享循环收取某个作业的结果：作业抛出的任何东西都只算这个作业失败，沿循环原有的失败处理，不能结束循环所在线程。"""
    error = future.exception()
    try:
        if error is None or isinstance(error, Exception):
            return future.result()
        raise JobEndedError(f"作业以 {type(error).__name__} 结束：{error}") from error
    finally:
        # 回溯会留住本帧；不在这里再持有已完成的 Future。
        del future, error


class DeferredCall:
    """可取消的短延时回调。调度器领取后取消不再撤回本次执行。"""

    __slots__ = ("fn", "context", "_lock", "_schedulers")

    def __init__(self, fn) -> None:
        self.fn, self.context = fn, copy_context()
        self._lock = threading.Lock()
        self._schedulers = weakref.WeakSet()

    def cancel(self) -> None:
        with self._lock:
            self.fn = self.context = None
            schedulers = tuple(self._schedulers)
            self._schedulers.clear()
        for scheduler in schedulers:
            scheduler._cancel(self)


class SharedDeferredCalls:
    """以一条懒启动的守护线程运行短回调，允许相邻刷新窗口复用线程。"""

    def __init__(self, name: str, *, resident: bool = False) -> None:
        self._name = name
        # S4-1h：进程级单例声明 resident：空闲宽限更长，负载下的流量间隙里不反复退场、重建线程；
        #   按对象或在测试里新建的调度器沿用 1 s 宽限。
        self._resident = resident
        self._idle_grace = RESIDENT_SCHEDULER_IDLE_GRACE_SECONDS if resident else DEFERRED_SCHEDULER_IDLE_GRACE_SECONDS
        self._cv = threading.Condition()
        self._heap = []
        self._seq = itertools.count()
        self._thread = None
        self._pending = {}
        self._cancelled = 0
        self._idle_since = None

    def _reset_after_fork(self) -> None:
        # 子进程仅能安排自己的期限，不能恢复父进程的线程、持锁对象或执行上下文。
        self.__init__(self._name, resident=self._resident)

    def start(self, call: DeferredCall, delay: float) -> None:
        deadline = _monotonic() + max(0.0, float(delay))
        with self._cv, call._lock:
            if call.fn is None:
                return
            self._idle_since = None
            # 只在登记时清理已取消的堆顶；它不能遮住后方更晚的有效期限。
            while self._cancelled and self._heap[0][2] not in self._pending:
                heapq.heappop(self._heap)
                self._cancelled -= 1
            earlier = not self._heap or deadline < self._heap[0][0]
            call._schedulers.add(self)
            self._pending[call] = self._pending.get(call, 0) + 1
            heapq.heappush(self._heap, (deadline, next(self._seq), call))
            if self._thread is None or not self._thread.is_alive():
                kwargs = {"context": Context()} if hasattr(sys.flags, "thread_inherit_context") else {}
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True, **kwargs)
                self._thread.start()
            elif earlier:
                self._cv.notify()

    def _cancel(self, call: DeferredCall) -> None:
        with self._cv:
            self._cancelled += self._pending.pop(call, 0)
            # 保留活跃项的原顺序，且取消项不会随长延时的堆无界积攒。
            if self._cancelled and 2 * self._cancelled >= len(self._heap):
                self._heap[:] = [item for item in self._heap if item[2] in self._pending]
                heapq.heapify(self._heap)
                self._cancelled = 0
            if not self._pending:
                self._idle_since = _monotonic()

    def _next_call(self):
        with self._cv:
            while True:
                if not self._heap:
                    # 流式尾块的相邻窗口通常在一秒内接续，避免每个窗口新起线程。
                    now = _monotonic()
                    if self._idle_since is None:
                        self._idle_since = now
                    idle_deadline = self._idle_since + self._idle_grace
                    if idle_deadline <= now:
                        # start 与退场共用条件锁，随后补入的任务一定能唤起工作线程。
                        self._thread = None
                        return None
                    self._cv.wait(idle_deadline - now)
                    continue
                deadline, _, call = self._heap[0]
                count = self._pending.get(call)
                if count is None:
                    heapq.heappop(self._heap)
                    self._cancelled -= 1
                    continue
                remaining = deadline - _monotonic()
                if remaining > 0:
                    # 取消不唤醒；即使最后一个远期任务被取消，仍须按原空闲宽限退场。
                    self._cv.wait(min(remaining, self._idle_grace, threading.TIMEOUT_MAX))
                    continue
                heapq.heappop(self._heap)
                with call._lock:
                    if count == 1:
                        del self._pending[call]
                        call._schedulers.discard(self)
                    else:
                        self._pending[call] = count - 1
                    return call.fn, call.context

    def _run(self) -> None:
        while True:
            pair = self._next_call()
            if pair is None:
                return
            fn, context = pair
            try:
                if fn is not None and context is not None:
                    context.run(fn)
            except Exception:
                sys.excepthook(*sys.exc_info())
            finally:
                del fn, context, pair


RUNTIME_DEADLINES = SharedDeferredCalls("runtime-deadline", resident=True)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=RUNTIME_DEADLINES._reset_after_fork)


__all__ = [
    "DeferredCall", "DurableDaemonThreadPoolExecutor", "JobEndedError", "RUNTIME_DEADLINES", "SharedDeferredCalls",
    "gateway_worker_idle_timeout", "job_result",
]
