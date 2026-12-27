# LLM: 定时运行只经原领取、会话任务绑定和完成协议进入后台；身份或版本不可证明时禁止采样，不补建旧任务。
#   原仓库统一先探测只读投影，不能跳过当前事件预留、取消、恢复或通知策略。
# 合法冻结交付复用原claim而不重开执行；终态映射由本模块统一提供给领取、等待对账和交付收口。
# 模块用途: 把持久定时任务接入原会话唤醒队列，保持执行领取、TaskLink 与收口在同一条主链路。
from __future__ import annotations

"""Bridge durable owner schedules into the existing same-thread wake queue."""

import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from operator import methodcaller
from typing import Any

logger = logging.getLogger(__name__)

from ..common.disk_full import is_disk_full
from ..conversation.learning_source import LEARNING_SOURCE_KEY, schedule_projection
from ..io.sqlite_scope import sqlite_owner_lane
from ..runtime_errors import DataCorruptionError
from ..settings.defaults import default_config_int
from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
from . import watchdog
from .active_run_closeout import settle_stale_waiting, waiting_completion_pending
from .due_index import SchedulerDueIndexError
from .postcheck import evaluate_postcheck, snapshot_execution_root, verify_execution_root
from .recovery import fail_unstarted, prepare_repository
from .repository import (
    _DUE_CLAIMS,
    DueClaimPage,
    SchedulerClaimProjectionPending,
    SchedulerConflictError,
    SchedulerHistoryIndexPending,
    SchedulerNotFoundError,
    SchedulerRepository,
    SchedulerRunFinish,
    SchedulerStateError,
    round_not_started,
)

_SCHEDULER_WAKE_REASON = "scheduled_job_due"
CLOSE_STILL_OWED_CODE = "SCHEDULER_CLOSE_STILL_OWED"
# 账本拒绝写入的收口：轮次 → （领取编号，那一次写入）。进程活着时没有别人能接管这次领取，只能由本进程补写。
# 每个在跑的轮次最多一条，写成或对不上就删；不放在调度器上，用户空间换出再换入也还在。进程没了由原有的死亡恢复接手。
_OWED_CLOSES: dict[str, tuple[str, Callable]] = {}
# 认领租约默认 300 秒：够一次定时回合正常跑完，超时让其它调度器实例接管。
_DEFAULT_CLAIM_SECONDS = 300
# blocked 对这一次定时执行是终态（需要人来看），job 的后续周期照常派发；结算码为 SCHEDULED_TASK_BLOCKED。
_TASK_STATUS_TO_RUN_STATUS = {
    "completed": "done",
    "done": "done",
    "cancelled": "cancelled",
    "interrupted": "cancelled",
    "superseded": "cancelled",
    "taken_over": "cancelled",
    "abandoned": "failed",
    "blocked": "failed",
    "channel_error": "failed",
    "failed": "failed",
    "timeout": "failed",
}


# LLM: 原任务终态映射只有此查询入口；未知状态返回None，调用方不得猜为done或active，也不新增状态别名。
# 函数用途: 为定时领取、等待对账和后台交付收口提供同一份任务到执行终态映射，无写入副作用。
def scheduler_terminal_status_for_task(task_status: str) -> str | None:
    return _TASK_STATUS_TO_RUN_STATUS.get(task_status)


def initial_task_scope(run: dict) -> str:
    """前置脚本和同轮的模型处理共用运行自己的车道，投递仍绑定原会话。"""
    if run.get("pre_script") and run.get("trigger") != "failure_investigation":
        return "detached"
    return "foreground"


def pending_dispatch_delivery(run, signal):
    """领取和过期移交共用同一投递判据，调用方先校验原 pending 信封的完整身份。"""
    from ..conversation.background_delivery import cached_owner_delivery
    from ..conversation.required_user_action import required_notice_for_signal
    from .execution import target_outcome_for_run

    return (cached_owner_delivery(signal) is not None
            or bool(run.get("execution_target")) and target_outcome_for_run(run) is not None
            or required_notice_for_signal(signal) is not None)


@dataclass(frozen=True)
class SchedulerRunClaim:
    run_id: str
    claim_id: str
    run: dict[str, object]


@dataclass(frozen=True)
class SchedulerWakeClaimResult:
    status: str
    claim: SchedulerRunClaim | None = None
    reason_code: str = ""


def close_owed(run_id: str) -> bool:
    """这一轮已经执行完，只差把收口写进账。"""
    return run_id in _OWED_CLOSES


def _current_due_page(service):
    state = _DUE_CLAIMS.get()
    if state is not None and state[0] is service and state[1] is threading.current_thread():
        return state[2]
    return None


def reserved_for_wake(service, run):
    page = _current_due_page(service)
    held = page.reserved.get(run["run_id"]) if page is not None else None
    return (held is not None and held["claim_id"] == run.get("claim_id") and run["status"] == "claimed"
            and held["wake_signal_id"] == run.get("wake_signal_id") and not run.get("started_at"))


@contextmanager
def due_claim_page(service, signals, *, now, ready):
    """只合并本消费窗口内的首次到期唤醒。每条仍在原位置检查准入、尝试账和绑定。"""
    from ..user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES

    groups = {}
    if service is not None and len(signals) > 1:
        for signal in signals[:STORAGE_LANE_SLICE_ENTRIES]:
            if signal.status != "pending" or not is_scheduler_run_wake(signal) or close_owed(signal.root_task_id):
                continue
            meta = signal.metadata
            due = meta.get("scheduler_scheduled_for")
            if (meta.get("scheduler_trigger") == "due" and type(due) in (int, float)
                    and 0 < due <= now and signal.wake_signal_id):
                groups.setdefault((signal.thread_id, int(due)), []).append(signal)
    candidates = {
        s.root_task_id: (s.metadata["scheduler_job_id"], s.wake_signal_id)
        for group in groups.values() if len(group) > 1 for s in group if ready(s)
    }
    page = DueClaimPage(candidates, service.monitor_jitter_window_seconds) if len(candidates) > 1 else None
    token = _DUE_CLAIMS.set((service, threading.current_thread(), page))
    try:
        yield
    finally:
        _DUE_CLAIMS.reset(token)
        # 供应退避、停服、前序唤醒异常都可能让本页提前结束。逐笔 CAS，失败仍走原欠账。
        if page is not None:
            with ExitStack() as releases:
                for key, row in page.reserved.items():
                    claim = SchedulerRunClaim(key, row["claim_id"], row)
                    release = methodcaller("release_run_claim", key, claim.claim_id, now=now, own_claim=True)
                    releases.callback(service._write_close, claim, release)
                page.reserved.clear()
                page.candidates.clear()
                page.history.clear()


class SchedulerRunHeartbeat:
    def __init__(
        self,
        repository: SchedulerRepository,
        claim: SchedulerRunClaim,
        *,
        lease_seconds: int,
        supervision=None,
    ) -> None:
        self.supervision = supervision
        self.repository = repository
        self.claim = claim
        self.lease_seconds = max(1, int(lease_seconds or 1))
        self.interval_seconds = max(1.0, min(self.lease_seconds / 3.0, 30.0))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop,
            name=f"scheduler-heartbeat-{self.claim.run_id[-10:]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=min(2.0, self.interval_seconds + 0.5))

    def _loop(self) -> None:
        # P0-2(HANDOFF 文档线): 瞬时 DB 错误(连接抖动/锁冲突)不再静默退出守护
        # 线程——记录结构化日志并继续循环, 指数退避防紧循环(上限 8×interval);
        # alive=False(租约被回收)仍退出; stop event 在退避 sleep 中也能打断
        # (用 _stop.wait 做退避, 而非裸 sleep)。
        consecutive_failures = 0
        budget = self.claim.run.get('run_timeout_seconds') if self.supervision is not None else None
        delay = min(budget, self.interval_seconds) if budget else self.interval_seconds
        while not self._stop.wait(delay):
            try:
                # 只在显式开启的轮次使用已有心跳；模型阻塞期间也沿同一轮次检查与撤权。
                if budget:
                    run = self.repository.get_active_run(self.claim.run_id, include_clock=False)
                    if not run or run.get('claim_id') != self.claim.claim_id:
                        return
                    now = time.time()
                    if watchdog.budget_expired(run, now):
                        if self.supervision._check(run, now):
                            return
                        delay = 1.
                        continue
                    if run.get('run_deadline_at'):
                        delay = min(self.interval_seconds, run['run_deadline_at'] - now)
                alive = self.repository.heartbeat_run(
                    self.claim.run_id,
                    self.claim.claim_id,
                    lease_seconds=self.lease_seconds,
                )
            except Exception as exc:
                consecutive_failures += 1
                # P0-2 收口(seq1562): extra 结构化字段(run_id/claim_id/failures/
                # error_type)供 JSON formatter 按字段检索落盘, 不依赖正文解析。
                logger.warning(
                    "调度心跳续租失败(瞬时错误, 不退出)",
                    extra={
                        "run_id": self.claim.run_id,
                        "claim_id": self.claim.claim_id,
                        "failures": consecutive_failures,
                        "error_type": type(exc).__name__,
                    },
                )
                backoff = min(
                    self.interval_seconds * (2 ** min(consecutive_failures, 3)),
                    self.interval_seconds * 8.0,
                )
                self._stop.wait(backoff)  # 退避期间 stop 可打断
                continue
            consecutive_failures = 0
            if not alive:
                return


# LLM: 本服务只写原 scheduler/ConversationStore 事实；新执行准入可建原 TaskLink，已有 pins/marker 不得覆盖。
#   便宜检查只透传原仓库读口，不能替换创建人、事件来源、取消恢复或静默通知合同。
# 类用途: 预留、领取和收口定时工作，把准确任务身份交给已有后台执行器，不另建权限或执行循环。
class SchedulerService:
    """Reserve, publish, claim, and close scheduler runs using durable facts only."""

    # LLM: follow_up 是组合根注入的 SchedulerFollowUpPolicy（task_follow_up 查询 + 从配置推出的宽限期），
    #   供 active_run_closeout 判定；未注入时一律保持原来的 waiting 行为（fail closed），不走限期结算。
    # 函数用途: 绑定原账本、会话与取消重试能力；仓库投递校验复用同一实际会话库，不能猜配置覆盖后的目录。
    def __init__(
        self,
        repository: SchedulerRepository,
        *,
        conversation_store: Any,
        skill_snapshot_provider: Callable[[tuple[str, ...]], Any] | None = None,
        follow_up: Any | None = None,
        cancellation_handler: Callable[[dict], Any] | None = None,
        cancel_retry_config_provider: Callable[[], Any] | None = None,
        cancel_settlement_handler: Callable[..., dict] | None = None,
        monitor_pool: Any | None = None,
        monitor_jitter_window_seconds: int = 30,
        read_bytes_provider: Callable[[], int] | None = None,
        task_run_closeout: Callable[[str], None] | None = None,
    ) -> None:
        self.repository = repository
        self.conversation_store = conversation_store
        repository.conversation_store = conversation_store
        self.skill_snapshot_provider = skill_snapshot_provider
        self.follow_up = follow_up
        self.cancellation_handler = cancellation_handler
        self.cancel_retry_config_provider = cancel_retry_config_provider
        # 停止重试退避到上限仍未确认清理时的系统结清（dispatch.settle_unconfirmed_cancellation）；未注入时保持原等待。
        self.cancel_settlement_handler = cancel_settlement_handler
        if cancel_retry_config_provider is not None:
            repository.interval_overlap_policy_provider = lambda: getattr(
                cancel_retry_config_provider(), "scheduler_interval_overlap_policy", "backlog",
            )
        self.read_bytes_provider = read_bytes_provider
        self.task_run_closeout = task_run_closeout
        self._gateway_due_registry = None
        self._dispatch_checks = OrderedDict()
        self._service_idle_state: tuple | None = None
        from .monitor_pool import MonitorPool
        self.monitor_pool = monitor_pool if monitor_pool is not None else MonitorPool()
        self.monitor_jitter_window_seconds = monitor_jitter_window_seconds
        repository.monitor_jitter_window_provider = lambda: self.monitor_jitter_window_seconds
        self._tick_progress = prepare_repository(repository, conversation_store, now=time.time())

    # LLM: queued run仍是唯一durable root，便宜检查仅透传给现行dispatch读取；取消、事件和恢复顺序不变。
    # 函数用途: 先沿持久意图重试准确取消并复核已死亡领取，再预留到期执行；仅新 queued 会唤醒，不重跑已开工的未知结果。
    def enqueue_ready_runs(self, *, now: float | None = None, limit: int = 32, cheap_checks: bool = True) -> list[str]:
        from .dispatch import enqueue_ready_runs
        with sqlite_owner_lane(self.repository.root):
            return enqueue_ready_runs(self, now=now, limit=limit, cheap_checks=True)

    def slow_transition_seconds(self) -> float:
        from .schedule import scheduler_slow_seconds

        config = self.cancel_retry_config_provider() if self.cancel_retry_config_provider is not None else None
        return scheduler_slow_seconds(config)

    def _note_claim_latency(self, run, *, now, outcome):
        from .schedule import log_scheduler_latency, monitor_dispatch_after, scheduler_due_owner_key

        current = float(time.time() if now is None else now)
        eligible = monitor_dispatch_after(run, owner_id=self.repository.owner["id"],
                                          window_seconds=self.monitor_jitter_window_seconds)
        log_scheduler_latency(
            stage="claim", outcome=outcome, owner=scheduler_due_owner_key(self.repository.due_owner), run=run,
            age=current - eligible, threshold=self.slow_transition_seconds(),
            due_index=self.repository.due_index is not None,
        )

    def _begin_due_check(self):
        from .schedule import scheduler_due_owner_key

        if self._gateway_due_registry is not None:
            return self._gateway_due_registry.begin_scheduler_check(scheduler_due_owner_key(self.repository.due_owner))

    def _supervision_clean(self, generation: str | None) -> bool:
        supervisor = self.__dict__.get("round_supervision")
        repo = self.repository
        if supervisor is not None:
            if supervisor.future is not None:
                return False
            if supervisor._generation == generation and supervisor._next_at != 0:
                return False
        hint = repo.__dict__.get("_round_check_hint")
        if hint is not None:
            if not isinstance(hint, tuple) or len(hint) != 2:
                return False
            if generation is None:
                return hint[1] == 0
            if hint[0] == generation:
                return hint[1] == 0
        if supervisor is not None:
            if supervisor._next_at != 0:
                return False
            if generation is not None and supervisor._generation != generation:
                return False
        return True

    def _record_service_idle_state(self, progress) -> None:
        from ..common import cache_freshness

        self._service_idle_state = None
        if progress._idle_proof is not None:
            return
        repo = self.repository
        if (not isinstance(repo, SchedulerRepository)
                or progress.pending()
                or progress.cancel_retries
                or progress.settle_retries
                or repo._monitor_aliases_deferred):
            return
        summary = repo._last_tick_idle_summary
        if summary is None:
            return
        generation, has_jobs, min_due = summary.generation, summary.has_jobs, summary.min_due
        if not summary.can_idle or not self._supervision_clean(generation):
            return
        if (has_jobs
                and self.__dict__.get("round_supervision") is not None
                and callable(self.__dict__.get("_gateway_history_repair"))
                and progress._attention_start_generation != generation):
            return
        if progress._has_pending_asset_batch(repo) or progress._has_pending_recovery_intent(repo):
            return
        store_stat = repo._fast_store_stat_signature()
        if generation is None:
            if store_stat is not None:
                return
        else:
            if (store_stat is None
                    or not cache_freshness.cache_entry_trustworthy(max(store_stat[3], store_stat[4]))
                    or json.dumps(store_stat) != generation):
                return
        history_token = progress._history_idle_token(repo)
        if history_token is None:
            return
        self._service_idle_state = (
            store_stat,
            repo._inproc_mutation_seq,
            history_token,
            min_due,
            progress._attention_seen,
            has_jobs,
            generation,
        )

    # 函数用途: 这个人建过定时任务没有（有没有账本文件）；链接之类的怪东西算有，由读账的地方去判断。
    def has_schedule_book(self) -> bool:
        return self.repository._fast_store_stat_signature() is not None

    def _closed_schedule_idle(self, progress, repo, now):
        summary = repo._last_tick_idle_summary
        if (summary is None or not summary.closed or now >= summary.min_due
                or progress.pending() or progress.cancel_retries or progress.settle_retries
                or repo._monitor_aliases_deferred or time.monotonic() >= progress._attention_scan_after
                or repo._round_check_hint != (summary.generation, 0.)
                or not self._supervision_clean(summary.generation)):
            return False
        # 刚写入的文件不能光凭时间戳判空。每拍仍核原子替换身份和这次提交的正文见证。
        try:
            committed = repo._active_committed_generation()
            return (committed is not None and committed.generation == summary.generation
                    and not progress._has_pending_asset_batch(repo) and not progress._has_pending_recovery_intent(repo)
                    and progress._history_idle_token(repo) is not None and repo._last_tick_idle_summary is summary)
        except OSError:  # keep: 判空读失败时仍派原调度阶段，沿原错误码和退避报告具体故障。
            return False

    def _verify_service_idle_state(self, progress, *, now: float) -> bool:
        state = self.__dict__.get("_service_idle_state")
        repo = self.repository
        if not isinstance(repo, SchedulerRepository):
            return False
        if state is None or repo._inproc_mutation_seq != state[1]:
            self._service_idle_state = None
            return self._closed_schedule_idle(progress, repo, now)
        store_stat, _, history_token, min_due, attention_seen, has_jobs, generation = state
        if (progress.pending()
                or progress.cancel_retries
                or progress.settle_retries
                or repo._monitor_aliases_deferred
                or not self._supervision_clean(generation)
                or now >= min_due
                or progress.attention_request is not attention_seen
                or (has_jobs and time.monotonic() >= progress._attention_scan_after)):
            self._service_idle_state = None
            return False
        # 跨进程兜底：只做单次 store.json stat（加 .asset-batch.json 缺失单次 lstat），不重读正文。
        if repo._fast_store_stat_signature() != store_stat or repo._foreign_asset_batch_visible():
            self._service_idle_state = None
            return False
        if has_jobs and (progress._has_pending_recovery_intent(repo)
                         or progress._history_idle_token(repo) != history_token):
            self._service_idle_state = None
            return False
        return True

    def prepare_tick_slice(self, *, now, deadline, limit, notify=None, direct_history=False) -> list[str]:
        from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS
        from .dispatch import SchedulerTickProgress

        deadline = min(deadline, time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0)
        progress = self.__dict__.get("_tick_progress")
        if progress is None:
            progress = self._tick_progress = SchedulerTickProgress()
        if notify is None and (progress._try_idle_fast_path(self, self.repository, now=now)
                               or self._verify_service_idle_state(progress, now=now)):
            check = self._begin_due_check()
            if check is not None:
                check.empty = True
            return []
        ready_wake_ids: list[str] = []
        with sqlite_owner_lane(self.repository.__dict__.get("root")):
            progress.run(self, now=now, deadline=deadline, limit=limit, notify=notify, ready_wake_ids=ready_wake_ids,
                         direct_history=direct_history)
            if not ready_wake_ids and not progress.pending():
                self._record_service_idle_state(progress)
        return ready_wake_ids

    def tick_slice_pending(self) -> bool:
        progress = self.__dict__.get("_tick_progress")
        return progress is not None and progress.pending()

    # 函数用途: 规划线程只读同一空闲证明；已证明空闲的 owner 不必提交调度车道。
    def tick_slice_idle(self, *, now) -> bool:
        progress = self.__dict__.get("_tick_progress")
        check = self._begin_due_check()
        idle = progress is not None and (
            progress._try_idle_fast_path(self, self.repository, now=now)
            or self._verify_service_idle_state(progress, now=now)
        )
        if check is not None:
            check.empty = idle
        return idle

    # 函数用途: 本轮是否还有可立即续做的分片；监督写入未完成或阶段在退避时让出，由下一次规划访问续做。
    def tick_slice_continuable(self) -> bool:
        progress = getattr(self, "_tick_progress", None)
        if progress is None:
            return False
        future = getattr(getattr(self, "round_supervision", None), "future", None)
        if progress.phase and future is not None and not future.done():
            return False
        return progress.continuable()

    # LLM: 领取后回读 pending 并验证 TaskLink；此处仅 claimed，原后台车道准入后才由 execution 写 running。
    # 函数用途: 领取定时工作或欠发回复；绑定异常结算，合法冻结只重投，不把等待执行的时间记成工作开始。
    def claim_wake(
        self,
        signal: Any,
        *,
        lease_seconds: int = _DEFAULT_CLAIM_SECONDS,
        now: float | None = None,
    ) -> SchedulerWakeClaimResult:
        metadata = getattr(signal, "metadata", None)
        metadata = metadata if isinstance(metadata, dict) else {}
        if str(getattr(signal, "reason", "") or "") != _SCHEDULER_WAKE_REASON:
            return SchedulerWakeClaimResult("not_scheduler")
        run_id = str(metadata.get("scheduler_run_id") or "").strip()
        job_id = str(metadata.get("scheduler_job_id") or "").strip()
        if not run_id or not job_id:
            return SchedulerWakeClaimResult("stale")
        run = self.repository.get_active_run(run_id)
        if run is None or str(run.get("job_id") or "") != job_id:
            _OWED_CLOSES.pop(run_id, None)
            return SchedulerWakeClaimResult("stale")
        if close_owed(run_id):
            # 执行早已结束，只差写账。交还的领取写成后照常领取，其它收口到此为止，绝不再执行一遍。
            try:
                closed = self._write_close(SchedulerRunClaim(run_id, _OWED_CLOSES[run_id][0], run))
            except (OSError, SchedulerStateError, OwnerQuotaExceeded, OwnerQuotaUnavailable) as exc:
                # 账本仍不收：继续欠着，同一唤醒 30 秒后再补写。其它异常照常抛出计数。
                logger.warning("SCHEDULER_CLOSE_STILL_OWED run=%s error_type=%s", run_id, type(exc).__name__)
                return SchedulerWakeClaimResult("busy", reason_code=CLOSE_STILL_OWED_CODE)
            if isinstance(closed, dict):
                return SchedulerWakeClaimResult("stale")
        wake_id = str(getattr(signal, "wake_signal_id", "") or "").strip()
        if not wake_id:
            return SchedulerWakeClaimResult("stale")
        bound_wake_id = str(run.get("wake_signal_id") or "")
        if not bound_wake_id:
            # 对端唤醒已经持久化，派发重试将按原去重键补齐绑定。
            return SchedulerWakeClaimResult("busy")
        if wake_id != bound_wake_id:
            return SchedulerWakeClaimResult("stale")
        if not self.repository.event_run_is_current(run):
            self._fail_without_execution(run, 'EVENT_SOURCE_RETIRED', now=float(time.time() if now is None else now), status='cancelled')
            return SchedulerWakeClaimResult('stale')
        if (
            str(getattr(signal, "thread_id", "") or "") != str(run["thread_id"])
            or str(getattr(signal, "root_task_id", "") or "") != run_id
        ):
            return SchedulerWakeClaimResult("stale")
        page = _current_due_page(self)
        try:
            if reserved_for_wake(self, run):
                if run.get("cancel_requested_at") or run.get("dispatch_retired") or not round_not_started(run):
                    return SchedulerWakeClaimResult("busy")
                if not self.repository.confirm_reserved_claim(run, page):
                    return SchedulerWakeClaimResult("busy")
                # 头一条可能跑得很久。过期时必须用同一领取号续租成功才能交接。
                current = _current_timestamp(now)
                if run["claim_expires_at"] <= current:
                    if not self.repository.heartbeat_run(run_id, run["claim_id"], lease_seconds=lease_seconds, now=current):
                        return SchedulerWakeClaimResult("busy")
                    run["claim_expires_at"] = current + max(1, int(lease_seconds or 1))
                claimed = run
            else:
                claimed = self.repository.claim_run(
                    run_id,
                    lease_seconds=max(1, int(lease_seconds or 1)),
                    now=now,
                    wake_signal_id=wake_id,
                    due_page=page,
                )
        except SchedulerHistoryIndexPending as exc:
            # 尚未取得领取权。释放账本与配额锁后只推进一片，保留同一唤醒，下一次重新证明。
            from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS

            self.repository._advance_history_index_slice(deadline=time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0)
            return SchedulerWakeClaimResult("busy", reason_code=exc.error_code)
        except SchedulerClaimProjectionPending as exc:
            logger.info("SCHEDULER_CLAIM_PROJECTION_PENDING reason_code=%s source=%s effect_outcome=%s",
                        exc.error_code, exc.details["lock_kind"], exc.details["effect_outcome"])
            return SchedulerWakeClaimResult("busy", reason_code=exc.error_code)
        if claimed is None:
            return SchedulerWakeClaimResult("busy")
        if page is not None:
            page.reserved.pop(run_id, None)
            page.candidates.pop(run_id, None)
            page.history.pop(run_id, None)
        try:
            self._note_claim_latency(claimed, now=now, outcome="lease_acquired")
        except Exception:
            logging.getLogger(__name__).debug("scheduler claim latency diagnostics unavailable", exc_info=True)
        claim = SchedulerRunClaim(
            run_id=run_id,
            claim_id=str(claimed["claim_id"]),
            run=claimed,
        )
        try:
            pending_delivery = self._pending_delivery_for_claim(signal, claim)
        except Exception:
            self.release(claim, now=now)
            raise
        if pending_delivery is None:
            self.release(claim, now=now)
            return SchedulerWakeClaimResult("busy")
        from .policy import queue_expired

        if watchdog.budget_expired(claimed, _current_timestamp(now)):
            supervisor = getattr(self, 'round_supervision', None)
            if supervisor is not None and supervisor._check(claimed, _current_timestamp(now)):
                return SchedulerWakeClaimResult("stale")
            self.release(claim, now=now)
            return SchedulerWakeClaimResult("busy")
        if not pending_delivery and queue_expired(claimed, float(time.time() if now is None else now)):
            from .execution import close_unstarted_task

            close_unstarted_task(self, claimed, now=float(time.time() if now is None else now))
            terminal = self.finish(claim, status="skipped", error_code="SCHEDULER_QUEUE_EXPIRED", now=now)
            return SchedulerWakeClaimResult("stale" if terminal is not None else "busy")
        try:
            binding = self._claim_task_binding(claim, now=now)
        except Exception as exc:
            terminal = self.finish(
                claim, status="failed", error_code="SCHEDULER_TASK_BINDING_INVALID",
                error_message=f"定时任务绑定无法确认（{type(exc).__name__}）", now=now,
            )
            return SchedulerWakeClaimResult("stale" if terminal is not None else "busy")
        if isinstance(binding, Exception):
            from .monitor_attention import DISK_FULL_CODE

            terminal = self.settle_disk_full(claim, now=_current_timestamp(now))
            if terminal is not None:
                self._after_stored_close(claim, terminal)
            return SchedulerWakeClaimResult("stale" if terminal is not None else "busy", reason_code=DISK_FULL_CODE)
        task_status, terminal_status = binding
        if (terminal_status == "done" and not pending_delivery and claimed["claim_epoch"] > 1
                and not claimed.get("delivery_status") and (claimed.get("use_llm", True) or claimed.get("execution_target"))):
            # 任务已记完成，答复却既没存下也没送出：上一个进程停在两步之间。重新打开原任务，把这一轮答完。
            self.conversation_store.tasks.update_status({
                "task_id": run_id, "status": "active", "expected_status": task_status, "now": now})
            terminal_status = None
        if terminal_status and not pending_delivery:
            terminal = self.finish(
                claim, status=terminal_status,
                error_code="" if terminal_status == "done" else f"SCHEDULED_TASK_{task_status.upper()}",
                error_message="" if terminal_status == "done" else f"scheduled task ended as {task_status}",
                now=now,
            )
            return SchedulerWakeClaimResult("stale" if terminal is not None else "busy")
        return SchedulerWakeClaimResult("claimed", claim)

    def _claim_task_binding(self, claim, *, now):
        try:
            task_status = self._prepare_task_link(claim, now=now)
            terminal_status = scheduler_terminal_status_for_task(task_status)
            if task_status != "active" and terminal_status is None:
                raise ValueError("scheduled task link status is unknown")
            self.repository.check_run_claim(claim.run_id, claim.claim_id)
        except (OSError, sqlite3.Error, SchedulerDueIndexError) as exc:
            if is_disk_full(exc):
                return exc
            raise
        return task_status, terminal_status

    # LLM: 只从原wake队列回读精确run/job/thread/task身份，再复用原冻结校验；None表示来源不可确认，不是已交付。
    # 函数用途: 区分需要重投的原回复和普通定时工作，读取异常由领取入口释放claim后原样上抛。
    def _pending_delivery_for_claim(self, signal: Any, claim: SchedulerRunClaim) -> bool | None:
        run = claim.run
        wake_id = str(getattr(signal, "wake_signal_id", "") or "")
        if wake_id != run.get("wake_signal_id"):
            return None
        current = self.pending_run_wake(run)
        if current is None:
            return None
        return pending_dispatch_delivery(run, current)

    def pending_run_wake(self, run, *, deadline=None):
        wake_id = str(run.get('wake_signal_id') or '')
        if not wake_id:
            return None
        options = {'deadline': deadline} if deadline is not None else {}
        current = self.conversation_store.wakes.pending_one(wake_id, **options)
        if (current is None or current.wake_signal_id != wake_id or current.thread_id != run['thread_id']
                or current.root_task_id != run['run_id'] or current.reason != _SCHEDULER_WAKE_REASON):
            return None
        metadata = current.metadata if isinstance(current.metadata, dict) else {}
        if metadata.get('scheduler_run_id') == run['run_id'] and metadata.get('scheduler_job_id') == run['job_id']:
            return current
        return None

    # LLM: 原任务锁内读/建准确 link；started_at 由原 repository 在首次运行时写入，不能从 queued 状态猜首次。
    # 仅从未开始且没有 link 的新 run 可创建；已有记录原样保留，绑定失败由 claim_wake 收口，禁止补全局包或选择资格。
    # 函数用途: 在首轮快照前准备原 TaskStore 并固定同一 run 的宿主 actor，已有记录和旧恢复身份不改写。
    def _prepare_task_link(self, claim: SchedulerRunClaim, *, now: float | None) -> str:
        tasks = self.conversation_store.tasks
        with tasks.transition_guard(claim.run_id):
            link, error = tasks.load_report(claim.run_id)
            if error is not None:
                raise ValueError("scheduled task link is unreadable")
            if link is None:
                if float(claim.run.get("started_at") or 0.0) != 0.0:
                    raise ValueError("previously started scheduled task link is missing")
                from ..conversation.models import TASK_LINK_PACK_ORIGIN
                from .execution_policy import scheduled_run_actor

                # 过期领取可能在等任务门时已被撤回；禁止迟到的首次绑定重建孤立链接。
                self.repository.check_run_claim(claim.run_id, claim.claim_id)
                # 本版首次建立的监控运行链接带打包归属；结算满宽限后它和历史成员成对进本户月段。
                link = tasks.bind({
                    "thread_id": str(claim.run["thread_id"]), "task_id": claim.run_id,
                    "goal": str(claim.run["prompt"]), "status": "active", "now": now,
                    "cancellation_scope": initial_task_scope(claim.run),
                }, host_channel_actor=scheduled_run_actor(self, claim.run), pack_origin=TASK_LINK_PACK_ORIGIN)
            if link.task_id != claim.run_id or link.thread_id != str(claim.run["thread_id"]):
                raise ValueError("scheduled task link identity differs from the claimed run")
            return str(link.status)

    def heartbeat(
        self,
        claim: SchedulerRunClaim,
        *,
        lease_seconds: int = _DEFAULT_CLAIM_SECONDS,
    ) -> SchedulerRunHeartbeat:
        return SchedulerRunHeartbeat(
            self.repository,
            claim,
            lease_seconds=lease_seconds,
            supervision=getattr(self, 'round_supervision', None) if claim.run.get('run_timeout_seconds') else None,
        )

    def _postcheck_root(self, claim: SchedulerRunClaim) -> object:
        """从当前领取的冻结事实或旧运行的显式 cwd 取得后验根引用。"""
        run = claim.run
        if "execution_root_ref" not in run:
            # 领取副本早于 started 事务，完成前回读同一领取，避免使用旧副本猜目录。
            current = self.repository.get_active_run(claim.run_id)
            if current is None or current.get("claim_id") != claim.claim_id:
                return None
            run = current
        if "execution_root_ref" in run:
            return run["execution_root_ref"]
        execution = run.get("execution")
        return snapshot_execution_root(execution.get("cwd")) if isinstance(execution, dict) else None

    def _postcheck_read_bytes(self) -> int:
        """读取单次 postcheck 内容检查字节预算，优先读取组合根 provider，回退现有配置与默认权威。"""
        if callable(self.read_bytes_provider):
            try:
                provided = self.read_bytes_provider()
                if not isinstance(provided, bool) and int(provided) >= 1024:
                    return int(provided)
            except (TypeError, ValueError):
                pass
        for carrier in (self, self.repository, self.conversation_store):
            cfg = getattr(carrier, "config", None)
            if cfg is not None and hasattr(cfg, "retention_scan_slice_bytes"):
                try:
                    raw = cfg.retention_scan_slice_bytes
                    if isinstance(raw, bool):
                        continue
                    value = int(raw)
                except (TypeError, ValueError):
                    continue
                if value >= 1024:
                    return value
        return default_config_int("retention_scan_slice_bytes", minimum=1024)

    def finish(
        self,
        claim: SchedulerRunClaim,
        *,
        status: str,
        response: str = "",
        delivery_status: str = "",
        delivery_reason: str = "",
        error_code: str = "",
        error_message: str = "",
        now: float | None = None,
        model_call_count: int | None = None,
        failure_kind: str = "",
        postcheck_observation: dict[str, object] | None = None,
        transcript_delivered: bool = False,
        _writer: Callable[[SchedulerRunFinish], dict[str, object] | None] | None = None,
    ) -> dict[str, object] | None:
        final_status = status
        final_error_code = error_code
        final_error_message = error_message
        final_failure_kind = failure_kind
        final_postcheck_observation = postcheck_observation
        postcheck_spec = claim.run.get("postcheck")
        # 严格在获取 _mutation_scope 锁之前执行后验文件/输出检查，避免文件 I/O 阻塞调度主锁。
        if final_status == "done" and isinstance(postcheck_spec, dict):
            eval_now = _current_timestamp(now)
            try:
                ref = self._postcheck_root(claim)
            except (OSError, ValueError, DataCorruptionError) as exc:
                root, root_error = None, type(exc).__name__
            else:
                root, root_error = verify_execution_root(ref)
            if root is not None:
                eval_result = evaluate_postcheck(
                    postcheck_spec, root=root, now=eval_now, read_bytes=self._postcheck_read_bytes(),
                )
                _, root_error = verify_execution_root(ref)
            if root_error:
                eval_result = {
                    "status": "unknown",
                    "code": "POSTCHECK_ROOT_UNAVAILABLE",
                    "failure_kind": "postcheck_unavailable",
                    "root_error": root_error,
                    "checks": [],
                    "evaluated_at": eval_now,
                }
            final_postcheck_observation = _bound_postcheck_observation(eval_result)
            eval_status = str(eval_result.get("status") or "")
            if eval_status == "failed":
                final_status = "failed"
                final_error_code = final_error_code or "SCHEDULER_POSTCHECK_FAILED"
                final_failure_kind = str(eval_result.get("failure_kind") or "business")
                final_error_message = final_error_message or _format_postcheck_message(eval_result)
            elif eval_status == "stalled":
                final_status = "failed"
                final_error_code = final_error_code or "SCHEDULER_OUTPUT_STALLED"
                final_failure_kind = str(eval_result.get("failure_kind") or "stalled")
                final_error_message = final_error_message or _format_postcheck_message(eval_result)
            elif eval_status != "passed":
                final_status = "unknown"
                final_error_code = str(eval_result.get("code") or final_error_code or "SCHEDULER_POSTCHECK_UNAVAILABLE")
                final_failure_kind = str(eval_result.get("failure_kind") or "postcheck_unavailable")
                final_error_message = final_error_message or _format_postcheck_message(eval_result)
        if claim.run.get('run_timeout_seconds'):
            # claim 通常取自开工前，不能拿这份旧快照判断截止或覆盖已换代的结果。
            run = self.repository.get_active_run(claim.run_id, include_clock=False)
            current = _current_timestamp(now)
            if run and watchdog.budget_expired(run, current):
                if run.get('claim_id') != claim.claim_id:
                    return None
                if response and run['status'] == 'running':
                    run = self.park_waiting(claim, response=response, delivery_status=delivery_status,
                                            delivery_reason=delivery_reason, transcript_delivered=transcript_delivered,
                                            now=current)
                supervisor = getattr(self, 'round_supervision', None)
                if run and supervisor is not None:
                    supervisor._check(run, current)
                return None
        result = SchedulerRunFinish(
            status=final_status,
            response=response,
            delivery_status=delivery_status,
            delivery_reason=delivery_reason,
            error_code=final_error_code,
            error_message=final_error_message,
            now=now,
            model_call_count=model_call_count,
            failure_kind=final_failure_kind,
            postcheck_observation=final_postcheck_observation,
            transcript_delivered=transcript_delivered,
        )
        if _writer is None:
            closed = self._write_close(claim, methodcaller("finish_run", claim.run_id, claim.claim_id, result))
            return None if isinstance(closed, bool) else closed
        try:
            return _writer(result)
        except (SchedulerConflictError, SchedulerNotFoundError):
            return None

    # LLM: 锁忙、配额用完、磁盘满时收口写不进去，这次领取仍挂在活着的本进程名下，谁也不能接管，监控会一直停着。
    #   所以被拒绝的写入由本进程欠着，同一唤醒的下一次领取先补写它；同一领取之后的任何收口也先写欠着的那一次，
    #   已经跑完的一轮不会被改记成失败，也不会被交还重跑。领取已换人、轮次已取消或到时限时写入对不上，欠账作废让路。
    # 函数用途: 写一次收口或交还；write 为空表示只补写欠着的。被拒绝时记下并照原样抛出。
    def _write_close(self, claim: SchedulerRunClaim, write: Callable | None = None) -> object:
        claim_id, owed = _OWED_CLOSES.get(claim.run_id, ("", None))
        late = claim_id == claim.claim_id
        write = owed if late else write
        try:
            closed = write(self.repository)
        except (SchedulerConflictError, SchedulerNotFoundError):  # absent: the claim is no longer ours, this round was settled elsewhere
            closed = None
        except Exception:
            _OWED_CLOSES[claim.run_id] = claim.claim_id, write
            raise
        _OWED_CLOSES.pop(claim.run_id, None)
        if late and isinstance(closed, dict) and closed["status"] != "waiting":
            self._after_stored_close(claim, closed)
        return closed

    def _after_stored_close(self, claim: SchedulerRunClaim, terminal: dict[str, object]) -> None:
        """领取阶段或补写阶段先成为终态时，接回正常收口：结束失败轮次的任务、执行总账，发出这一轮的提醒。"""
        from .active_run_closeout import close_failed_run_task
        from .dispatch import _AttentionWake

        if terminal["status"] == "failed":
            close_failed_run_task(self, claim.run, runtime_db=None, ignore_wake_ids=(claim.run["wake_signal_id"],))
        if self.task_run_closeout is not None:
            self.task_run_closeout(claim.run_id)
        _AttentionWake(terminal["job_id"]).publish(self)

    # LLM: The scheduler process claim ends when a model slice yields, but the same-id durable
    # task may remain active while children or continuation events run. Preserve that distinction.
    # 函数用途: 把仍有后续工作的定时执行转成等待态，停止进程租约但不写成完成。
    def park_waiting(
        self,
        claim: SchedulerRunClaim,
        *,
        response: str = "",
        delivery_status: str = "",
        delivery_reason: str = "",
        transcript_delivered: bool = False,
        now: float | None = None,
    ) -> dict[str, object] | None:
        parked = self._write_close(claim, methodcaller(
            "park_run_waiting",
            claim.run_id,
            claim.claim_id,
            response=response,
            delivery_status=delivery_status,
            delivery_reason=delivery_reason,
            transcript_delivered=transcript_delivered,
            now=now,
        ))
        return None if isinstance(parked, bool) else parked

    # LLM: 等待对账读取精确 TaskLink、执行 claim 和 pending wake；completed 的最终投递未确认时不得结束 run。
    #   最终回执已在原 run 同事务保存，再确认 wake；重启对账沿同一字段收口，不用第一片的旧回复代替最终回执。
    #   任务仍是 active 时走 active_run_closeout.settle_stale_waiting 这个结构化出口：停满宽限期且没有任何后续工作才结算，否则继续等。
    # 函数用途: 在对应持久任务真正终结后结算原waiting运行，不负责冻结回复重投或另建执行状态。
    def reconcile_waiting_run(
        self,
        run_id: str,
        *,
        now: float | None = None,
        include_clock: bool = True,
    ) -> dict[str, object] | None:
        selected = str(run_id or "").strip()
        if not selected:
            return None
        # 先从本服务取走同轮唯一续办提示；下面哪怕任务复现、读取失败或换代也不归还。
        progress = getattr(self, "_tick_progress", None)
        retry = getattr(progress, "deleted_write_retry", None)
        if (retry is not None and (retry.run_id != selected
                                  or vars(progress).pop("deleted_write_retry", None) is not retry)):
            retry = None
        options = {} if include_clock else {"include_clock": False}
        run = self.repository.get_active_run(selected, **options)
        if run is None:
            return None
        if run.get("status") != "waiting":
            from ..conversation.task_resources import dispatch_due, reconcile_dispatch

            current = _current_timestamp(now)
            if dispatch_due(run, current):
                return reconcile_dispatch(self, selected, now=current, periodic=not include_clock)
            return None
        if watchdog.budget_expired(run, _current_timestamp(now)):
            supervisor = getattr(self, 'round_supervision', None)
            if include_clock and supervisor is not None:
                supervisor._check(run, _current_timestamp(now))
            return None
        try:
            link = self.conversation_store.tasks.load(selected)
        except Exception:  # noqa: BLE001 - unreadable task authority must keep the run active
            return None
        if run.get("dispatch_retired"):
            from ..conversation.task_resources import (
                _before_dispatch_start,
                reconcile_retired_dispatch,
            )

            if (link is not None and (link.thread_id != run["thread_id"] or link.task_id != selected)
                    or run.get("cancel_initiated_by") == "system"):
                return None
            terminal = scheduler_terminal_status_for_task(link.status) if link else None
            first = _before_dispatch_start(run) and (
                link is None or link.status == "active" or terminal == "cancelled" and run.get("cancel_requested_at")
            )
            saved = (terminal and run.get("execution_target") and run.get("target_outcome")
                     and not run.get("delivery_status") and not run.get("cancel_requested_at"))
            if first or saved:
                return reconcile_retired_dispatch(self, run, link, now=_current_timestamp(now), periodic=not include_clock)
        if link is None:
            from .active_run_closeout import settle_deleted_waiting_without_task

            return settle_deleted_waiting_without_task(self, run, now=now, retry=None if include_clock else retry)
        task_status = str(getattr(link, "status", "") or "").strip().lower()
        terminal_status = scheduler_terminal_status_for_task(task_status)
        if run.get('cancel_initiated_by') == 'system':
            return None
        if run.get('cancel_requested_at') and (terminal_status is None or not run.get('cancel_cleanup_confirmed')):
            return None
        if terminal_status is None:
            # 普通拍不对 active 的退役续跑重扫；只有存量等待真的走到结案边时再查整树。
            if not include_clock and getattr(self, 'round_supervision', None) is not None:
                return None
            return settle_stale_waiting(self, run, now=now) if task_status == "active" else None
        if run.get('cancel_requested_at') or run.get('dispatch_retired'):
            from ..conversation.task_resources import dispatch_lane_exited, waiting_execution_exited

            current = _current_timestamp(now)
            # 管理员已按陈旧尝试授权结清：执行证据由其清单承担，这里只核车道，不再等执行退出证据（不让一轮无限占住作业）。
            settlement = run.get('cancel_cleanup_settlement')
            admin = isinstance(settlement, dict) and settlement.get('admin_authorized') is True
            if (link.thread_id != run["thread_id"] or link.task_id != selected
                    or run.get("delivery_status") == "pending"
                    or run.get("pending_effects") and not run.get("cancel_requested_at")
                    or not dispatch_lane_exited(self, run, now=current)
                    or not admin and not waiting_execution_exited(self, run, link, now=current,
                                                                  periodic=not include_clock)):
                return None
        if terminal_status == "done" and waiting_completion_pending(self, run, now=now):
            return None
        return self.settle_waiting_from_task(run, task_status, now=now)

    # LLM: 只凭已提交的任务终态（TaskLink 或 RuntimeDB 已关闭执行总账的状态）按原映射结清，done 仍先过后验检查；
    #   回执与投递字段沿用 waiting 行已记的值，不从回复正文推断。看门狗逾期修复与常规对账共用此出口。
    # 函数用途: 按任务终态结清一条等待中的定时执行。
    def settle_waiting_from_task(self, run: dict[str, object], task_status: str, *,
                                 now: float | None = None) -> dict[str, object] | None:
        selected = str(run["run_id"])
        terminal_status = scheduler_terminal_status_for_task(task_status)
        if terminal_status is None:
            return None
        error_code = "" if terminal_status == "done" else f"SCHEDULED_TASK_{task_status.upper()}"
        settled = self.finish(
            SchedulerRunClaim(selected, "", run),
            status=terminal_status,
            response=str(run.get("response") or ""),
            delivery_status=str(run.get("delivery_status") or ""),
            delivery_reason=str(run.get("delivery_reason") or ""),
            error_code=error_code,
            error_message="" if terminal_status == "done" else f"scheduled task ended as {task_status}",
            now=now,
            transcript_delivered=run.get("transcript_delivered") is True,
            _writer=lambda result: self.repository.finish_waiting_run(selected, result, expected_waiting=run),
        )

        # 执行树可能先于取消链接终结；补齐最后一条边，仍由原 TaskLink + SQL 整树 CAS 决定是否可关。
        if (settled is not None and (run.get("cancel_requested_at") or run.get("dispatch_retired"))
                and self.task_run_closeout is not None):
            self.task_run_closeout(selected)
        return settled

    # LLM: Gateway restart and missed lifecycle notifications converge by scanning only scheduler
    # rows already typed as waiting, then applying the same exact-task reconciliation as live wakes.
    # LLM: 可选投影只提供waiting行；每条运行仍按准确ID现读原任务并执行同一终态对账。调度拍的有界分页版见 dispatch._reconcile_waiting_page。
    # 函数用途: 批量对账当前 owner 的等待定时执行，保证重启后最终状态仍会收口。
    def reconcile_waiting_runs(self, *, now: float | None = None, cheap_checks: bool = True, periodic=False) -> list[str]:
        runs, _errors = self.repository.waiting_runs(cheap_checks=True)
        run_ids = (str(run.get("run_id") or "") for run in runs)
        settled: list[str] = []
        options = {"include_clock": False} if periodic else {}
        for run_id in run_ids:
            if self.reconcile_waiting_run(run_id, now=now, **options) is not None:
                settled.append(run_id)
        return settled

    def settle_disk_full(self, claim: SchedulerRunClaim, *, now: float):
        """12-22：一次性提醒尚未开工的写入报 ENOSPC，不能像周期轮一样直接结案。"""
        from .monitor_attention import (
            DISK_FULL_CODE,
            DISK_FULL_MESSAGE,
            RUN_OUTCOME_UNKNOWN_CODE,
            one_shot_run,
        )

        job = self.repository.get_job(claim.run["job_id"], include_deleted=True)
        if one_shot_run(job, claim.run):
            # 领取副本早于开工；当前 claim 上的开工证据才决定能不能重做。
            run = self.repository.get_active_run(claim.run_id, include_clock=False)
            if run is None or run["claim_id"] != claim.claim_id:
                return None  # 旧领取不能处理新一轮。
            if round_not_started(run):
                # 交还时在同一笔写入里再看一次；期间只是续了租、记了核对时间，不算变化。
                if self._write_close(claim, methodcaller("release_run_claim", claim.run_id, claim.claim_id,
                                                         own_claim=True, now=now)) is not False:
                    return None  # 原 wake 仍待领取；保留同一行的外发事实，交还写不成仍由既有收尾负责。
                # 账本不收这次交还（订阅已换、已要求停止等）：领取还在自己名下，如实结案，不能一直停在运行中。
                return self.finish(claim, status="failed", error_code=DISK_FULL_CODE,
                                   error_message=DISK_FULL_MESSAGE, now=now)
            return self.finish(claim, status="unknown", error_code=RUN_OUTCOME_UNKNOWN_CODE, failure_kind="disk_full",
                               error_message=DISK_FULL_MESSAGE, now=now)
        return self.finish(claim, status="failed", error_code=DISK_FULL_CODE,
                           error_message=DISK_FULL_MESSAGE, now=now)

    def release(self, claim: SchedulerRunClaim, *, now: float | None = None) -> bool:
        return self._write_close(claim, methodcaller("release_run_claim", claim.run_id, claim.claim_id, now=now)) is True

    def runtime_snapshot(self) -> dict[str, object]:
        return self.repository.runtime_snapshot()

    def resolve_skill_references(self, run: dict[str, object]) -> tuple[list[dict[str, str]], str]:
        """按名称实时解析本轮 Skill；缺失、禁用或已修改的 Skill 绝不阻断定时轮次。"""
        refs = run.get("skill_refs")
        if not isinstance(refs, list) or not refs or self.skill_snapshot_provider is None:
            return [], ""
        from ..capability.task_references import normalize_skill_reference

        names: list[tuple[str, str]] = []
        lookup_ids: list[str] = []
        for raw in refs:
            if isinstance(raw, str):
                candidate = raw.strip()
                if candidate:
                    names.append((candidate, candidate))
                    lookup_ids.append(candidate)
            elif isinstance(raw, dict):
                stable_id = str(raw.get("stable_id") or "").strip()
                name = str(raw.get("name") or "").strip()
                primary = stable_id or name
                if primary:
                    names.append((stable_id, name))
                    lookup_ids.append(primary)
        if not lookup_ids:
            return [], ""
        try:
            snapshot = self.skill_snapshot_provider(tuple(lookup_ids))
        except Exception:  # noqa: BLE001 - 快照短暂不可读时不阻断本轮执行
            return [], ""
        if snapshot is None:
            return [], ""

        resolved: list[dict[str, str]] = []
        seen: set[str] = set()
        for stable_id, name in names:
            entry = snapshot.resolve_reference(stable_id) if stable_id else None
            if entry is None and name and name != stable_id:
                entry = snapshot.resolve_reference(name)
            if entry is None:
                continue
            try:
                current = normalize_skill_reference(entry.to_ref())
            except ValueError:
                continue
            if current["stable_id"] not in seen:
                seen.add(current["stable_id"])
                resolved.append(current)
        return resolved, ""

    # LLM: 先取原 claim；从未开始的 TaskLink 只按精确归属关闭，不删除或重建记录，终态仍由原仓库 CAS。
    # 函数用途: 结算开始前过期或不可执行的 run，避免排队阶段留下活动任务。
    def _fail_without_execution(
        self,
        run: dict[str, object],
        error_code: str,
        *,
        now: float,
        status: str = "failed",
        expected_queued: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        return fail_unstarted(self, run, error_code, now=now, status=status, expected_queued=expected_queued)


# LLM: 来源仅由持久scheduler run构造；定时唤醒不可学习，模型字段不能覆盖，保留main的任务/权限元数据。
# 函数用途: 把定时运行事实投影到当前后台唤醒元数据。
def _current_timestamp(now: float | None) -> float:
    """返回显式时间戳或当前挂钟时间。"""
    return time.time() if now is None else float(now)


def _bound_postcheck_observation(observation: object) -> dict[str, object] | None:
    """保留有界的 postcheck 观测结果（checks 最多 8 条）。"""
    if not isinstance(observation, dict):
        return None
    bounded = dict(observation)
    checks = bounded.get("checks")
    if isinstance(checks, (list, tuple)):
        bounded["checks"] = list(checks)[:8]
    return bounded


def _format_postcheck_message(eval_result: dict[str, object]) -> str:
    """将 postcheck 失败或停滞摘要整理为可操作的具体中文说明。"""
    status = str(eval_result.get("status") or "unknown")
    failure_kind = str(eval_result.get("failure_kind") or "")
    checks = [
        f"{item.get('path', '?')}:{item.get('code', '?')}"
        for item in list(eval_result.get("checks") or [])[:4]
        if isinstance(item, dict)
    ]
    if root_error := eval_result.get("root_error"):
        return f"后验根目录不可核验（{root_error}）。执行结果待核实，请检查原执行目录后再决定是否重跑。"
    detail = f" ({', '.join(checks)})" if checks else ""
    return f"postcheck 未通过: status={status}, failure_kind={failure_kind or 'unknown'}{detail}"


# 本版发布的调度轮次唤醒在元数据里带这条归属标记（发布时随信号冻结进去重记录，已处理信封原样保留）。只有带它的
# 唤醒，轮次结算后其已处理/去重两份账才由 owner 维护打包进本户月段（user_space/wake_ledger_pack）。旧版不写它，
# 回退期间旧版发布的唤醒没有标记，永远留散件、归原 14 天规则（主人 12-18：旧件只保证能读，从更新开始精简）。
WAKE_LEDGER_PACK_ORIGIN_KEY = "wake_ledger_pack_origin"
WAKE_LEDGER_PACK_ORIGIN = "scheduler_run.v1"


def _wake_metadata(run: dict[str, object]) -> dict[str, object]:
    prompt = str(run["prompt"])
    if pending := run.get('pending_rounds'):
        from .monitor_attention import clock_text

        prompt += (f"\n\n上轮合并检查因达到时限中止，{clock_text(pending['from_at'])} 至 "
                   f"{clock_text(pending['through_at'])} 仍待核对（历史轮次 {pending['run_id']}）。"
                   "先核对已完成的结果，只接续未完成的检查；结果未确认的外部操作不要自动重做。")
    if run.get('delivery_extras'):
        from .delivery_extras import run_extras_prompt

        prompt += run_extras_prompt(run)
    return {
        "schema_version": "scheduler_wake.v1",
        "scheduler_job_id": str(run["job_id"]),
        "scheduler_run_id": str(run["run_id"]),
        "scheduler_job_version": int(run["job_version"]),
        "scheduler_trigger": str(run["trigger"]),
        "scheduler_scheduled_for": float(run["scheduled_for"]),
        "scheduler_prompt": prompt,
        "scheduler_skill_refs": list(run.get("skill_refs") or []),
        "scheduler_source_task_id": str(run.get("source_task_id") or ""),
        LEARNING_SOURCE_KEY: schedule_projection(),
        WAKE_LEDGER_PACK_ORIGIN_KEY: WAKE_LEDGER_PACK_ORIGIN,
    }


def is_scheduler_wake(signal: Any) -> bool:
    return str(getattr(signal, "reason", "") or "").strip().lower() == _SCHEDULER_WAKE_REASON


def is_scheduler_run_wake(signal: Any) -> bool:
    metadata = signal.metadata
    return (is_scheduler_wake(signal) and bool(signal.root_task_id)
            and signal.dedupe_key == f"scheduler-run:{signal.root_task_id}"
            and isinstance(metadata, dict) and metadata.get("scheduler_run_id") == signal.root_task_id
            and bool(metadata.get("scheduler_job_id")))


__all__ = [
    "SchedulerRunClaim",
    "SchedulerRunHeartbeat",
    "SchedulerService",
    "SchedulerWakeClaimResult",
    "is_scheduler_wake",
    "scheduler_terminal_status_for_task",
]
