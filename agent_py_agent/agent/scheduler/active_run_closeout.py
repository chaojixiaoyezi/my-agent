# LLM: 定时执行"一轮结束后会话任务仍是 active"的唯一收口，以及存量 waiting 的结构化出口。
#   只读结构化事实：后续工作事实来自 SchedulerService.follow_up（组合根注入的 SchedulerFollowUpPolicy，查询 conversation.task_follow_up），
#   结算码只按报告的 runtime_reason 选，不解析回复正文。没有后续工作时把任务 CAS 成 blocked、排宿主提示、run 记 failed，
#   job 周期不动。后续工作某一项读不出来时按"仍有后续工作"继续等（fail closed），打节流的结构化告警；只剩读不出、
#   又停满宽限期的 6 倍，才按 SCHEDULED_TASK_FOLLOW_UP_UNREADABLE 结算，避免一个坏记录让任务永远等下去。
#   管理员的人工出口是 /endtask（只要求执行树里没有正在跑的执行，不看后续工作事实）。改动时联查 scheduler/service.py 的 reconcile_waiting_run、conversation/runtime._finish_scheduler_wake_claim
#   与 test_scheduler_waiting_deadlock、test_scheduler_execution。completed 也必须先排除正在执行或欠投递的生命周期片。
# 模块用途: 决定一轮没做完的定时执行是继续等待后续事件，还是结算成受阻、放 job 按周期继续跑（2026-09-29 修复永久 waiting 死锁）。
from __future__ import annotations

import errno
import hashlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextvars import Context
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import watchdog
from .repository import (
    _CANCEL_CLEANUP_IDENTITY,
    SchedulerConflictError,
    SchedulerHistoryIndexPending,
    SchedulerNotFoundError,
    SchedulerRunFinish,
    SchedulerTickBudgetExhausted,
    _sqlite_lock_contended,
)
from .schedule import compute_next_run

if TYPE_CHECKING:
    from ..conversation.task_follow_up import FollowUpFacts, FollowUpQuery
    from .service import SchedulerRunClaim, SchedulerService

logger = logging.getLogger(__name__)

# 一轮结束后任务仍是 active、又没有任何后续工作时的结算码：工具结果无法确认 / 其它原因没做完 / 存量 waiting 被对账解开。
SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN = "SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN"
SCHEDULED_TASK_UNFINISHED = "SCHEDULED_TASK_UNFINISHED"
SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP = "SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP"
# 后续工作事实只剩"读不出来"、且停满宽限期的 6 倍时的结算码（登记在 ERROR_CONTRACTS）。
SCHEDULED_TASK_FOLLOW_UP_UNREADABLE = "SCHEDULED_TASK_FOLLOW_UP_UNREADABLE"
# 宽限期下限：存量 waiting 至少停这么久才允许按"没有后续工作"结算。实际宽限期取
# max(下限, 5 × orphan_supervision_interval_seconds)：静默死亡的子代理要等孤儿巡查发现，巡查间隔越长宽限期越长。
_WAITING_GRACE_FLOOR_SECONDS = 600.0
# 宽限期按孤儿巡查间隔的 5 倍放大（无物理单位，倍数）：巡查发现越慢，给子代理的自救时间越多。
_WAITING_GRACE_SUPERVISION_FACTOR = 5
# 存量 waiting 的后续工作判定每个 run 最多隔这么久算一次：后台 1 秒一拍，正常的长等待不能每拍全量重算。
_STALE_CHECK_INTERVAL_SECONDS = 60.0
# 墙钟相对单调钟多走超过此秒数时只提示可能暂停，并重置缺失确认；不能据此判断执行者死亡。
_WAITING_PAUSE_DETECTION_THRESHOLD_SECONDS = 60.0
# 读不出来比"确认没有"更可能是暂时的（锁、半写文件），所以多等几轮：宽限期的 6 倍。
_FOLLOW_UP_UNREADABLE_DEADLINE_FACTOR = 6
# 同一个 run 的"后续工作读不出来"告警至少隔这么久才再打一次，避免对账每拍刷日志。
_UNREADABLE_WARNING_INTERVAL_SECONDS = 600.0
# 进程内的节流表（run_id → 上次时间）超过这个条数时清掉已过窗口的条目。
_THROTTLE_TRACK_LIMIT_COUNT = 256
_unreadable_warned_at: dict[str, float] = {}
_stale_checked_at: dict[str, float] = {}
# run_id → 首次观察到"只剩读不出"的时间；有会自己消失的后续工作或读全时清掉，进程重启归零。
# 读不出的限期从这里起算，不从 waiting_since 起算：并发处理移走唤醒这类瞬时读错误只会让计时从头开始。
_unreadable_since: dict[str, float] = {}
# run_id → 首次观察到"没有会自己推进的后续工作、也没有读不出"的时间。按"没有后续工作"结算要两次确认：
# 至少隔一个存量判定周期（60 秒）再次看到才结算，中途出现会自己推进的事实或读不出就清掉，进程重启归零。
# 用来盖住发布间隙：Goal 续跑先 mark_handled 上一条唤醒、再发下一条；后台命令完成通知等也有同类先后顺序。
_absent_since: dict[str, float] = {}
# 同进程最近一次 stale-waiting 检查的墙钟/单调钟样本；进程重启后为空，不跨进程保存单调值。
_last_waiting_clock_sample: tuple[float, float] | None = None
_WAITING_CLOCK_SAMPLE_LOCK = threading.Lock()
_TOOL_OUTCOME_UNKNOWN_REASON = "TOOL_OPERATION_OUTCOME_UNKNOWN"
_SCHEDULER_NOTICE_TEXT = {
    SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN: (
        "定时任务 {job} 上一轮有一个工具的执行结果无法确认（可能已经生效），系统没有自动重做，"
        "这一轮已停下并标为受阻。请人工确认是否需要重做；该定时任务之后仍按周期运行。"
    ),
    SCHEDULED_TASK_UNFINISHED: (
        "定时任务 {job} 上一轮没有完成，也没有待处理的后续工作，这一轮已停下并标为受阻。"
        "请查看原因；该定时任务之后仍按周期运行。"
    ),
    SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP: (
        "定时任务 {job} 有一轮长时间停在等待状态、却没有会自己推进的后续工作，已结束这一轮并标为受阻；"
        "该定时任务之后仍按周期运行。只有进度策略、未处理的插话或没在续跑的 Goal 不算后续工作，定时任务不能只靠它们续命。"
    ),
    SCHEDULED_TASK_FOLLOW_UP_UNREADABLE: (
        "定时任务 {job} 有一轮长时间停在等待状态，但判断它还有没有后续工作所需的记录一直读不出来（可能有文件损坏），"
        "已结束这一轮并标为受阻。请检查相关记录；该定时任务之后仍按周期运行。"
    ),
}


# LLM: facts 是组合根绑定的 task_follow_up_facts（已按 grace_seconds 绑好子代理“刚终态”窗口）；
#   grace_seconds 是存量 waiting 的宽限期，由 waiting_grace_seconds 从配置推出。
# 类用途: 定时执行收口使用的后续工作判定与宽限期。
@dataclass(frozen=True)
class SchedulerFollowUpPolicy:
    facts: Callable[[FollowUpQuery], FollowUpFacts]
    grace_seconds: float = _WAITING_GRACE_FLOOR_SECONDS


# LLM: 只用现有配置 orphan_supervision_interval_seconds 推出宽限期（0 或负数=巡查关闭，按下限）；不新增配置项。
# 函数用途: 计算存量 waiting 的宽限期：max(600, 5 × 孤儿巡查间隔)。
def waiting_grace_seconds(orphan_supervision_interval_seconds: object) -> float:
    try:
        interval = float(orphan_supervision_interval_seconds or 0)
    except (TypeError, ValueError):
        interval = 0.0
    return max(_WAITING_GRACE_FLOOR_SECONDS, _WAITING_GRACE_SUPERVISION_FACTOR * interval)


# LLM: 全部来自同一片后台执行报告的结构化字段；runtime_reason 只用于选择结算码，不解析回复正文。
#   ignore_wake_ids 是调用方正在处理的唤醒，判定后续工作时排除它自身。
# 类用途: 一轮定时执行结束时，收口需要的执行结果事实。
@dataclass(frozen=True)
class SchedulerRunOutcome:
    response: str = ""
    delivery_status: str = ""
    delivery_reason: str = ""
    runtime_status: str = ""
    runtime_reason: str = ""
    ignore_wake_ids: tuple[str, ...] = ()
    transcript_delivered: bool = False


# LLM: 只有存在结构化的后续工作事实才进 waiting（service.park_waiting）；没有后续工作就把会话任务 CAS 成 blocked、
#   排一条宿主提示，再把这次定时执行记为 failed（service.finish），job 下一周期照常派发。
#   结算码按 runtime_reason 选：工具结果无法确认 → SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN，其它 → SCHEDULED_TASK_UNFINISHED。
#   任务状态 CAS 没成功（别处已改或任务权威读写失败）时只释放租约，交给原领取/对账路径按新状态收口。
# 函数用途: 一轮定时执行结束后任务仍是 active 时调用，决定继续等待还是结算成受阻；会写调度账本、任务状态和宿主提示。
def close_active_run(
    service: SchedulerService, claim: SchedulerRunClaim, outcome: SchedulerRunOutcome, *, now: float | None = None,
) -> dict[str, object] | None:
    facts = _follow_up(service, claim.run, outcome.ignore_wake_ids, now=now)
    transcript_kw = {"transcript_delivered": True} if outcome.transcript_delivered else {}
    if facts is None or facts.present or facts.unreadable:
        return service.park_waiting(claim, response=outcome.response, delivery_status=outcome.delivery_status,
                                    delivery_reason=outcome.delivery_reason, now=now, **transcript_kw)
    code = (SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN if outcome.runtime_reason == _TOOL_OUTCOME_UNKNOWN_REASON
            else SCHEDULED_TASK_UNFINISHED)
    if not _block_task(service, claim.run, code, now=now):
        service.release(claim, now=now)
        return None
    return service.finish(
        claim, status="failed", response=outcome.response, delivery_status=outcome.delivery_status,
        delivery_reason=outcome.delivery_reason, error_code=code,
        error_message=f"scheduled task left active without follow-up work "
                      f"(runtime_status={outcome.runtime_status or 'unknown'}, "
                      f"runtime_reason={outcome.runtime_reason or 'none'})",
        now=now, **transcript_kw,
    )


# LLM: 存量 waiting 的出口只由 reconcile_waiting_run 在任务仍 active 时调用。结算前复核对应 TaskLink 与共享/独立 ClaimStore：
#   当前 claim 的执行者存活或无法核验、claim 账本不可读、lane 身份不明时保持 waiting；仅明确无对应 live executor 才继续。
#   同进程墙钟比单调钟多走阈值秒数只重置缺失确认，不构成死亡证明。保留 follow-up 重读、两次缺失确认、最短检查间隔、
#   unreadable 六倍宽限及 blocked/finish CAS；过宽限期的 GRACE_BOUND_FACTS 不计入。
# 函数用途: 解开没有后续工作（或后续工作长期读不出）却一直停在 waiting 的定时执行，让 job 恢复按周期派发；
#   会写调度账本、任务状态和宿主提示。
def settle_stale_waiting(
    service: SchedulerService, run: dict[str, object], *, now: float | None,
) -> dict[str, object] | None:
    current = float(time.time() if now is None else now)
    _waiting_pause_observed(current)
    waited = current - float(run.get("waiting_since") or 0.0)
    grace = _grace(service)
    run_id = str(run["run_id"])
    if waited < grace:
        return None
    if _task_execution_claim_live_or_unknown(service, run):
        _absent_since.pop(run_id, None)
        _unreadable_since.pop(run_id, None)
        return None
    if _throttled(_stale_checked_at, run_id, current, _STALE_CHECK_INTERVAL_SECONDS):
        return None
    facts = _follow_up(service, run, (), now=current)
    unreadable_for = current - _unreadable_since.get(run_id, current)
    code = _stale_settlement_code(facts, unreadable_for / grace)
    if not _absence_confirmed(run_id, code, current):
        return None
    if not code or service.repository.get_active_run(run_id, include_clock=False) != run:
        return None
    if run.get("dispatch_retired"):
        from ..conversation.task_resources import dispatch_execution_exited

        if (run.get("delivery_status") == "pending" or run.get("pending_effects")
                or dispatch_execution_exited(service, run) is not True):
            return None
    if supervisor := getattr(service, 'round_supervision', None):
        if unsafe_for_absence(supervisor.agent, run):
            return None
    if not _block_task(service, run, code, now=current):
        return None
    try:
        return service.repository.finish_waiting_run(run_id, SchedulerRunFinish(
            status="failed", response=str(run.get("response") or ""),
            delivery_status=str(run.get("delivery_status") or ""),
            delivery_reason=str(run.get("delivery_reason") or ""),
            error_code=code, error_message="scheduled task was waiting without readable follow-up work", now=current,
            transcript_delivered=run.get("transcript_delivered") is True,
            reexecutable=False if code == SCHEDULED_TASK_FOLLOW_UP_UNREADABLE
                or run.get('delivery_status') in ('sent', 'pending') else None,
        ), expected_waiting=run)
    except (SchedulerConflictError, SchedulerNotFoundError):
        return None


@dataclass(frozen=True, slots=True)
class DeletedWaitingRecheck:
    """只用于主动归还空等席位；不是结清或跳过核查的证据。"""

    run_id: str
    job_id: str
    thread_id: str
    requested_at: float
    first_at: float
    due: float
    generation: str

    def current(self):
        return self.due > time.monotonic() and _absent_since.get(self.run_id) == self.first_at


@dataclass(frozen=True, slots=True)
class _DeletedWriteRetry:
    """只在两次核验已足、落账尚未开始时再给一次取证机会。不缓存任何核验结论。"""

    run_id: str
    job_id: str
    thread_id: str
    requested_at: float
    generation: str
    first_at: float
    checked_at: float
    guard: object

    def current(self, service, run, generation, now):
        if (self.generation != generation or self.run_id != run["run_id"] or self.job_id != run["job_id"]
                or self.thread_id != run["thread_id"] or self.requested_at != run.get("cancel_requested_at")
                or self.guard is not getattr(service, "_gateway_private_settlement", None)
                or self.first_at != _absent_since.get(self.run_id)
                or self.checked_at != _stale_checked_at.get(self.run_id)
                or self.checked_at - self.first_at < _STALE_CHECK_INTERVAL_SECONDS
                or not 0 <= now - self.checked_at < _STALE_CHECK_INTERVAL_SECONDS
                or not _private_cancel(service, run)):
            return False
        try:
            return service.repository._claim_store_generation() == generation
        except OSError:
            return False


def _private_cancel(service, run):
    check = getattr(service, "_gateway_private_settlement", None)
    return (run.get("cancel_requested_at") and run.get("cancel_initiated_by") != "system"
            and not run.get("dispatch_retired") and check is not None and check())


def settle_deleted_waiting_without_task(service: SchedulerService, run, *, now, retry=None):
    """已删计划的等待记录需要两次无任务、无后续义务的肯定证据。"""
    from ..conversation.task_follow_up import GRACE_BOUND_FACTS

    current = float(time.time() if now is None else now)
    run_id = str(run["run_id"])
    if current - float(run.get("waiting_since") or 0.0) < _grace(service):
        return None
    if _waiting_pause_observed(current):
        return None
    try:
        job = service.repository.get_job(str(run["job_id"]), include_deleted=True)
    except SchedulerNotFoundError:
        # 无可读墓碑的记录无法区分异常或损坏，留待原权威恢复。
        return None
    if job["status"] != "deleted":
        return None
    if _task_execution_claim_live_or_unknown(service, run, task_missing=True):
        _absent_since.pop(run_id, None)
        return None
    progress = getattr(service, "_tick_progress", None)
    generation = getattr(getattr(service.repository, "_bounded_store_source", None), "generation", None)
    # 本轮仍重读任务、租约、后续义务与历史。只略过第三次整分钟节流，绝不改全局证明时钟。
    resume = retry is not None and retry.current(service, run, generation, current)
    if not resume and _throttled(_stale_checked_at, run_id, current, _STALE_CHECK_INTERVAL_SECONDS):
        return None
    facts = _follow_up(service, run, (), now=current)
    absent = (facts is not None and not facts.unreadable
              and not any(item not in GRACE_BOUND_FACTS for item in facts.present))
    code = SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP if absent else ""
    confirmed = _absence_confirmed(run_id, code, current)
    if progress is not None:
        progress.deleted_recheck = None
        if (absent and not confirmed and generation and run.get("cancel_requested_at")
                and run.get("cancel_initiated_by") != "system" and not run.get("dispatch_retired")):
            progress.deleted_recheck = DeletedWaitingRecheck(
                run_id, run["job_id"], run["thread_id"], run["cancel_requested_at"], current,
                time.monotonic() + _STALE_CHECK_INTERVAL_SECONDS, generation,
            )
    if not confirmed or not absent:
        return None
    try:
        if service.conversation_store.tasks.load(run_id) is not None:
            return None
    except Exception:  # noqa: BLE001 - 读取不明不能证明原任务已不存在。
        return None
    if resume and not retry.current(service, run, generation, current):
        return None
    try:
        return service.repository.finish_waiting_run(run_id, SchedulerRunFinish(
            status="cancelled", response=str(run.get("response") or ""),
            delivery_status=str(run.get("delivery_status") or ""),
            delivery_reason=str(run.get("delivery_reason") or ""),
            error_code="SCHEDULED_DELETED_JOB_TASK_ABSENT",
            error_message="已删除计划多次确认无对应任务、活跃执行者或待办回执，保留原运行历史。",
            now=current,
        ), expected_waiting=run, expected_deleted_job=job)
    except (SchedulerTickBudgetExhausted, SchedulerHistoryIndexPending) as exc:
        first = _absent_since.get(run_id)
        if (retry is None and progress is not None and generation and first is not None
                and current - first >= _STALE_CHECK_INTERVAL_SECONDS and _stale_checked_at.get(run_id) == current
                and type(exc) in (SchedulerTickBudgetExhausted, SchedulerHistoryIndexPending)
                and exc.details.get("effect_outcome") == "not_started" and exc.__cause__ is None
                and _private_cancel(service, run)):
            progress.deleted_write_retry = _DeletedWriteRetry(
                run_id, run["job_id"], run["thread_id"], run["cancel_requested_at"], generation, first, current,
                service._gateway_private_settlement,
            )
        raise
    except (SchedulerConflictError, SchedulerNotFoundError):
        return None


# LLM: 单调样本只用于检测同进程暂停提示；无前样本或单调钟不可读时不推断暂停，执行者事实仍独立核验。
#   样本更新与缺失确认重置同锁，避免并发对账在观察到暂停后仍消费旧确认时间。
# 函数用途: 比较墙钟和单调钟增量，识别可能的系统暂停并重置缺失确认，不据此认定任何执行者已死亡。
def _waiting_pause_observed(current_wall: float) -> bool:
    global _last_waiting_clock_sample

    try:
        current_monotonic = float(time.monotonic())
    except Exception:  # noqa: BLE001 - 提示钟不可用时仅放弃暂停推断，不改变执行者裁决。
        with _WAITING_CLOCK_SAMPLE_LOCK:
            _last_waiting_clock_sample = None
        return False
    with _WAITING_CLOCK_SAMPLE_LOCK:
        previous = _last_waiting_clock_sample
        _last_waiting_clock_sample = (current_wall, current_monotonic)
        if previous is None:
            return False
        wall_elapsed = current_wall - previous[0]
        monotonic_elapsed = current_monotonic - previous[1]
        paused = (
            monotonic_elapsed >= 0
            and wall_elapsed - monotonic_elapsed > _WAITING_PAUSE_DETECTION_THRESHOLD_SECONDS
        )
        if paused:
            _absent_since.clear()
        return paused


# LLM: 执行车道只由精确 TaskLink 的结构化 cancellation_scope 决定；坏链、读错和未知范围均不可证明无执行者。
# 函数用途: 读取任务实际使用的共享或 detached claim 车道；读取失败返回 None 表示不可核验。
def _task_claim_scope(service: SchedulerService, thread_id: str, task_id: str) -> str | None:
    task_store = getattr(getattr(service, "conversation_store", None), "tasks", None)
    loader = getattr(task_store, "load_report", None)
    if not thread_id or not task_id or not callable(loader):
        return None
    try:
        link, load_error = loader(task_id)
    except Exception:  # noqa: BLE001 - 无法读取 lane 权威时必须继续等待。
        return None
    if (
        load_error is not None
        or link is None
        or str(getattr(link, "thread_id", "") or "").strip() != thread_id
        or str(getattr(link, "task_id", "") or "").strip() != task_id
    ):
        return None
    raw_scope = getattr(link, "cancellation_scope", None)
    if raw_scope is None:
        return None
    scope = str(raw_scope).strip().lower()
    if scope == "foreground":
        return ""
    if scope != "detached":
        return None
    try:
        from ..conversation.run_claim import detached_task_claim_scope_id

        return detached_task_claim_scope_id(thread_id, task_id) or None
    except Exception:  # noqa: BLE001 - lane key 无法构造时不能猜回共享车道。
        return None


# LLM: 先核对 ClaimStore 返回记录的 task/thread/scope/claim_id；身份不完整时无论 status 如何都继续等待。
#   只有精确匹配的 running claim 且 process_identity_is_live 明确返回 False 才视为执行者死亡；None、异常和缺字段均未知。
# 函数用途: 复核共享或 detached claim 的完整身份与执行者，不把 lease 到期或无关任务状态当作死亡证明。
def _claim_may_still_execute(
    claim: dict[str, object], thread_id: str, task_id: str, claim_scope_id: str,
) -> bool:
    if str(claim.get("thread_id") or "").strip() != thread_id:
        return True
    expected_scope = claim_scope_id or thread_id
    recorded_scope = str(claim.get("claim_scope_id") or "").strip()
    if recorded_scope != expected_scope:
        return True
    if not str(claim.get("claim_id") or "").strip():
        return True
    claim_task_id = str(claim.get("task_id") or "").strip()
    if not claim_task_id:
        return True
    if claim_task_id != task_id:
        return bool(claim_scope_id)
    status = str(claim.get("status") or "").strip().lower()
    if status in {"finished", "failed", "cancelled"}:
        return False
    if status != "running":
        return True
    try:
        from ..gateway_parts.daemon_metadata import process_identity_is_live

        return process_identity_is_live(claim.get("owner_process")) is not False
    except Exception:  # noqa: BLE001 - 身份核验异常必须按未知执行者处理。
        return True


# LLM: ClaimStore 是原始持久执行权；只检查当前 TaskLink 对应的 lane，不把同 thread 的其它 task claim 当作本 run。
# 函数用途: 确认这个 waiting 任务有无存活或不可核验的当前执行者，读取错误一律按仍可能运行处理。
def _task_execution_claim_live_or_unknown(
    service: SchedulerService, run: dict[str, object], *, task_missing: bool = False,
) -> bool:
    thread_id = str(run.get("thread_id") or "").strip()
    task_id = str(run.get("run_id") or "").strip()
    if task_missing:
        from ..conversation.run_claim import detached_task_claim_scope_id

        detached_scope = detached_task_claim_scope_id(thread_id, task_id)
        if not detached_scope:
            return True
        # 原任务记录明确缺失时复核两种车道，避免用缺失记录猜取消范围。
        scopes = ("", detached_scope)
    else:
        claim_scope_id = _task_claim_scope(service, thread_id, task_id)
        if claim_scope_id is None:
            return True
        scopes = (claim_scope_id,)
    claims = getattr(getattr(service, "conversation_store", None), "claims", None)
    loader = getattr(claims, "load_report", None)
    if not callable(loader):
        return True
    for scope in scopes:
        try:
            claim, load_error = loader(thread_id, claim_scope_id=scope)
        except Exception:  # noqa: BLE001 - claim 读取失败不能授权 stale 收口。
            return True
        if load_error is not None or not isinstance(claim, dict):
            return True
        if claim and _claim_may_still_execute(claim, thread_id, task_id, scope):
            return True
    return False


# LLM: TaskLink completed 只说明模型工作结束，不代表后台交付已提交；复用原 claim 和 FollowUpQuery 的 pending_wakes
#   事实。原 wake 仅在交付确认后 handled，因此冻结重投期间也不能结束 run 或推进 checkpoint；未知保持 waiting。
#   task_missing：任务记录缺失或读不出（看门狗按 RuntimeDB 终态修复）时两种车道的执行权都核。
# 函数用途: 在等待任务成功收口前，检查是否还有执行者或待确认的生命周期通知，不读取回复正文。
def waiting_completion_pending(service: SchedulerService, run: dict[str, object], *, now: float | None,
                               task_missing: bool = False) -> bool:
    from ..conversation.task_follow_up import FOLLOW_UP_PENDING_WAKES

    if _task_execution_claim_live_or_unknown(service, run, task_missing=task_missing):
        return True
    facts = _follow_up(service, run, (), now=now)
    return (facts is None or FOLLOW_UP_PENDING_WAKES in facts.present
            or any(item == FOLLOW_UP_PENDING_WAKES for item, _code in facts.unreadable))


# LLM: 只在已过宽限期时调用，unreadable_periods = 连续"只剩读不出"的时长 / 宽限期（宽限期由配置推出，门槛和
#   6 倍用的是同一个值）。还有会自己消失的后续工作或判定不可用（None）→ 空串（继续等）；GRACE_BOUND_FACTS 已过宽限期，
#   不再计入；确认没有 → WAITING_WITHOUT_FOLLOW_UP；只剩读不出 → 满 6 个宽限期才给 FOLLOW_UP_UNREADABLE，否则继续等。
# 函数用途: 按后续工作事实和"只剩读不出"已持续的宽限期数选出存量 waiting 的结算码。
def _stale_settlement_code(facts: FollowUpFacts | None, unreadable_periods: float) -> str:
    if facts is None or _has_lasting_follow_up(facts):
        return ""
    if not facts.unreadable:
        return SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP
    return SCHEDULED_TASK_FOLLOW_UP_UNREADABLE if unreadable_periods >= _FOLLOW_UP_UNREADABLE_DEADLINE_FACTOR else ""


# LLM: 会自己消失（有机制推进）的事实才算"持续的后续工作"；GRACE_BOUND_FACTS 不算。
# 函数用途: 判断事实里有没有会自己推进的后续工作。
def _has_lasting_follow_up(facts: FollowUpFacts) -> bool:
    from ..conversation.task_follow_up import GRACE_BOUND_FACTS

    return any(item not in GRACE_BOUND_FACTS for item in facts.present)


# LLM: 只管 WAITING_WITHOUT_FOLLOW_UP：第一次看到只记时间、返回 False；至少隔 _STALE_CHECK_INTERVAL_SECONDS 再次看到
#   才返回 True。其它结算码（包括继续等的空串）清掉记录并放行，读不出的限期另有 _unreadable_since 计时。副作用：改记录表。
# 函数用途: 对"没有后续工作"做两次确认，避免对账恰好落在发布间隙里把健康任务结算掉。
def _absence_confirmed(run_id: str, code: str, now: float) -> bool:
    if code != SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP:
        _absent_since.pop(run_id, None)
        return True
    if run_id not in _absent_since and len(_absent_since) >= _THROTTLE_TRACK_LIMIT_COUNT:
        # sorted 在 C 层一次性取完快照，并发插入不会让遍历出错。
        for key, _at in sorted(_absent_since.items(), key=lambda item: item[1])[:_THROTTLE_TRACK_LIMIT_COUNT // 2]:
            _absent_since.pop(key, None)
    return now - _absent_since.setdefault(run_id, now) >= _STALE_CHECK_INTERVAL_SECONDS


# LLM: 未注入判定策略时按下限；只读 service.follow_up.grace_seconds。
# 函数用途: 读取这次收口使用的存量 waiting 宽限期。
def _grace(service: SchedulerService) -> float:
    policy = getattr(service, "follow_up", None)
    return float(policy.grace_seconds) if policy is not None else _WAITING_GRACE_FLOOR_SECONDS


# LLM: 只转发给 service.follow_up.facts（组合根注入的 task_follow_up 查询）；未注入时返回 None，调用方一律保持等待
#   （这是装配缺陷，不是读取失败，不走"读不出来"的限期结算）。有读不出的项目时打节流的结构化告警。
# 函数用途: 读取一次定时执行对应会话任务的后续工作事实。
def _follow_up(
    service: SchedulerService, run: dict[str, object], ignore_wake_ids: Iterable[str], *, now: float | None,
) -> FollowUpFacts | None:
    from ..conversation.task_follow_up import FollowUpQuery

    policy = getattr(service, "follow_up", None)
    if policy is None:
        return None
    current = float(time.time() if now is None else now)
    facts = policy.facts(FollowUpQuery(str(run["thread_id"]), str(run["run_id"]), tuple(ignore_wake_ids), current))
    _track_unreadable(str(run["run_id"]), facts, current)
    return facts


# LLM: 只剩读不出（没有会自己推进的事实）时记下首次观察时间并打节流告警；有这类事实或读全时清掉首次时间。
#   表超过 _THROTTLE_TRACK_LIMIT_COUNT 条时丢掉最早的一半（进程内状态，丢掉只会让计时从头开始，不会误结算）。
# 函数用途: 维护"只剩读不出"的首次观察时间，并在读不出时打告警。
def _track_unreadable(run_id: str, facts: FollowUpFacts, now: float) -> None:
    if facts.unreadable:
        _warn_unreadable(run_id, facts, now)
    if not facts.unreadable or _has_lasting_follow_up(facts):
        _unreadable_since.pop(run_id, None)
        return
    if run_id not in _unreadable_since and len(_unreadable_since) >= _THROTTLE_TRACK_LIMIT_COUNT:
        # sorted 在 C 层一次性取完快照，并发插入不会让遍历出错。
        for key, _at in sorted(_unreadable_since.items(), key=lambda item: item[1])[:_THROTTLE_TRACK_LIMIT_COUNT // 2]:
            _unreadable_since.pop(key, None)
    _unreadable_since.setdefault(run_id, now)


# LLM: 进程内节流：同一 run 距上次记录不足 interval 返回 True（本次跳过）；否则记下本次时间返回 False。
#   表超过 _THROTTLE_TRACK_LIMIT_COUNT 条时清掉已过窗口的条目。副作用：改节流表。
# 函数用途: 按 run 节流一类动作（告警、存量判定）。
def _throttled(table: dict[str, float], run_id: str, now: float, interval: float) -> bool:
    last = table.get(run_id)
    if last is not None and now - last < interval:
        return True
    if len(table) >= _THROTTLE_TRACK_LIMIT_COUNT:
        # 先拍快照再遍历：Gateway 跨 owner 并发时别的线程可能同时插入，直接遍历共享 dict 会抛 RuntimeError。
        for key in [key for key, at in list(table.items()) if now - at >= interval]:
            table.pop(key, None)
    table[run_id] = now
    return False


# LLM: 同一个 run 每 _UNREADABLE_WARNING_INTERVAL_SECONDS 最多一条；告警只带 run_id、读不出的项目与错误码、
#   已确认存在的事实码，不带路径或正文。节流表是进程内的，超过上限时清掉过期条目。副作用：写日志、改节流表。
# 函数用途: 记录一次"后续工作事实读不出来"的结构化告警，避免对账每拍刷屏。
def _warn_unreadable(run_id: str, facts: FollowUpFacts, now: float) -> None:
    if _throttled(_unreadable_warned_at, run_id, now, _UNREADABLE_WARNING_INTERVAL_SECONDS):
        return
    logger.warning("scheduled task follow-up facts are unreadable", extra={
        "event": "scheduler_follow_up_unreadable", "run_id": run_id,
        "unreadable": [{"item": item, "error_code": code} for item, code in facts.unreadable],
        "present": list(facts.present)})


# LLM: 只在任务仍为 active 时 CAS 成 blocked（blocked 可由用户恢复，不属于不可复活终态）；成功后给该会话排一条
#   来源为 scheduler:<job_id> 的宿主提示（同一 job 只保留最新一条，不刷屏）。提示写不进去时 queue_host_notice 返回 False，不影响结算。
# 函数用途: 把没做完又没有后续工作的定时任务标为受阻，并告诉用户需要人工处理；会写任务状态和线程待送达提示。
# LLM: 定时执行抛出非瞬态异常、scheduler 已把这次 run 记成 failed 之后调用。只收这次 run 自己的 TaskLink
#   （task_id == run_id、同线程、仍 active），且后续工作事实读全并确认不存在；CAS active→failed 后按原代理树规则
#   （settle_terminal_task_run：整树终态、无 UNKNOWN）收口 TaskRun。有后续工作、读不出、链接不符或 CAS 失败都保持原状，交给既有对账。
# 函数用途: 让异常结束的定时执行（如公开回执合同拒绝）不在 task_runs 留下永远 created 的执行总账；会写任务状态。
def close_failed_run_task(
    service: SchedulerService, run: dict[str, object], *, runtime_db: object,
    ignore_wake_ids: Iterable[str] = (), now: float | None = None,
) -> bool:
    facts = _follow_up(service, run, ignore_wake_ids, now=now)
    if facts is None or facts.present or facts.unreadable:
        return False
    run_id = str(run["run_id"])
    store = service.conversation_store
    try:
        link, error = store.tasks.load_report(run_id)
        if error is not None or link is None or link.thread_id != run.get("thread_id") or link.status != "active":
            return False
        if store.tasks.update_status(
                {"task_id": run_id, "status": "failed", "expected_status": "active", "now": now}) is None:
            return False
    except Exception:  # noqa: BLE001 - 任务权威读写失败不结算，交给后续对账
        logger.warning("failed scheduled task could not be closed", extra={"run_id": run_id}, exc_info=True)
        return False
    from .execution import close_scheduled_successor_links

    # 派生续接链接只随原根改为 failed；它们的 TaskRun 留给既有对账按原口径收口，这里不为派生号另开收口锁。
    close_scheduled_successor_links(store, run_id=run_id, thread_id=link.thread_id, status="failed", now=now)
    from ..conversation.task_run_closeout import settle_terminal_task_run

    settle_terminal_task_run(runtime_db, store, task_id=run_id)
    return True


def _block_task(service: SchedulerService, run: dict[str, object], code: str, *, now: float | None) -> bool:
    from ..conversation.host_notices import host_notice, queue_host_notice
    from .execution import close_scheduled_successor_links

    run_id = str(run["run_id"])
    store = service.conversation_store
    try:
        blocked = store.tasks.update_status(
            {"task_id": run_id, "status": "blocked", "expected_status": "active", "now": now})
    except Exception:  # noqa: BLE001 - 任务权威读不出时不结算，交给后续对账
        logger.warning("scheduled task could not be blocked", extra={"run_id": run_id}, exc_info=True)
        return False
    if blocked is None:
        return False
    close_scheduled_successor_links(store, run_id=run_id, thread_id=str(run["thread_id"]), status="blocked", now=now)
    job = str(run.get("job_id") or "")
    queue_host_notice(store, str(run["thread_id"]),
                      host_notice(f"scheduler:{job}", code, _SCHEDULER_NOTICE_TEXT[code].format(job=job)))
    return True


__all__ = [
    "SCHEDULED_TASK_FOLLOW_UP_UNREADABLE",
    "SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN",
    "SCHEDULED_TASK_UNFINISHED",
    "SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP",
    "SchedulerFollowUpPolicy",
    "SchedulerRunOutcome",
    "close_active_run",
    "close_failed_run_task",
    "settle_stale_waiting",
    "waiting_grace_seconds",
]


_LOG = logging.getLogger(__name__)


class RoundSupervision:
    def __init__(self, agent):
        self.agent = agent
        self.future = None
        self.last_rows = 0
        self._generation = None
        self._next_at = 0.
        self.provider_ready_at = None

    def observe(self, run):
        from ..conversation.task_resources import observe_round
        from ..io.readonly_sqlite import ProjectionReadUnavailableError

        scope = _task_claim_scope(self.agent.scheduler_service, run['thread_id'], run['run_id'])
        try:
            return observe_round(self.agent, run, scope)
        except ProjectionReadUnavailableError as exc:
            if exc.reason not in ('projection_read_deadline', 'projection_generation_changed'):
                raise
        except sqlite3.OperationalError as exc:
            if not _sqlite_lock_contended(exc):
                raise
        # 瞬时换代、读锁忙或读片耗尽时在工位重新取一次完整快照，再失败就按原窗口延期。
        return observe_round(self.agent, run, scope)

    def tick(self, now, page):
        self.last_rows = 0
        if page.expired():
            return
        if self.future is not None:
            if not self.future.done():
                return
            try:
                self._generation, self._next_at, self.last_rows = self.future.result()
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                _LOG.info('SCHEDULER_ROUND_PAGE_DEFERRED reason=%s', type(exc).__name__)
                self._generation, self._next_at = None, 0.
            finally:
                self.future = None
        repo = self.agent.scheduler_repository
        generation = repo._claim_store_generation()
        # 同拍复用已核实的来源身份，仅用于跳过仍然判空的候选发现。
        page.store_witness = (repo, generation)
        hint = repo._round_check_hint
        if hint and hint[0] == generation and (not hint[1] or hint[1] > now):
            return
        if generation == self._generation and (not self._next_at or self._next_at > now):
            return
        from ..conversation.runtime import submit_round_maintenance
        limit = min(page.limit, watchdog.CHECK_PAGE_COUNT)
        from ..conversation.background_delivery import (
            bound_delivery_channels,
            resolve_delivery_channels,
        )

        channels = resolve_delivery_channels(self.agent)
        def scan():
            with bound_delivery_channels(self.agent, channels):
                return self._scan_page(generation, limit, now)
        self.future = submit_round_maintenance(lambda: Context().run(scan))
        # 普通调度阶段在下一片续跑，避免与本页查证、提交争抢同代账本。
        page.yield_after = self.future is not None

    def _scan_page(self, generation, limit, now):
        from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS
        from .repository import _CLAIM_CLOCK_PROJECTION_PREFIX

        repo = self.agent.scheduler_repository
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
        page = repo._claim_clock.round_check_page(f'{_CLAIM_CLOCK_PROJECTION_PREFIX}{generation}', limit, deadline, now=now)
        if page is None:
            store = repo._store_snapshot(readonly=True, include_clock=False)
            entries = watchdog.due_entries(store, compute_next_run)
            runs = [row for row in entries if row[1] == 'run' and row[0] <= now]
            checks, more = (runs or entries)[:limit], len(runs) > limit
        else:
            checks, more = page
        keys = [(kind, key) for at, kind, key in checks if at <= now]
        if keys:
            changed = self._work(keys, now)
            if changed and not more:
                self._flush(now)
            return generation, now, len(checks) + int(more)
        return generation, checks[0][0] if checks else 0., len(checks)

    def _work(self, keys, now):
        repo = self.agent.scheduler_repository
        from ..conversation.store_wake_publication import (
            WakeRootCoveragePending,
            advance_root_wake_index_report,
            wake_responsibility_source_path,
        )
        # 同页先核实到期的执行身份，再决定是否放行补跑或聚合通知。
        changed = False
        wake_index = wake_error = None
        for kind, key in keys:
            try:
                if kind == 'batch':
                    changed |= bool(repo.close_stall_batch(now))
                elif kind == 'attention':
                    changed = True
                elif kind == 'change_notice':
                    # 暂停或休眠的 owner 也会从原到期索引唤起，仍经同一宿主提醒路由投递。
                    from .dispatch import _AttentionWake
                    _AttentionWake(key).publish(self.agent.scheduler_service)
                else:
                    run = repo.get_active_run(key, include_clock=False)
                    if run and watchdog.budget_expired(run, now):
                        changed |= bool(self._check(run, now))
                    elif run and run.get('status') == 'queued':
                        repo.observe_queued_pickup(key, now)
                    elif run and run.get('status') in ('claimed', 'waiting') and repair_unsettled_round(
                            self.agent, run, now=now):
                        changed = True
                    elif run and run.get('status') in ('running', 'waiting'):
                        if not run.get('cancel_requested_at'):
                            if wake_index is None and wake_error is None:
                                storage = self.agent.conversation_store.storage
                                try:
                                    wake_index = advance_root_wake_index_report(storage, watchdog.EVIDENCE_LIMIT_COUNT)
                                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                                    wake_error = exc
                                    _LOG.info('SCHEDULER_OWNER_WAKE_COVERAGE_DEFERRED reason=%s', exc)
                                    if isinstance(exc, OSError) and exc.errno == errno.EIO:
                                        self._notice_unattributed_wake(
                                            exc.filename or wake_responsibility_source_path(storage)
                                        )
                                else:
                                    if wake_index.can_observe_roots and (unattributed := wake_index.unattributed_fault()):
                                        self._notice_unattributed_wake(unattributed.path)
                            watch = run.get('watchdog') or {}
                            if wake_error is not None:
                                # 整个唤醒根都读不了时，没有哪一轮能证明已收口：照原合同计数，满 ESCALATION_COUNT
                                # 交本人决定（停掉重跑），不能让本户所有轮次无声地一直等。单条原件故障走上面的归属/通知。
                                changed |= bool(self._defer_wake(run, now, wake_error))
                                continue
                            if not wake_index.can_observe_roots:
                                if watch.get('state') not in ('unknown', 'awaiting_decision'):
                                    repo.update_round_check(run, watchdog.defer_read(watch, now,
                                                           WakeRootCoveragePending('wake recovery in progress')))
                                continue
                        changed |= bool(self._check(run, now))
            except (SchedulerNotFoundError, SchedulerConflictError):
                continue
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                if (kind == 'run' and (current := repo.get_active_run(key, include_clock=False))
                        and current.get('status') in ('running', 'waiting')):
                    watch = current.get('watchdog') or {}
                    repo.update_round_check(current, watchdog.defer_read(watch, now, exc))
                _LOG.info('SCHEDULER_ROUND_CHECK_DEFERRED kind=%s reason=%s', kind, type(exc).__name__)

        return changed

    def _notice_unattributed_wake(self, source):
        from ..conversation.background_delivery import deliver_owner_wake_unverified

        status = deliver_owner_wake_unverified(self.agent, source)
        if status != 'sent':
            _LOG.info('SCHEDULER_OWNER_WAKE_NOTICE_DEFERRED status=%s', status)

    def _defer_wake(self, run, now, error):
        watch = run.get('watchdog') or {}
        next_watch = watchdog.defer_read(watch, now, error)
        failures = min(watchdog.ESCALATION_COUNT, int(watch.get('wake_read_failures', 0)) + 1)
        next_watch['wake_read_failures'] = failures
        if failures == watchdog.ESCALATION_COUNT:
            next_watch.update(state='awaiting_decision', wake_decision=watch.get('wake_decision') or now)
        return self.agent.scheduler_repository.update_round_check(run, next_watch)

    def _flush(self, now):
        from ..conversation.background_delivery import attention_routes, flush_attention
        from .monitor_attention import (
            STALL_DECISIONS,
            record_notice_results,
            route_notice_pending,
            route_notice_retry_at,
        )
        from .monitor_state import shared_stall_quorum

        repo = self.agent.scheduler_repository
        store = repo._store_snapshot(readonly=True, include_clock=False)
        groups, due_routes = {}, set()
        batch = store.get('stall_batch') or {}
        previous = store.get('shared_stalls') or {}
        shared_pending = (previous.get('count', 0) >= watchdog.ESCALATION_COUNT - 1 and batch
                          and not shared_stall_quorum(batch))
        if shared_pending:
            cohort = set(previous['jobs'])
            checking = {r.get('job_id') for r in store['runs'].values() if isinstance(r, Mapping)
                        and r.get('job_id') in cohort and r.get('status') in ('running', 'waiting')
                        and (r.get('watchdog') or {}).get('state') in ('unknown', 'observing')
                        and (r.get('watchdog') or {}).get('deferred_check_at', now + 1) <= now}
            shared_pending = len(set(batch['jobs']) | checking) >= watchdog.SHARED_MIN_COUNT
        for key in store.get('health_due', {}):
            job = store['jobs'].get(key) or {}
            rows = [r for r in (job.get('attention') or {}).get('notices', ()) if r['status'] == 'pending']
            if job.get('status') == 'deleted' or not rows:
                continue
            decisions = [r for r in rows if r['event'] in STALL_DECISIONS and not (
                r['event'] == 'stall_escalation' and shared_pending and key in previous['jobs'] and key in batch['jobs'])]
            if decisions:
                try:
                    routes = attention_routes(self.agent, job, decision=True)
                except OSError:
                    due = {r['notice_id']: 'deferred' for r in decisions if max(r['created_at'], r.get('retry_at', 0)) <= now}
                    if due:
                        repo.update_job_attention(key, lambda current: record_notice_results(current, due, now=now),
                                                  expected_version=job['version'], now=now)
                    continue
                # 原目标失效后可能只剩已经送达的主会话。没有新批次时也要按原版本核销旧欠账。
                if routes and all(routes.values()):
                    completed = {r['notice_id']: 'sent' for r in decisions if all(
                        (r.get('route_receipts', {}).get(route) or {}).get('status') == 'sent' for route in routes)}
                    if completed:
                        repo.update_job_attention(key, lambda current: record_notice_results(current, completed, now=now),
                                                  expected_version=job['version'], now=now)
                for destination in routes:
                    outstanding = [r for r in decisions if route_notice_pending(r, destination)]
                    if outstanding:
                        groups.setdefault(destination, {})[key] = [r['notice_id'] for r in outstanding]
                        if any(max(r['created_at'], route_notice_retry_at(r, destination)) <= now for r in outstanding):
                            due_routes.add(destination)
        for route, members in groups.items():
            if route in due_routes:
                frozen = repo.freeze_owner_notice(route, members, now)
                if frozen:
                    flush_attention(self.agent, frozen['job_id'], now=now, escalation=frozen)

    def _check(self, run, now):
        agent = self.agent
        repo = agent.scheduler_repository
        if run.get('cancel_requested_at'):
            if run.get('cancel_initiated_by') == 'system':
                return self._finish(run, now)
            return
        job = repo.get_job(run['job_id'], include_deleted=True)
        if watchdog.check_at(run, job, compute_next_run) > now:
            return
        watch = dict(run.get('watchdog') or watchdog.start_watch(job, run, run.get('started_at') or run['waiting_since'], compute_next_run))
        next_watch = {**watch, 'check_at': now + watchdog.STALL_WINDOW_SECONDS}
        next_watch.pop('reason_code', None)
        next_watch.pop('deferred_check_at', None)
        next_watch.pop('wake_read_failures', None)
        from ..conversation.store_wake_publication import (
            WakeIndexRepairRequired,
            WakeRootCoveragePending,
            WakeRootSourceUnavailable,
            advance_root_wake_index,
        )
        from ..conversation.task_resources import (
            decision,
            round_claim_guard,
            round_claim_identity,
        )
        try:
            expired = watchdog.budget_expired(run, now)
            if not expired:
                facts = self.observe(run)
                provider_until = max(watch.get('provider_until', 0), self.provider_ready_at(run['thread_id'])
                                     if self.provider_ready_at is not None else 0)
                state = 'waiting' if provider_until > now else decision(run, facts, now)
                if provider_until > now:
                    next_watch.update(provider_until=provider_until, check_at=provider_until)
                next_watch.update(cursor=list(facts.cursor), stream=list(facts.stream), claim_id=facts.claim_id, state=state)
                if state != 'stalled':
                    repo.update_round_check(run, next_watch)
                    return
            task_id, thread = run['run_id'], run['thread_id']
            store = agent.conversation_store
            from ..conversation.store_wake_publication import _task_index_guard
            scope = _task_claim_scope(agent.scheduler_service, thread, task_id)
            with (agent.subagents.creation_guard(blocking=False), round_claim_guard(agent, run, scope),
                  store.goals.transition_guard(thread), _task_index_guard(store.storage, exclusive=True, blocking=False),
                  store.tasks.transition_guard(task_id, blocking=False)):
                if expired:
                    # 仅复核本轮身份，不再由旧的进度观察窗口延后截止。
                    task, claim_id = round_claim_identity(agent, run, scope)
                    next_watch.update(state='budget_exhausted', claim_id=claim_id,
                                      effects_possible=bool(run.get('active_effects') or run.get('effect_receipts')))
                else:
                    fresh = self.observe(run)
                    if fresh != facts or self.provider_ready_at is not None and self.provider_ready_at(thread) > now:
                        repo.update_round_check(run, {**watch, 'state': 'changed', 'check_at': next_watch['check_at']})
                        return
                    next_watch.update(effects_possible=fresh.effects)
                next_watch.update(check_at=now, original_claim_id=run.get('claim_id') or '')
                marked = repo.update_round_check(run, next_watch, cancel_at=now)
                if marked is None:
                    return
                # 模型可能已写 completed，但还没结清本轮；只按门内刚读出的精确状态撤销。
                expected = task.status if expired and task.status in ('completed', 'done') else 'active'
                store.tasks.update_status({'task_id': task_id, 'status': 'cancelled',
                                           'expected_status': expected, 'now': now})
            return self._finish(marked, now)
        except WakeRootSourceUnavailable as exc:
            if exc.attributed:
                return self._defer_wake(run, now, exc)
            repo.update_round_check(run, watchdog.defer_read(watch, now, exc))
        except WakeRootCoveragePending as exc:
            repo.update_round_check(run, watchdog.defer_read(watch, now, exc))
        except WakeIndexRepairRequired as exc:
            error = exc
            try:
                advance_root_wake_index(agent.conversation_store.storage, watchdog.EVIDENCE_LIMIT_COUNT, rebuild=True)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as repair_error:
                _LOG.info('SCHEDULER_OWNER_WAKE_COVERAGE_DEFERRED reason=%s', repair_error)
                error = repair_error
            repo.update_round_check(run, watchdog.defer_read(watch, now, error))
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            # 读不全只推迟到下一窗口。保存旧观察游标，不能从异常推断零副作用。
            _LOG.info('SCHEDULER_ROUND_CHECK_DEFERRED run=%s reason=%s', run['run_id'], type(exc).__name__)
            repo.update_round_check(run, watchdog.defer_read(watch, now, exc))

    def _finish(self, run, now, *, stop=None):
        repo = self.agent.scheduler_repository
        try:
            finished = self._settle_stopped(run, now, stop=stop)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            _LOG.info('SCHEDULER_ROUND_STOP_DEFERRED run=%s reason=%s', run['run_id'], type(exc).__name__)
            finished = False
        if not finished:
            current = repo.get_active_run(run['run_id'], include_clock=False)
            if current and current.get('cancel_initiated_by') == 'system':
                retry = (watchdog.RUN_CLEANUP_GRACE_SECONDS if current.get('cancel_reason') == watchdog.RUN_BUDGET_CODE
                         else watchdog.STALL_WINDOW_SECONDS)
                repo.update_round_check(current, {**current['watchdog'], 'check_at': now + retry})
        return finished

    def _settle_stopped(self, run, now, *, stop=None):
        agent = self.agent
        repo = agent.scheduler_repository
        service = agent.scheduler_service
        watch = run['watchdog']
        # 恢复只关闭已经隔离的原轮；不以一次未确认的退出回执阻塞后续周期。
        if stop is None:
            stop = service.cancellation_handler(run)
        if not isinstance(stop, dict) or stop.get('error_code'):
            return
        current = repo.get_active_run(run['run_id'], include_clock=False)
        if not current or current.get('cancel_initiated_by') != 'system':
            return
        # 撤权后再核验最后一个工具开始的事实，覆盖探测与停止之间的窗口。
        from ..conversation.task_resources import (
            round_process_facts,
            round_runtime_facts,
            target_effects_possible,
        )
        from ..io.readonly_sqlite import ProjectionReadUnavailableError
        effects = (watch['effects_possible'] or target_effects_possible(current)
                   or current.get('delivery_status') in ('sent', 'pending'))
        budget = current.get('cancel_reason') == watchdog.RUN_BUDGET_CODE
        reason = watchdog.RUN_BUDGET_CODE if budget else watchdog.STALL_CODE
        if budget and not current.get('cancel_cleanup_confirmed'):
            effects = True
        delivery_status = current.get('delivery_status') or ''
        delivery_reason = current.get('delivery_reason') or ''
        parts = []
        if budget:
            from ..conversation.background_delivery import cached_owner_delivery
            from .alert_delivery import budget_delivery_sent

            # claim_wake 可在原执行写回 response/status 前即触发时限。只用已验证的同轮冻结内容补空。
            wake = service.pending_run_wake(current)
            cached = cached_owner_delivery(wake) if wake else None
            if delivery_status != 'sent' and budget_delivery_sent(repo, current, cached):
                delivery_status, delivery_reason = 'sent', 'canonical_pending'
                effects = True
            elif delivery_status == 'pending' or (not delivery_status and cached):
                delivery_status, delivery_reason = 'suppressed', reason
            response = current.get('response') or (cached or {}).get('content')
            if isinstance(response, str) and response:
                parts.append(response)
        if budget or not effects:
            try:
                children = agent.subagent_runs_for_request(run['run_id'], limit=watchdog.EVIDENCE_LIMIT_COUNT + 1)
                if budget:
                    parts.extend(f"{child.id}：{child.result[:4000]}" for child in children[:watchdog.EVIDENCE_LIMIT_COUNT]
                                 if child.status == 'DONE' and child.result)
                if len(children) > watchdog.EVIDENCE_LIMIT_COUNT:
                    if not budget:
                        return
                    effects = True
                if not effects:
                    try:
                        _, _, effects, _, _ = round_runtime_facts(agent, current, children)
                    except ProjectionReadUnavailableError as exc:
                        # 与停滞观察一样，撤权后只重读一次瞬时失效的证据。不能重新调用停止出口，
                        # 也不能沿用第一次的子执行集合，或把换代后的另一轮当成当前轮。
                        identity = (*_CANCEL_CLEANUP_IDENTITY, 'rule_id', 'definition_generation', 'watchdog')
                        if (not exc.retryable or exc.reason not in ('projection_read_deadline', 'projection_generation_changed')
                                or current.get('cancel_reason') != watchdog.STALL_CODE or not current.get('cancel_requested_at')
                                or watch.get('manual_cancelled_at') or any(run.get(k) != current.get(k) for k in identity)
                                or repo.get_active_run(run['run_id'], include_clock=False) != current):
                            raise
                        children = agent.subagent_runs_for_request(run['run_id'], limit=watchdog.EVIDENCE_LIMIT_COUNT + 1)
                        if len(children) > watchdog.EVIDENCE_LIMIT_COUNT:
                            return
                        _, _, effects, _, _ = round_runtime_facts(agent, current, children)
                    if not effects:
                        _, effects, _ = round_process_facts(agent, current, children)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                if not budget:
                    raise
                effects = True
        if budget:
            now = max(now, time.time())
        status, code = ('unknown', watchdog.UNKNOWN_CODE) if effects else ('failed', reason)
        receipt = {'schema': 'scheduler-round-stall.v1', 'settled_by': 'system', 'settled_at': now,
                   'reason_code': reason, 'cleanup_confirmed': bool(current.get('cancel_cleanup_confirmed')),
                   'effects_possible': effects, 'original_claim_id': watch['original_claim_id']}
        repo.finish_waiting_run(run['run_id'], SchedulerRunFinish(status=status, error_code=code,
            error_message='本轮已到执行时限，未完成部分已请求停止。' if budget else '本轮执行停滞，已由调度器结束本轮。',
            response=('部分结果：\n' + '\n'.join(parts)) if parts else '',
            delivery_status=delivery_status, delivery_reason=delivery_reason,
            transcript_delivered=current.get('transcript_delivered') is True, reexecutable=False, now=now),
            expected_waiting=current, cancel_settlement=receipt)
        return True


# 已过期限、任务记录读不出且无终态事实、也没有执行者时给本人的一句话（经原监控提醒路径送达）。
_TIMED_OUT_MESSAGE = "这一轮超过应结束时间仍没有结果，也没有在运行的执行者，系统已按超时结束这一轮"
# 任务记录读不出、一轮占满一天上限时的一句话：结清这一轮，不停止仍在运行的子任务或后台命令。
_CAPPED_MESSAGE = "这一轮已超过一天上限，任务记录读不出，系统已按超时结束这一轮；仍在运行的子任务或后台命令没有被停止"


# LLM: 看门狗在维护工位（不受调度拍 75 ms 分片限制，也不是定时任务）修复迟迟不能收口的轮次，只凭已提交事实：
#   TaskLink 终态 → 走原对账（done 先等执行者和最终回执，见 waiting_completion_pending）；TaskLink 仍 active 的由原看门狗
#   按进展观察（停滞即停止并结清），这里不插手；TaskLink 缺失/读不出/身份不符时看 RuntimeDB 执行总账：全部关闭 → 过修复
#   期限按原映射结清（done 同样先等回执），读错误只推迟到下次复核；无终态事实、过修复期限且没有执行者（会话执行权、任何
#   纪元的子代理、后台命令）也没有待审批 → 记 failed（SCHEDULED_TASK_TIMEOUT），原监控提醒路径告诉本人一次。
#   一轮最多占一天（watchdog.HARD_CAP_SECONDS）：到上限不再等执行者或回执，按已提交终态或超时结清，不停止仍在跑的工作；
#   等本人审批不受此限。领取后一直没开工（租约仍在续）且没有会话执行权 → 开工期限后三十分钟交回重派一次；重派后仍没开工
#   → 在原领取上按开工超时如实结清（failed、不可重做、取消原任务、提醒本人一次）。租约已到期的由派发对账立即交回。
# 函数用途: 看门狗复核到期的 waiting/claimed 轮次，修复后返回 True。
def repair_unsettled_round(agent, run, *, now) -> bool:
    from ..conversation.background_delivery import flush_attention

    service = agent.scheduler_service
    if run.get('cancel_requested_at'):
        return False
    job = agent.scheduler_repository.get_job(run['job_id'], include_deleted=True)
    overdue = now >= watchdog.round_deadline(run, job, compute_next_run) + watchdog.UNSETTLED_REPAIR_SECONDS
    if run['status'] == 'claimed':
        repaired = overdue and not run.get('started_at') and _redispatch_or_fail_unstarted(service, run, now=now)
    else:
        repaired = _repair_waiting(agent, run, now=now, overdue=overdue)
    if repaired:
        # 与后台收口同一出口：本轮产生的监控提醒在事务外经原路由发出。
        flush_attention(agent, str(run['job_id']), now=now)
    return repaired


# 函数用途: 按已提交事实修复一条 waiting 轮次（规则见 repair_unsettled_round），修复后返回 True。
def _repair_waiting(agent, run, *, now, overdue) -> bool:
    service = agent.scheduler_service
    capped = now >= float(run.get('started_at') or run.get('waiting_since') or 0) + watchdog.HARD_CAP_SECONDS
    try:
        link, error = agent.conversation_store.tasks.load_report(str(run['run_id']))
    except Exception:  # noqa: BLE001 - 读不出的任务记录改看 RuntimeDB 已提交的执行总账
        link, error = None, 'unreadable'
    if error is None and link is not None and (link.thread_id, link.task_id) == (run['thread_id'], run['run_id']):
        task_status = str(getattr(link, 'status', '') or '').strip().lower()
        if task_status == 'active':
            return False
        # 映射外的状态在两个出口都不结清。
        settled = (service.settle_waiting_from_task(run, task_status, now=now) if capped
                   else service.reconcile_waiting_run(str(run['run_id']), now=now))
    else:
        try:
            task_status = _closed_runtime_status(agent, run)
        except (OSError, sqlite3.Error):
            # 一次读错误不是"没有终态"：交原延期处理下次重读；到一天上限仍读不出才按没有终态事实处理。
            if not capped:
                raise
            task_status = None
        if task_status is None:
            return overdue and _settle_timed_out(agent, run, now=now, capped=capped)
        if not overdue or (task_status == 'done' and not capped
                           and waiting_completion_pending(service, run, now=now, task_missing=True)):
            return False
        settled = service.settle_waiting_from_task(run, task_status, now=now)
    if settled is not None:
        _log_repair('settle_at_cap' if capped else 'settle_from_facts', run, task_status)
    return settled is not None


# 函数用途: TaskLink 缺失或读不出时，RuntimeDB 中本轮执行总账已全部关闭则返回最后一条的终态，否则 None；读错误原样抛出。
def _closed_runtime_status(agent, run) -> str | None:
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES

    runtime = getattr(getattr(agent, 'subagents', None), 'runtime_db', None)
    rows = runtime.task_runs_for_task(str(run['run_id'])) if runtime is not None else []
    if rows and all(float(row['closed_at'] or 0) > 0 for row in rows):
        status = str(rows[-1]['status'] or '')
        return status if status in AGENT_RUN_TERMINAL_STATUSES else None
    return None


# LLM: TaskLink 读不出时血缘选择按损坏纪元（-1）得到空集，后续事实会漏掉活着的子代理；这里按全部纪元数本轮请求树
#   仍活跃的子代理（只会多算，未结提交按活跃计）。子代理索引读不全按仍有处理，不能证明没有执行者。
# 函数用途: 判断本轮请求树是否可能还有未结束的子代理。
def _children_open_or_unknown(agent, run_id) -> bool:
    try:
        persistence = agent.subagents.persistence
        persistence.prepare_run_index_for_read()
        return persistence.run_index.active_counts({run_id}, run_id, None)[1] > 0
    except Exception:  # noqa: BLE001 - 索引读不全不能证明没有子代理
        return True


# 函数用途: TaskLink 缺失或读不出、过修复期限且没有执行者时按超时结清本轮；到一天上限不再等执行者；
#   有执行者、后续事实读不全或待审批时返回 False。
def _settle_timed_out(agent, run, *, now, capped) -> bool:
    from ..conversation.agent_tool_approval import list_pending_agent_tool_approvals_report
    from ..conversation.task_follow_up import FOLLOW_UP_OPEN_SUBAGENTS, FOLLOW_UP_PENDING_PROCESS

    service = agent.scheduler_service
    run_id = str(run['run_id'])
    if not capped:
        # 会话执行权、本轮任何纪元的子代理或后台命令仍未结束都算执行者，交原看门狗观察，不按超时结束。
        if (_task_execution_claim_live_or_unknown(service, run, task_missing=True)
                or _children_open_or_unknown(agent, run_id)):
            return False
        facts = _follow_up(service, run, (), now=now)
        if (facts is None or facts.unreadable
                or {FOLLOW_UP_OPEN_SUBAGENTS, FOLLOW_UP_PENDING_PROCESS} & set(facts.present)):
            return False
    # 等本人审批是正当等待（与看门狗观察同口径），一天上限也不越过。
    approvals, complete = list_pending_agent_tool_approvals_report(
        agent, root_task_id=run_id, deadline=time.monotonic() + watchdog.EVIDENCE_DB_WAIT_SECONDS,
        scan_limit=watchdog.EVIDENCE_LIMIT_COUNT)
    if approvals or not complete:
        return False
    try:
        service.repository.finish_waiting_run(run_id, SchedulerRunFinish(
            status='failed', response=str(run.get('response') or ''),
            delivery_status=str(run.get('delivery_status') or ''),
            delivery_reason=str(run.get('delivery_reason') or ''),
            transcript_delivered=run.get('transcript_delivered') is True, error_code='SCHEDULED_TASK_TIMEOUT',
            error_message=_CAPPED_MESSAGE if capped else _TIMED_OUT_MESSAGE, reexecutable=False, now=now),
            expected_waiting=run)
    except (SchedulerConflictError, SchedulerNotFoundError):
        return False
    if service.task_run_closeout is not None:
        service.task_run_closeout(run_id)
    _log_repair('timeout_at_cap' if capped else 'timeout', run, '')
    return True


def _redispatch_or_fail_unstarted(service: SchedulerService, run, *, now) -> bool:
    from ..conversation.task_resources import start_timeout_finish
    from .execution import close_unstarted_task
    from .repository import _runner_liveness

    # 会话执行权仍在或核不清、领取进程核不清都算有疑：不收回，只隔一个观察窗再看。仍在续租本身不是开工证据。
    released = service.repository.release_unstarted_claim(
        run, now=now, executor_live=(_runner_liveness(run) == "unverifiable"
                                     or _task_execution_claim_live_or_unknown(service, run, task_missing=True)))
    if released is None:
        return False
    if released['status'] == 'queued':
        _log_repair('redispatch', run, '')
        return True
    # 已交回重派过一次仍没开工：在接管的同一条领取上按开工超时如实结清（与 fail_unstarted 同序：先取消原任务链接）。
    close_unstarted_task(service, released, now=now)
    service.repository.finish_run(str(released['run_id']), str(released['claim_id']), start_timeout_finish(now))
    _log_repair('fail_unstarted', run, '')
    return True


def _log_repair(action, run, task_status) -> None:
    _LOG.warning('SCHEDULER_UNSETTLED_ROUND_REPAIRED action=%s run_ref=%s status=%s task_status=%s',
                 action, hashlib.sha256(str(run['run_id']).encode()).hexdigest()[:16], run.get('status'),
                 task_status or '-')


def unsafe_for_absence(agent, run):
    """显式生命周期通知已按原合同核对执行者和后续义务；独立核实工具与进程状态。"""
    from ..conversation.task_resources import (
        round_process_facts,
        round_runtime_facts,
        target_effects_possible,
    )

    try:
        children = list(agent.subagent_runs_for_request(run['run_id'], limit=watchdog.EVIDENCE_LIMIT_COUNT + 1))
        if len(children) > watchdog.EVIDENCE_LIMIT_COUNT:
            return True
        _cursor, _last, effects, _visited, approval = round_runtime_facts(agent, run, children)
        live, process_effects, _growth = round_process_facts(agent, run, children)
        return bool(approval or live or process_effects or effects or target_effects_possible(run))
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return True
