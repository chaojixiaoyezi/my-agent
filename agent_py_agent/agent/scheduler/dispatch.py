# LLM: 派发仍使用原 Repository、SessionTask 和 Wake；事件与时间只是同一原运行的不同触发器，不新增队列或执行循环。
#   到期/队列候选统一先探测可信投影，取消、重启恢复、事件预留与通知仍逐拍现算。
# 模块用途: 组合原 scheduler 派发步骤并在唤醒前收口退休事件，避免服务类增长为第二执行器。
from __future__ import annotations

import time
from dataclasses import dataclass, field
from heapq import heappop, heappush

from ..assets import AssetLockBusy
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES
from .repository import (
    SchedulerHistoryIndexPending,
    SchedulerNotFoundError,
    SchedulerStateError,
    SchedulerStoreBusyError,
    scheduler_tick_deadline,
)
from .schedule import monitor_dispatch_after


@dataclass
class SchedulerTickPage:
    """单阶段保留处理键或续扫状态；一次不可抢占的操作完成后才推进。"""

    deadline: float
    limit: int
    after: object = None
    examined: int = field(default=0, init=False)
    resume_phase: bool = field(default=False, init=False)

    def expired(self):
        return time.monotonic() >= self.deadline

    def prepare_keys(self, load_rows, keys_for_row):
        """在冷读前登记续点。扫描只读同一代，消费前由各权威入口复核。"""
        if self.after is None:
            self.after = _OrderedKeySweep()
        sweep = self.after
        if not sweep.scan_complete:
            if sweep.rows is None:
                sweep.rows = iter(load_rows())
            for _ in range(STORAGE_LANE_SLICE_ENTRIES):
                if self.expired():
                    return None
                row = next(sweep.rows, None)
                if row is None:
                    sweep.rows = None
                    sweep.scan_complete = True
                    break
                for key in keys_for_row(*row):
                    heappush(sweep.keys, key)
            if not sweep.scan_complete:
                return None
        if not sweep.pending:
            sweep.pending = [heappop(sweep.keys) for _ in range(min(self.limit, len(sweep.keys)))]
        return sweep.pending

    def prepared_keys(self, candidates):
        for key in candidates:
            if self.expired():
                return
            self.examined += 1
            yield key

    def consume_keys(self, candidates):
        """逐键消费以便异常保留正在执行的义务。"""
        for key in self.prepared_keys(tuple(candidates)):
            yield key
            self.complete_keys()
            self.examined = 0

    def complete_keys(self):
        sweep = self.after
        del sweep.pending[:self.examined]
        if sweep.scan_complete and not sweep.keys and not sweep.pending:
            self.after = None


@dataclass
class _OrderedKeySweep:
    rows: object = None
    scan_complete: bool = False
    keys: list = field(default_factory=list)
    pending: list = field(default_factory=list)
    inputs: object = None
    draft: object = None


class SchedulerTickProgress:
    """一个 owner 的准备阶段轮询；权威操作各自按原账本提交。"""

    def __init__(self):
        self.phase = 0
        self.after = {}
        self.history_pending = False

    def pending(self):
        return bool(self.phase or any(key is not None for key in self.after.values()) or self.history_pending)

    def run(self, service, *, now, deadline, limit, notify):
        repo = service.repository
        operations = (
            ("asset", lambda page: repo.recover_pending_asset_batch()),
            ("history", lambda page: repo._advance_history_index_slice(deadline=deadline)),
            ("waiting", lambda page: service.reconcile_waiting_runs(now=now, page=page)),
            ("cancel", lambda page: _retry_cancellations(service, page=page)),
            ("recover", lambda page: repo.recover_interrupted_executions(now=now, page=page)),
            ("due", lambda page: repo.reserve_due_runs(now=now, limit=limit, page=page)),
            ("event", lambda page: repo.reserve_event_runs(now=now, limit=limit, page=page)),
            ("dispatch", lambda page: _dispatch_queued_runs(service, now=now, limit=limit, page=page)),
            ("notify", lambda page: notify()),
        )
        with scheduler_tick_deadline(deadline):
            while self.phase < len(operations) and time.monotonic() < deadline:
                name, operation = operations[self.phase]
                page = SchedulerTickPage(deadline, max(1, min(16, limit)), self.after.get(name))
                try:
                    result = operation(page)
                except SchedulerHistoryIndexPending:
                    # 索引下一拍推进自己的持久位置；其它阶段仍可处理不依赖此证明的事实。
                    self.history_pending = True
                except (AssetLockBusy, SchedulerStoreBusyError):
                    # 本片取锁或来源变化时保留当前阶段和未消费的候选。
                    return
                except SchedulerStateError as exc:
                    if exc.error_code == "SCHEDULER_ASSET_RECOVERY_REQUIRED":
                        self.phase = 0
                    raise
                else:
                    if name == "history":
                        self.history_pending = not result.get("complete", False)
                    if page.resume_phase:
                        return
                finally:
                    self.after[name] = page.after
                self.phase += 1
        if self.phase == len(operations):
            self.phase = 0
            if not self.pending():
                repo._release_tick_store_source()


def _retry_cancellations(service, *, page=None):
    from .control import capture_cancel_confirmation

    if service.cancellation_handler is None:
        return
    repo = service.repository
    if page is None:
        for run in repo.pending_cancellation_runs():
            service.cancellation_handler(run)
        return
    if page.after is not None and page.after.draft is not None:
        proof = page.after.draft
        repo.record_cancel_cleanup(proof.run["run_id"], confirmed=True, proof=proof)
        page.after.draft = None
        page.examined = 1
        page.complete_keys()
        return
    for run in repo.pending_cancellation_run_page(page):
        with capture_cancel_confirmation() as receipts:
            service.cancellation_handler(run)
        if receipts:
            page.after.draft = receipts[0]
            page.resume_phase = True
            return


# LLM: 原服务唯一入口委托到此；经queued_runs(exclude_active_lanes=True)按同job/rule车道筛选候选，job级准入在prepare/wake前原子提交。
# 函数用途: 把已就绪且无同车道冲突的原运行接入同一 Wake，并对已退代事件留下取消终态。
def enqueue_ready_runs(service, *, now=None, limit=32, cheap_checks=True):
    current = float(time.time() if now is None else now)
    # 2.3：只读快照不再恢复资产批量；本拍首个读取前由调度拍（写口）有界恢复崩溃遗留批量。
    recover_pending = getattr(service.repository, "recover_pending_asset_batch", None)
    if callable(recover_pending):  # 非资产根上的仓库替身没有资产批量可恢复
        recover_pending()
    _retry_cancellations(service)
    service.repository.recover_interrupted_executions(now=current)
    service.repository.reserve_due_runs(now=current, limit=limit, cheap_checks=True)
    service.repository.reserve_event_runs(now=current, limit=limit)
    return _dispatch_queued_runs(service, now=current, limit=limit)


def _dispatch_queued_runs(service, *, now, limit, page=None):
    from .policy import queue_expired
    from .service import _SCHEDULER_WAKE_REASON, _wake_metadata

    current = now
    wake_ids: list[str] = []
    if page is None:
        candidates = service.repository.queued_runs(
            now=current, limit=max(1, limit * 2), cheap_checks=True, exclude_active_lanes=True,
        )
    else:
        candidates = service.repository.dispatchable_run_page(page, now=current)
    for run in candidates:
        progress = page.after if page is not None else None
        failure = progress.failure if progress is not None else None
        if progress is None or progress.phase == "check":
            if monitor_dispatch_after(run, owner_id=service.repository.owner['id'],
                                      window_seconds=service.monitor_jitter_window_seconds) > current:
                continue
            if not service.repository.event_run_is_current(run):
                failure = "EVENT_SOURCE_RETIRED", "cancelled"
            elif queue_expired(run, current):
                failure = "SCHEDULER_QUEUE_EXPIRED", "skipped"
            elif skill_error := service._skill_reference_error(run):
                failure = skill_error, "failed"
            if progress is not None:
                progress.phase, progress.failure = "admit", failure
        if page is not None and page.expired():
            break
        guard = {"expected_queued": run} if progress is not None else {}
        if failure is not None:
            code, status = failure
            service._fail_without_execution(run, code, now=current, status=status, **guard)
            continue
        try:
            if progress is None or progress.phase == "admit":
                admitted = service.repository.admit_run_dispatch(str(run["run_id"]), now=current, **guard)
                if admitted is None:
                    continue
                if progress is None:
                    run = admitted
                else:
                    run = progress.prepared = admitted.run
                    progress.phase, progress.job = "prepare", admitted.job
                    if page.expired():
                        break

            if progress is None or progress.phase == "prepare":
                from .execution import prepare_execution

                guard = {"admitted_job": progress.job} if progress is not None else {}
                prepared = prepare_execution(service, run, now=current, **guard)
                if prepared is None:
                    continue
                run = prepared
                if progress is not None:
                    progress.prepared = run
                signal = service.conversation_store.wakes.raise_signal(
                    {
                        "thread_id": str(run["thread_id"]),
                        # 定时执行本身是后台工作的唯一根任务。
                        "root_task_id": str(run["run_id"]),
                        "urgency": "normal",
                        "reason": _SCHEDULER_WAKE_REASON,
                        "summary": f"Scheduled job is ready: {run['name']}",
                        "dedupe_key": f"scheduler-run:{run['run_id']}",
                        "metadata": _wake_metadata(run),
                        "now": current,
                    }
                )
                wake_id = str(getattr(signal, "wake_signal_id", "") or "")
                if progress is not None:
                    # 先保留原去重唤醒编号，下拍从原账本挂接点继续。
                    progress.phase, progress.wake_id = "attach", wake_id
                    if page.expired():
                        break
            else:
                wake_id = progress.wake_id

            service.repository.attach_wake_signal(str(run["run_id"]), wake_id)
            if wake_id:
                wake_ids.append(wake_id)
        except (KeyError, SchedulerNotFoundError):
            # 显式通知兜底已在prepare_execution经认证目标解析；其余缺失仍失败，不猜源线程。
            guard = {"expected_queued": run} if progress is not None else {}
            service._fail_without_execution(run, "SCHEDULER_THREAD_UNAVAILABLE", now=current, **guard)
        except ValueError:
            if run.get('event_source') is None:
                raise
            guard = {"expected_queued": run} if progress is not None else {}
            service._fail_without_execution(run, 'EVENT_SOURCE_RETIRED', now=current, status='cancelled', **guard)
    return wake_ids
