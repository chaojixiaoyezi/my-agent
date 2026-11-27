from __future__ import annotations

# LLM: S7-1（决策 D-3 方案 A）Gateway 托管后台派工受管池：取代每次派工裸起 threading.Thread，
#   使用独立的 DurableDaemonThreadPoolExecutor（resident_core=True）与有界 owner 公平队列，
#   工位数按 I/O 型在途上限 gateway_global_inflight_limit 的生效值（T7-10：工位只是等子代理的协调线程，整批占到收尾，
#   长期值守批次不能按进程 RSS 公式的十几个工位把全 Gateway 派工堵死；子代理真并发另由 runner 准入闸门统一限住），
#   无容量画像（CLI、单测）时仍取下限 4，绝不占用前台 HTTP 请求车道。
#   提交时先检查 S5-9 foreground_memory_headroom_low()，余量吃紧或队列满时抛出携带 reason_code 的
#   BackgroundDispatchRejectedError（RuntimeError 子类），由调用方按线程创建失败路径记 failed 并保留可回收预留；
#   所有作业在独立 Context().run(...) 与 register_interruptible(f"my-agent-{launch_id}") 内执行并在 finally 清空引用。
# 模块用途: 提供有界、owner 公平、内存余量感知且支持有界停机的进程内后台派工池与进程级单例。
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass
from functools import partial
from typing import Any

from ....common import capacity_profile, memory_headroom
from ....common.owner_fair_share import ContentionFairShare
from ....common.queued_launch_registry import hold_queued_launch, release_queued_launch
from ....concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ....concurrency.interrupt import register_interruptible
from ....observability import health_metrics

# 后台派工受管池默认最小工作线程数（个）：无容量画像或小核宿主上的保守下限。
BACKGROUND_DISPATCH_MIN_WORKERS_COUNT = 4
# 后台派工受管池有界等待队列容量下限（个）：防止突发派工无界堆积或裸起替代线程。
BACKGROUND_DISPATCH_MIN_QUEUED_COUNT = 64
# 后台派工受管池相对工作线程数的排队倍率（个）：默认队列上限取 max(下限, 工作线程数 × 倍率)。
BACKGROUND_DISPATCH_QUEUE_PER_WORKER_COUNT = 8
# 后台派工受管池健康快照按活跃数排序最多展示的 owner 数量上限（个）。
BACKGROUND_DISPATCH_SNAPSHOT_TOP_OWNERS_COUNT = 8

DISPATCH_POOL_FULL_REASON = "dispatch_pool_full"
DISPATCH_POOL_SHUTDOWN_REASON = "dispatch_pool_shutdown"

# 模块日志记录器，仅记录受管后台派工池的异常作业与退场失败。
_logger = logging.getLogger(__name__)
# 进程级受管后台派工池单例锁。
_pool_lock = threading.Lock()
# 进程级受管后台派工池单例（懒创建，Gateway 退出托管作用域时有界停机并清空）。
_pool: ManagedBackgroundDispatchPool | None = None


# 类用途: 表示后台派工受管池因前台内存余量低、队列已满或池已停机拒绝提交的结构化运行时异常。
class BackgroundDispatchRejectedError(RuntimeError):
    # 函数用途: 构造带结构化 reason_code 的后台派工拒绝异常。
    def __init__(self, message: str, *, reason_code: str) -> None:
        RuntimeError.__init__(self, message)
        self.reason_code = str(reason_code or "")


# 类用途: 表示一次提交到后台派工受管池的接纳回执（如实区分立即开工 started 与进入队列 queued）。
@dataclass(frozen=True, slots=True)
class BackgroundDispatchSubmission:
    status: str
    launch_id: str
    thread_name: str
    owner_key: str
    queued_depth: int


# 类用途: 保存排队中后台派工条目的最小负载；开工或停机丢弃时立即清空全部可调用与参数引用。
class _PendingDispatchJob:
    __slots__ = ("owner_key", "launch_id", "thread_name", "fn", "args", "kwargs", "on_rejected")

    # 函数用途: 构造单条待执行的后台派工队列条目。
    def __init__(
        self,
        *,
        owner_key: str,
        launch_id: str,
        thread_name: str,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        on_rejected: Callable[[BaseException], None] | None = None,
    ) -> None:
        self.owner_key = owner_key
        self.launch_id = launch_id
        self.thread_name = thread_name
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.on_rejected = on_rejected

    # 函数用途: 清空队列条目持有的函数与参数引用，防止请求或 Agent 对象滞留内存。
    def clear(self) -> None:
        self.fn = None
        self.args = ()
        self.kwargs = {}
        self.on_rejected = None


# LLM: 排队作业留在池内按 owner 分桶的 OrderedDict[str, deque]，只有空闲工位时才提交给底层
#   DurableDaemonThreadPoolExecutor，从而保证：① submit 可如实返回 started/queued；
#   ② 工位释放时按最少活跃 owner + 轮转 + ContentionFairShare 公平出队；
#   ③ shutdown(wait=False, cancel_futures=True) 立即丢弃未开工队列条目且绝不 join 守护工位线程。
# 类用途: 有界、owner 公平、内存余量感知的进程内后台派工池。
class ManagedBackgroundDispatchPool:
    # 函数用途: 初始化受管后台派工池及其底层常驻核心守护线程池。
    def __init__(
        self,
        *,
        max_workers: int | None = None,
        max_queued: int | None = None,
        thread_name_prefix: str = "my-agent-bg-dispatch",
        resident_core: bool = True,
        idle_timeout_seconds: float | None = None,
        memory_headroom_low: Callable[[], bool] | None = None,
    ) -> None:
        resolved_workers = (
            max(1, int(max_workers))
            if max_workers is not None
            else max(
                BACKGROUND_DISPATCH_MIN_WORKERS_COUNT,
                capacity_profile.recorded_capacity_value(
                    "gateway_global_inflight_limit",
                    default=BACKGROUND_DISPATCH_MIN_WORKERS_COUNT,
                ),
            )
        )
        resolved_queued = (
            max(0, int(max_queued))
            if max_queued is not None
            else max(
                BACKGROUND_DISPATCH_MIN_QUEUED_COUNT,
                resolved_workers * BACKGROUND_DISPATCH_QUEUE_PER_WORKER_COUNT,
            )
        )
        self._max_workers = resolved_workers
        self._max_queued = resolved_queued
        self._memory_headroom_low = memory_headroom_low
        self._cond = threading.Condition(threading.Lock())
        self._fair = ContentionFairShare(resolved_workers)
        self._executor = DurableDaemonThreadPoolExecutor(
            max_workers=resolved_workers,
            thread_name_prefix=thread_name_prefix,
            idle_timeout_seconds=idle_timeout_seconds,
            resident_core=resident_core,
        )
        self._active = 0
        self._queued = 0
        self._by_owner_active: dict[str, int] = {}
        self._queues: OrderedDict[str, deque[_PendingDispatchJob]] = OrderedDict()
        self._shutdown = False
        self._draining = False
        self._submitted_total = 0
        self._started_immediately_total = 0
        self._queued_total = 0
        self._completed_total = 0
        self._failed_total = 0
        self._deferred_memory_headroom = 0
        self._rejected_pool_full = 0
        self._dropped_on_shutdown = 0

    # 函数用途: 只读返回本池配置的最大并发工位数。
    @property
    def max_workers(self) -> int:
        return self._max_workers

    # 函数用途: 只读返回本池配置的有界等待队列上限。
    @property
    def max_queued(self) -> int:
        return self._max_queued

    # 函数用途: 只读返回本池是否已进入停机状态。
    @property
    def is_shutdown(self) -> bool:
        return self._shutdown

    # 函数用途: 在持锁状态下递减 owner 活跃计数，归零即删除键以保持字典有界。
    def _decrement_owner_locked(self, owner_key: str) -> None:
        remaining = self._by_owner_active.get(owner_key, 0) - 1
        if remaining > 0:
            self._by_owner_active[owner_key] = remaining
        else:
            self._by_owner_active.pop(owner_key, None)

    # LLM: 提交前在锁外检查内存余量（避免与内存闸锁嵌套）；锁内有空闲工位且队列为空时直接开工，否则进入 owner 公平队列；
    #   队列满或内存余量低时抛带 reason_code 的 BackgroundDispatchRejectedError。T7-04：池是工作保守的——公平份额只决定排队
    #   作业的出队顺序，不让空闲工位闲着；只有真进了队列的 owner 才登记饥饿（池满被拒的 owner 不在等）。
    #   on_rejected：排队作业之后交接执行器失败时的落定回调（由调用方把持久启动记录标 failed）；立即开工的交接失败照旧上抛。
    #   Q-01：立即开工与排队的作业都从接纳起登记 launch_id 的进程内持有，持到作业结束（或交接失败、停机丢弃）才撤销，
    #   批内 runner 排队等准入期间残留判定不会把它当成宿主已死。
    # 函数用途: 提交一条后台派工作业，返回如实反映 started 或 queued 的接纳回执。
    def submit(
        self,
        *,
        owner_key: str,
        launch_id: str,
        fn: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        thread_name: str = "",
        on_rejected: Callable[[BaseException], None] | None = None,
    ) -> BackgroundDispatchSubmission:
        owner = str(owner_key or "local/main").strip() or "local/main"
        normalized_launch = str(launch_id or "").strip()
        resolved_thread_name = str(thread_name or f"my-agent-{normalized_launch}")

        with self._cond:
            if self._shutdown or self._draining:
                raise BackgroundDispatchRejectedError(
                    "background dispatch pool is shut down",
                    reason_code=DISPATCH_POOL_SHUTDOWN_REASON,
                )

        check_low = self._memory_headroom_low or memory_headroom.foreground_memory_headroom_low
        if check_low():
            with self._cond:
                self._deferred_memory_headroom += 1
            raise BackgroundDispatchRejectedError(
                "foreground memory headroom is low; background dispatch deferred",
                reason_code=memory_headroom.MEMORY_HOLD_REASON,
            )

        job = _PendingDispatchJob(
            owner_key=owner,
            launch_id=normalized_launch,
            thread_name=resolved_thread_name,
            fn=fn,
            args=tuple(args),
            kwargs=dict(kwargs or {}),
            on_rejected=on_rejected,
        )
        start_now = False
        queued_depth = 0
        launch: list[_PendingDispatchJob] = []
        with self._cond:
            if self._shutdown or self._draining:
                job.clear()
                raise BackgroundDispatchRejectedError(
                    "background dispatch pool is shut down",
                    reason_code=DISPATCH_POOL_SHUTDOWN_REASON,
                )
            now = time.monotonic()
            owner_active = self._by_owner_active.get(owner, 0)
            holders = len(self._by_owner_active)
            if self._active < self._max_workers and not self._queues:
                # 没有人在排队：本 owner 若还留着饥饿记录（此前排过队）也已作废。
                self._fair.forget(owner)
                self._active += 1
                self._by_owner_active[owner] = owner_active + 1
                self._submitted_total += 1
                self._started_immediately_total += 1
                hold_queued_launch(normalized_launch)
                start_now = True
            else:
                if self._queued >= self._max_queued:
                    self._rejected_pool_full += 1
                    job.clear()
                    raise BackgroundDispatchRejectedError(
                        f"background dispatch pool queue is full (max_queued={self._max_queued})",
                        reason_code=DISPATCH_POOL_FULL_REASON,
                    )
                self._fair.note_full(owner, owner_active, holders, now)
                queue = self._queues.get(owner)
                if queue is None:
                    queue = self._queues[owner] = deque()
                queue.append(job)
                hold_queued_launch(normalized_launch)
                self._queued += 1
                self._submitted_total += 1
                self._queued_total += 1
                queued_depth = self._queued
                launch = self._drain_launchable_locked(now)
        self._launch_queued_jobs(launch)

        if start_now:
            self._submit_to_executor_or_rollback(job, rethrow=True, undo_submit_counts=True)
            return BackgroundDispatchSubmission(
                status="started",
                launch_id=normalized_launch,
                thread_name=resolved_thread_name,
                owner_key=owner,
                queued_depth=0,
            )
        return BackgroundDispatchSubmission(
            status="queued",
            launch_id=normalized_launch,
            thread_name=resolved_thread_name,
            owner_key=owner,
            queued_depth=queued_depth,
        )

    # LLM: 把单条已获批作业交底层守护执行器；若起线程或停机竞态导致提交失败，回滚活跃账本并立即清空作业引用。
    #   T7-04：排队作业（rethrow=False）交接失败时调用它的 on_rejected 落定，不让作业悄悄消失；执行器停机取消了还没开跑的
    #   Future 时同样归还工位（_forget_cancelled_job），否则 active 永远多算一个。
    #   Q-10：立即开工（rethrow=True）的交接失败归还工位后，同一把锁内把交接期间进了队列的作业出队补位、锁外交接，
    #   再上抛原异常；排队作业的补位由调用方 _launch_queued_jobs 负责。
    # 函数用途: 向底层守护线程池提交单条作业，失败时保证计数与引用零泄漏；返回是否交接成功。
    def _submit_to_executor_or_rollback(
        self,
        job: _PendingDispatchJob,
        *,
        rethrow: bool,
        undo_submit_counts: bool,
    ) -> bool:
        try:
            future = self._executor.submit(self._run_job, job)
        except BaseException as exc:
            owner = job.owner_key
            on_rejected = job.on_rejected
            job.clear()
            release_queued_launch(job.launch_id)
            refill: list[_PendingDispatchJob] = []
            with self._cond:
                self._active = max(0, self._active - 1)
                self._decrement_owner_locked(owner)
                if undo_submit_counts:
                    self._submitted_total = max(0, self._submitted_total - 1)
                    self._started_immediately_total = max(0, self._started_immediately_total - 1)
                if self._shutdown:
                    self._dropped_on_shutdown += 1
                else:
                    self._failed_total += 1
                if rethrow:
                    refill = self._drain_launchable_locked(time.monotonic())
                if self._active == 0 and self._queued == 0:
                    self._cond.notify_all()
            if rethrow:
                self._launch_queued_jobs(refill)
                raise
            _logger.warning(
                "background dispatch pool failed to launch queued job owner=%s error_type=%s",
                owner,
                type(exc).__name__,
            )
            if on_rejected is not None:
                try:
                    on_rejected(exc)
                except Exception:  # noqa: BLE001 - 落定回调失败只记日志，不能打断后续出队
                    _logger.warning("background dispatch rejection settlement failed owner=%s", owner, exc_info=True)
            return False
        future.add_done_callback(partial(self._forget_cancelled_job, job))
        return True

    # 函数用途: 执行器停机取消了还没开跑的作业时归还它占的工位与进程内持有（作业本身交给重启恢复，不在这里落定）。
    def _forget_cancelled_job(self, job: _PendingDispatchJob, future: Any) -> None:
        if not future.cancelled():
            return
        owner = job.owner_key
        job.clear()
        release_queued_launch(job.launch_id)
        with self._cond:
            self._active = max(0, self._active - 1)
            self._decrement_owner_locked(owner)
            self._dropped_on_shutdown += 1
            if self._active == 0 and self._queued == 0:
                self._cond.notify_all()

    # LLM: 交接失败的作业已经落定、工位已归还；接着把队列里能开的继续开出去，不留 active=0、queued>0 的永久停摆。
    #   执行器持续起不了线程时，每轮都会落定一条排队作业，队列有限，循环必然结束。
    # 函数用途: 在锁外把已出队的作业交给执行器，交接失败时继续出队补上空出的工位。
    def _launch_queued_jobs(self, jobs: list[_PendingDispatchJob]) -> None:
        pending = deque(jobs)
        while pending:
            if self._submit_to_executor_or_rollback(pending.popleft(), rethrow=False, undo_submit_counts=False):
                continue
            with self._cond:
                pending.extend(self._drain_launchable_locked(time.monotonic()))

    # 函数用途: 在当前作业独立空 Context 内登记协作中断名并调用目标函数。
    @staticmethod
    def _invoke_interruptible(
        thread_name: str,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        with register_interruptible(thread_name):
            fn(*args, **kwargs)

    # LLM: 开工立即清空 _PendingDispatchJob 引用，在独立 Context().run 内执行，保证 3.14t 线程复用零上下文泄漏；
    #   finally 显式清空局部引用、撤销接纳时登记的进程内持有（Q-01），再归还工位并触发下一条公平出队。
    # 函数用途: 在池内守护线程上运行一条已获批的后台派工作业。
    def _run_job(self, job: _PendingDispatchJob) -> None:
        owner_key = job.owner_key
        launch_id = job.launch_id
        thread_name = job.thread_name
        fn = job.fn
        args = job.args
        kwargs = job.kwargs
        job.clear()
        failed = False
        try:
            if fn is not None:
                Context().run(self._invoke_interruptible, thread_name, fn, args, kwargs)
        except Exception:  # noqa: BLE001 - 单条作业异常不能阻断工位回收与后续队列推进
            failed = True
            _logger.warning(
                "background dispatch job raised unhandled error thread_name=%s owner=%s",
                thread_name,
                owner_key,
                exc_info=True,
            )
        finally:
            fn = None
            args = ()
            kwargs = {}
            release_queued_launch(launch_id)
            self._finish_job(owner_key, failed=failed)

    # LLM: 持锁回收已完成工位，先将刚完成的 owner 移至轮转队尾（保障 max_workers=1 也不饿死轻 owner），
    #   再按 owner 公平策略把空闲工位全部补满（T7-04：不只补一个），在锁外提交执行器。
    # 函数用途: 完成一条作业后更新计数并按公平策略续派队列中的作业。
    def _finish_job(self, owner_key: str, *, failed: bool) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._decrement_owner_locked(owner_key)
            if failed:
                self._failed_total += 1
            else:
                self._completed_total += 1
            if owner_key in self._queues:
                self._queues.move_to_end(owner_key)
            launch = self._drain_launchable_locked(time.monotonic())
            if self._active == 0 and self._queued == 0:
                self._cond.notify_all()
        self._launch_queued_jobs(launch)

    # 函数用途: 在持锁状态下按公平顺序出队，直到工位占满或队列为空，返回要在锁外交给执行器的作业。
    def _drain_launchable_locked(self, now: float) -> list[_PendingDispatchJob]:
        jobs: list[_PendingDispatchJob] = []
        while not self._shutdown and self._queues and self._active < self._max_workers:
            job = self._pop_next_fair_job_locked(now)
            if job is None:
                break
            self._active += 1
            self._by_owner_active[job.owner_key] = self._by_owner_active.get(job.owner_key, 0) + 1
            jobs.append(job)
        return jobs

    # LLM: 优先选择当前活跃工位最少的排队 owner（同活跃数按队列轮转顺序，Timsort 稳定保序），
    #   先经 ContentionFairShare.admit 裁决；若全员暂被历史非排队饥饿者拦住，仍选活跃最少者保持工作保守。
    #   出队后刷新剩余低份额排队 owner 的饥饿计时，防止长排队超过 30 秒后公平保护失效。
    # 函数用途: 在持锁状态下从 owner 公平队列弹出下一条待执行作业。
    def _pop_next_fair_job_locked(self, now: float) -> _PendingDispatchJob | None:
        if not self._queues:
            return None
        holders = len(self._by_owner_active)
        total = self._active
        ranked_owners = sorted(
            self._queues.keys(),
            key=lambda candidate: self._by_owner_active.get(candidate, 0),
        )
        chosen_owner: str | None = None
        for candidate in ranked_owners:
            owner_active = self._by_owner_active.get(candidate, 0)
            if self._fair.admit(candidate, owner_active, total, holders, now):
                chosen_owner = candidate
                break
        if chosen_owner is None:
            chosen_owner = ranked_owners[0]
        queue = self._queues[chosen_owner]
        job = queue.popleft()
        self._queued = max(0, self._queued - 1)
        if queue:
            self._queues.move_to_end(chosen_owner)
        else:
            del self._queues[chosen_owner]
        next_holders = holders + (0 if chosen_owner in self._by_owner_active else 1)
        for waiting_owner in self._queues:
            self._fair.note_full(
                waiting_owner,
                self._by_owner_active.get(waiting_owner, 0),
                next_holders,
                now,
            )
        return job

    # 函数用途: 等待当前所有活跃与排队作业完成（供测试与可控收尾使用，超时返回 False）。
    def wait_idle(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._active > 0 or self._queued > 0:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(timeout=remaining)
            return True

    # LLM: 默认 wait=False, cancel_futures=True（Gateway 停机钩子契约）：立即丢弃并清空所有未开工队列条目，
    #   调用底层执行器有界关停，绝不 join 正在运行的守护工位线程；持久 attempt 与重启恢复接管未完成任务。
    # 函数用途: 有界关闭后台派工受管池，可选择是否等待已有作业完成或取消排队作业。
    def shutdown(self, wait: bool = False, *, cancel_futures: bool = True) -> None:
        if wait and not cancel_futures:
            with self._cond:
                self._draining = True
            self.wait_idle()
        with self._cond:
            self._shutdown = True
            self._draining = True
            if cancel_futures and self._queues:
                dropped = 0
                for queue in self._queues.values():
                    while queue:
                        entry = queue.popleft()
                        release_queued_launch(entry.launch_id)
                        entry.clear()
                        dropped += 1
                self._queues.clear()
                self._queued = 0
                self._dropped_on_shutdown += dropped
            self._cond.notify_all()
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    # LLM: 供 health_metrics("subprocess_admission", "background_dispatch_pool") 读取；短锁内只复制计数与映射，
    #   排序与 Top-N 截断在锁外完成，零 I/O。
    # 函数用途: 返回后台派工受管池的实时容量、活跃数、排队数、Top-N owner 占用及累计诊断快照。
    def snapshot(self) -> dict[str, object]:
        with self._cond:
            active = self._active
            queued = self._queued
            owner_active_items = list(self._by_owner_active.items())
            queued_owners = len(self._queues)
            submitted_total = self._submitted_total
            started_immediately_total = self._started_immediately_total
            queued_total = self._queued_total
            completed_total = self._completed_total
            failed_total = self._failed_total
            deferred_memory_headroom = self._deferred_memory_headroom
            rejected_pool_full = self._rejected_pool_full
            dropped_on_shutdown = self._dropped_on_shutdown
            shutdown = self._shutdown
        owner_active_items.sort(key=lambda item: (-item[1], item[0]))
        top_owners = dict(owner_active_items[:BACKGROUND_DISPATCH_SNAPSHOT_TOP_OWNERS_COUNT])
        return {
            "hosted": capacity_profile.is_gateway_hosted(),
            "max_workers": self._max_workers,
            "max_queued": self._max_queued,
            "active": active,
            "queued": queued,
            "queued_owners": queued_owners,
            "by_owner_active": top_owners,
            "by_owner_total": len(owner_active_items),
            "deferred_memory_headroom": deferred_memory_headroom,
            "rejected_pool_full": rejected_pool_full,
            "dropped_on_shutdown": dropped_on_shutdown,
            "submitted_total": submitted_total,
            "started_immediately_total": started_immediately_total,
            "queued_total": queued_total,
            "completed_total": completed_total,
            "failed_total": failed_total,
            "shutdown": shutdown,
        }


# LLM: 固定模块级回调（按身份去重登记到 capacity_profile），Gateway 退出托管作用域时执行有界停机并清空单例，
#   既保证停机不阻塞守护工位，又避免测试退出托管作用域后残留已关闭单例污染后续用例。
# 函数用途: 关闭当前进程级受管后台派工池单例（有界、不等待运行中守护线程）。
def _shutdown_global_pool() -> None:
    global _pool
    with _pool_lock:
        pool = _pool
        _pool = None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


# 函数用途: fork 后在子进程丢弃父进程池引用，防止继承父进程锁或失效线程池状态。
def _reset_after_fork() -> None:
    global _pool, _pool_lock
    _pool = None
    _pool_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


# LLM: 懒初始化进程级受管后台派工池，并登记有界停机钩子与 health_metrics 观测提供者（不反向导入 gateway_parts）。
#   Q-18：最外层托管作用域正在执行停机回调时不新建常驻池：交出一个已停机的池，提交按 dispatch_pool_shutdown 拒绝，
#   调用方沿原拒绝路径落定；回调跑完、托管深度归零后照旧懒建（CLI 与测试语义不变）。
# 函数用途: 获取进程级共享的受管后台派工池单例。
def managed_background_dispatch_pool() -> ManagedBackgroundDispatchPool:
    global _pool
    pool = _pool
    if pool is not None and not pool.is_shutdown:
        return pool
    with _pool_lock:
        if capacity_profile.gateway_shutdown_running() and (_pool is None or _pool.is_shutdown):
            fenced = ManagedBackgroundDispatchPool(max_workers=1, max_queued=0, resident_core=False)
            fenced.shutdown(wait=False, cancel_futures=True)
            return fenced
        if _pool is None or _pool.is_shutdown:
            pool = ManagedBackgroundDispatchPool()
            capacity_profile.register_gateway_shutdown_hook(_shutdown_global_pool)
            health_metrics.register_health_provider(
                "subprocess_admission",
                "background_dispatch_pool",
                pool.snapshot,
            )
            _pool = pool
        return _pool


# 函数用途: 仅限测试使用：关闭旧单例并按需用定制容量的受管池替换（create=False 时彻底清空并注销健康提供者）。
def reset_managed_background_dispatch_pool_for_tests(
    *,
    max_workers: int | None = None,
    max_queued: int | None = None,
    idle_timeout_seconds: float | None = None,
    memory_headroom_low: Callable[[], bool] | None = None,
    wait_previous: bool = False,
    create: bool = True,
) -> ManagedBackgroundDispatchPool | None:
    global _pool
    with _pool_lock:
        previous = _pool
        if create:
            new_pool = ManagedBackgroundDispatchPool(
                max_workers=max_workers,
                max_queued=max_queued,
                idle_timeout_seconds=idle_timeout_seconds,
                memory_headroom_low=memory_headroom_low,
            )
            capacity_profile.register_gateway_shutdown_hook(_shutdown_global_pool)
            health_metrics.register_health_provider(
                "subprocess_admission",
                "background_dispatch_pool",
                new_pool.snapshot,
            )
            _pool = new_pool
        else:
            _pool = None
            health_metrics.unregister_health_provider("subprocess_admission", "background_dispatch_pool")
            new_pool = None
    if previous is not None:
        previous.shutdown(wait=wait_previous, cancel_futures=True)
    return new_pool


__all__ = [
    "BACKGROUND_DISPATCH_MIN_QUEUED_COUNT",
    "BACKGROUND_DISPATCH_MIN_WORKERS_COUNT",
    "BACKGROUND_DISPATCH_QUEUE_PER_WORKER_COUNT",
    "BACKGROUND_DISPATCH_SNAPSHOT_TOP_OWNERS_COUNT",
    "DISPATCH_POOL_FULL_REASON",
    "DISPATCH_POOL_SHUTDOWN_REASON",
    "BackgroundDispatchRejectedError",
    "BackgroundDispatchSubmission",
    "ManagedBackgroundDispatchPool",
    "managed_background_dispatch_pool",
    "reset_managed_background_dispatch_pool_for_tests",
]
