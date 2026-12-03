# LLM: 派发仍使用原 Repository、SessionTask 和 Wake；事件与时间只是同一原运行的不同触发器，不新增队列或执行循环。
#   到期/队列候选统一先探测可信投影，取消、重启恢复、事件预留与通知仍逐拍现算。
# 模块用途: 组合原 scheduler 派发步骤并在唤醒前收口退休事件，避免服务类增长为第二执行器。
from __future__ import annotations

import time
from dataclasses import dataclass
from heapq import nsmallest

from .repository import (
    SchedulerHistoryIndexPending,
    SchedulerNotFoundError,
    SchedulerStateError,
    scheduler_tick_deadline,
)
from .schedule import monitor_dispatch_after


@dataclass
class SchedulerTickPage:
    """单阶段仅保留上一个已处理键；一次不可抢占的操作完成后才推进。"""

    deadline: float
    limit: int
    after: object = None

    def expired(self):
        return time.monotonic() >= self.deadline

    def candidates(self, keys):
        after = self.after
        return nsmallest(self.limit + 1, (key for key in keys if after is None or key > after))

    def keys(self, keys):
        if self.expired():
            return
        candidates = self.candidates(keys)
        for key in candidates[:self.limit]:
            if self.expired():
                return
            yield key
            self.after = key
        if len(candidates) <= self.limit:
            self.after = None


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
                start_key = page.after
                try:
                    result = operation(page)
                except SchedulerHistoryIndexPending:
                    if name in {"due", "event"}:
                        page.after = start_key
                    # 索引下一拍推进自己的持久位置；其它阶段仍可处理不依赖此证明的事实。
                    self.history_pending = True
                except Exception as exc:
                    if name in {"due", "event"}:
                        page.after = start_key
                    if isinstance(exc, SchedulerStateError) and exc.error_code == "SCHEDULER_ASSET_RECOVERY_REQUIRED":
                        self.phase = 0
                    raise
                else:
                    if name == "history":
                        self.history_pending = not result.get("complete", False)
                finally:
                    self.after[name] = page.after
                self.phase += 1
        if self.phase == len(operations):
            self.phase = 0


def _retry_cancellations(service, *, page=None):
    if service.cancellation_handler is None:
        return
    candidates = (service.repository.pending_cancellation_runs() if page is None
                  else service.repository.pending_cancellation_run_page(page))
    for run in candidates:
        service.cancellation_handler(run)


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
        if monitor_dispatch_after(run, owner_id=service.repository.owner['id'],
                                  window_seconds=service.monitor_jitter_window_seconds) > current:
            continue
        if not service.repository.event_run_is_current(run):
            service._fail_without_execution(run, 'EVENT_SOURCE_RETIRED', now=current, status='cancelled')
            continue
        if queue_expired(run, current):
            service._fail_without_execution(run, "SCHEDULER_QUEUE_EXPIRED", now=current, status="skipped")
            continue
        skill_error = service._skill_reference_error(run)
        if skill_error:
            service._fail_without_execution(run, skill_error, now=current)
            continue
        try:
            run = service.repository.admit_run_dispatch(str(run["run_id"]), now=current)
            if run is None:
                continue
            from .execution import prepare_execution

            run = prepare_execution(service, run, now=current)
            signal = service.conversation_store.wakes.raise_signal(
                {
                    "thread_id": str(run["thread_id"]),
                    # 定时执行本身就是这次后台工作的唯一根任务。只把 run_id
                    # 放在 metadata 会让 BackgroundRunRequest 变成 taskless，
                    # 于是模型刚派完子代理时调度器读不到仍为 active 的任务链接，
                    # 误把第一片模型回复结算成 done。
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
            service.repository.attach_wake_signal(str(run["run_id"]), wake_id)
            if wake_id:
                wake_ids.append(wake_id)
        except (KeyError, SchedulerNotFoundError):
            # 显式通知兜底已在prepare_execution经认证目标解析；其余缺失仍失败，不猜源线程。
            service._fail_without_execution(run, "SCHEDULER_THREAD_UNAVAILABLE", now=current)
        except ValueError:
            if run.get('event_source') is None:
                raise
            service._fail_without_execution(run, 'EVENT_SOURCE_RETIRED', now=current, status='cancelled')
    return wake_ids
