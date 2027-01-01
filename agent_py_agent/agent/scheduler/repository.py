# LLM: 原owner store是唯一任务权威；规范调度写按quota→资产root→store/CAS，pending先恢复；正常冷快照只复用已有读锁。
#   统一先探测可信的有界内容投影，未命中仍完整核验；时间条件每拍重算。
#   实例缓存锁只交换引用与失效代次，文件IO和深复制不持该锁；独立冷读门合并同实例并发未命中。
#   历史去重只查询本批身份，覆盖不足退回规范文件，文件级读取失败阻止写入。
# 模块用途: 持久化监控、运行、逐目标outbox和历史；目标授权在写前核验，回执不改变运行或配置身份。
from __future__ import annotations

"""Owner-scoped durable scheduler job and run repository.

The owner store is the only job authority.  A run reservation snapshots the
prompt/thread/Skill references before any model or tool side effect, matching
the durable pre-admission pattern used by 通道运行时 and 长期助手.

历史账本落盘走 append_private_jsonl_records（pw2）：目录 0700、文件 0600、存量宽权限下次写入收紧。
"""

import errno
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
import weakref
from bisect import bisect_left, insort
from collections import OrderedDict
from collections.abc import Callable, ItemsView, Iterable, Iterator, Mapping, ValuesView
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from heapq import heappop, heappush
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..common import cache_capacity, step_looks
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.cancellation import ToolCancelled
from ..common.heartbeat import process_start_time, start_time_relation
from ..common.json_io import (
    _sync_parent_directory,
    check_io_deadline,
    locked_json_path,
    write_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_private_lock_beneath,
    open_readonly_file_beneath,
    regular_file_exists_beneath,
    stat_regular_file_beneath,
)
from ..common.process_identity import linux_process_exited
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..local_storage.owner_read_index import OwnerReadIndex
from ..local_storage.tool_operations import tool_operation_host_id
from ..runtime_errors import RecoverableRuntimeError, runtime_error_report
from ..user_space.owner_quota import (
    OwnerQuotaAdmission,
    OwnerQuotaChange,
    OwnerQuotaEnforcer,
    OwnerQuotaExceeded,
    OwnerQuotaUnavailable,
)
from ..user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
)
from . import watchdog
from .delivery_policy import normalize_delivery
from .due_index import (
    SchedulerClaimClock,
    SchedulerDueIndex,
    SchedulerDueIndexError,
    _ClaimClockDelta,
    _due_components,
    _DueIncrementalInput,
    _IncrementalDueState,
    _positive_timestamp,
    _queued_due_at,
    _sole_unleased_run,
)
from .event_effects import (
    SchedulerEventEffectOperations,
    _history_file_stamp,
)
from .event_source_repository import SchedulerEventSourceOperations
from .event_sources import sync_event_sources
from .execution_policy import normalize_execution, normalize_execution_target, normalize_precheck
from .history_archive import STORE_PREIMAGE_NAME, capture_store_preimage
from .history_index import (
    SchedulerHistoryIndex,
    SchedulerHistorySourceChanged,
    deferred_history_projections,
    history_source_anchor,
    history_source_extends,
    note_history_change,
)
from .monitor_attention import (
    missing_monitor_model,
    normalize_notice_policy,
    notice_outcomes,
    pause_for_missing_model,
    pause_for_retired_space,
    record_interval_overrun,
    record_missed,
    record_model_choice,
    record_pickup,
    retired_space_monitor,
    retryable_notices,
    update_attention_due,
)
from .monitor_state import (
    _persisted_job,
    adapt_definition_generations,
    close_batch,
    covers_queued_intervals,
    definition_generation,
    persisted_store,
    register_stall,
    restore_persisted_store,
    retired_workflow,
    run_matches_definition,
    sync_definition_generations,
    uses_interval_window,
    with_delivery_extras,
)
from .notification_binding import normalize_notification_binding
from .policy import ADOPTION_TRIGGER, apply_run_policy, normalize_policy
from .postcheck import normalize_postcheck
from .run_preparation import SchedulerRunPreparation, check_model_call_count
from .schedule import (
    RETIRED_WORKFLOW_CODE,
    RETIRED_WORKFLOW_MESSAGE,
    ScheduleValidationError,
    compute_next_run,
    default_misfire_grace_seconds,
    schedule_timestamp,
    validate_schedule,
)
from .store_snapshot import read_atomic_store_bytes

_STORE_SCHEMA = "scheduler_store.v1"
_JOB_SCHEMA = "scheduler_job.v1"
_RUN_SCHEMA = "scheduler_run.v1"
_JOB_STATUSES = frozenset({"active", "paused", "deleted"})
_ACTIVE_RUN_STATUSES = frozenset({"queued", "claimed", "running", "waiting"})
# P0-4(HANDOFF 文档线): unknown = 崩溃执行终态(进程死亡被证实后归类),
# 与 done/failed/cancelled/skipped 并列, 终态不可改写。
_TERMINAL_RUN_STATUSES = frozenset({"done", "failed", "cancelled", "skipped", "unknown"})
# 任务名最多 160 个字符：够长可读又不会让存储行与展示行失控。
_MAX_NAME_CHARS = 160
# 任务提示词最多 32000 字符：覆盖长需求又不至于把整份账本撑大。
_MAX_PROMPT_CHARS = 32_000
# 单个任务最多带 32 个 Skill 引用：引用太多会让认领快照过大，实际任务用不到这么多。
_MAX_SKILL_REFS_COUNT = 32
# 手动派活默认推迟 2 秒再入队：给调用方一个可确认的窗口，避免同一时刻重复派发。
_MANUAL_DISPATCH_DELAY_SECONDS = 2.0
# 旧的派生索引只含开工后的观察时点，升级时也要看见已经在排队的轮次。
_CLAIM_CLOCK_PROJECTION_PREFIX = "reservation-ready:v3:"
# 调度仓库单个状态文件允许缓存的最大字节数。
_STORE_PAYLOAD_CACHE_MAX_BYTES = 4 * 1024 * 1024
# 每个 job 只保留最近若干轮「重投后的最终投递状态」（P1-1），history() 读出时补到 pending 行上。
_DELIVERY_FINAL_MAX_ENTRIES = 32
# 调度仓库状态缓存定期复核磁盘的最小间隔时间。
_STORE_PAYLOAD_CACHE_RECHECK_SECONDS = 60.0

_LOGGER = logging.getLogger(__name__)


# 查询和显式恢复等原资产根锁时共用有界等待。
_ASSET_LOCK_WAIT_SECONDS = 2.0
# owner agent 构造时迁移旧监控别名取调度写锁（quota/资产根/账本）的总等待上限；超时延后交调度拍收敛，不拖住用户请求准入。
_ALIAS_MIGRATION_LOCK_WAIT_SECONDS = 0.5
# 调度拍内历史索引滞后时，在已证明前缀之后最多顺扫 1 MiB 未覆盖尾段（或证明后的纯追加增量）；超过仍报 PENDING。
_TICK_HISTORY_TAIL_MAX_BYTES = 1024 * 1024


# LLM: 60-TUI 实测预约在资产根 LOCK_EX 上排了 41 分钟，后台主循环整段冻结；整拍共用一个单调钟截止点，
#   前置只读快照与写事务的资产根锁都受约束。只有取锁超时（AssetLockBusy）才跳过本拍，其余异常照旧冒泡；
#   超时发生在任何账本写入之前，跳过不丢已提交事实。
# 函数用途: 让调度到期预约在资产根锁繁忙时有界放弃本拍并记录 asset_lock_busy。
def _run_bounded_asset_tick(repo, op_name: str, operation: Callable[[], list[Any]]) -> list[Any]:
    from ..assets import AssetLockBusy, bounded_asset_locks

    if _SCHEDULER_TICK_DEADLINE.get() is not None:
        return operation()
    try:
        with bounded_asset_locks(time.monotonic() + _ASSET_LOCK_WAIT_SECONDS):
            return operation()
    except SchedulerStateError as exc:
        if op_name != "reserve_due_runs" or exc.error_code != "SCHEDULER_ASSET_RECOVERY_REQUIRED":
            raise
        return []
    except AssetLockBusy:
        _LOGGER.warning("asset_lock_busy op=%s root=%s wait_s=%.1f", op_name, repo.root,
                        _ASSET_LOCK_WAIT_SECONDS)
        return []


# LLM: FD代次只描述已打开的事实来源，不是owner授权或写方CAS。
# 函数用途: 生成与历史路径指纹同顺序的五元代次。
def _history_fd_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_mtime_ns, info.st_size, info.st_ino, info.st_dev, info.st_ctime_ns


def _history_read_error(exc):
    report = runtime_error_report(exc, context="scheduler.history.dedupe")
    details = {key: report[key] for key in ("error_type", "line_no", "column") if key in report}
    if getattr(exc, "errno", None) is not None:
        details["errno"] = exc.errno
    return SchedulerStateError("owner scheduler history is unreadable",
        error_code="SCHEDULER_HISTORY_READ_FAILED", details=details)


# LLM: 完整扫描后才能给负结果；可选谓词仅收紧本批匹配，不保存lifetime行或ID。
#      start只由派生索引证明[0,start)已覆盖时传入，且必须是行首；负结果仍只对扫描区间成立。
#      调度拍传 deadline，冷证明核验全部终态，其余拍内读取只解析含本批 run_id 的原文。
#      拍外领取只传 max_bytes，检查全部尾段；超上限或读取中来源变化报 PENDING。两者缺省时走原整段扫描。
# 函数用途: 流式查询历史身份或合法终态，保留坏行诊断与读取失败关闭。
def _history_membership_fallback(
    path: Path, requested: frozenset[str], *, allow_missing: bool,
    accept: Callable[[dict[str, Any]], bool] | None = None, start: int = 0,
    max_bytes: int | None = None, deadline: float | None = None, verify_terminal=None,
) -> frozenset[str]:
    bounded = max_bytes is not None or deadline is not None
    # 规范写者按 JSON 字符串原样写 run_id；两种 ensure_ascii 写法都作为预筛词，预筛只省解析不改变命中。
    tokens = ({json.dumps(rid, ensure_ascii=ascii_only)[1:-1] for rid in requested for ascii_only in (False, True)}
              if deadline is not None and verify_terminal is None else set())
    try:
        try:
            descriptor = open_readonly_file_beneath(path.parent, (path.name,))
        except FileNotFoundError:
            if allow_missing:
                return frozenset()
            raise
        if start:
            os.lseek(descriptor, start, os.SEEK_SET)
        found: set[str] = set()
        with os.fdopen(descriptor, "r", encoding="utf-8", newline=None) as handle:
            before = _history_fd_stamp(os.fstat(handle.fileno()))
            if max_bytes is not None and not 0 <= before[1] - start <= max_bytes:
                raise SchedulerHistoryIndexPending()
            check_io_deadline(deadline)
            lines = handle
            if max_bytes is not None and deadline is None:
                # 拍外只读已验证长度，读取期间再有追加也不会追着增长的 EOF 扫下去。
                tail = handle.buffer.read(before[1] - start)
                if len(tail) != before[1] - start:
                    raise SchedulerHistoryIndexPending()
                lines = io.StringIO(tail.decode("utf-8"), newline=None)
            for line_no, line in enumerate(lines, start=1):
                if bounded and not line_no % 64:
                    check_io_deadline(deadline)
                if not line.strip():
                    continue
                # 从零开始的冷证明没有任何已校验前缀：逐行核验 owner、终态和运行身份。
                if verify_terminal is not None and not line.endswith("\n"):
                    raise SchedulerHistoryIndexPending()
                if tokens and not any(token in line for token in tokens):
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    if verify_terminal is not None:
                        raise SchedulerHistoryIndexPending() from exc
                    _LOGGER.warning("scheduler history dedupe skipped malformed row", extra={
                        "event": "scheduler_history_dedupe_row_skipped", "line_no": line_no,
                        "error_type": type(exc).__name__,
                    })
                    continue
                if verify_terminal is not None and verify_terminal(row, terminal=True)[0] is None:
                    raise SchedulerHistoryIndexPending()
                if not isinstance(row, dict):
                    _LOGGER.warning("scheduler history dedupe skipped non-object row", extra={
                        "event": "scheduler_history_dedupe_row_skipped", "line_no": line_no,
                        "error_type": "ValueError",
                    })
                    continue
                identity = str(row.get("run_id") or "")
                if identity in requested:
                    if accept is None or accept(row):
                        found.add(identity)
                    elif verify_terminal is not None:
                        raise SchedulerHistoryIndexPending()
            check_io_deadline(deadline)
            held = os.fstat(handle.fileno())
            if held.st_nlink != 1 or _history_fd_stamp(held) != before:
                raise BlockingIOError(errno.EAGAIN, "scheduler history changed during read")
        check = open_readonly_file_beneath(path.parent, (path.name,))
        try:
            current = os.fstat(check)
            if current.st_nlink != 1 or _history_fd_stamp(current) != before:
                raise BlockingIOError(errno.EAGAIN, "scheduler history changed during read")
        finally:
            os.close(check)
        return frozenset(found)
    except (OSError, UnicodeError) as exc:
        if deadline is not None or (bounded and isinstance(exc, BlockingIOError)):
            raise SchedulerHistoryIndexPending() from exc
        raise _history_read_error(exc) from exc

# LLM: ``waiting_runs`` is called once per conversation tick (runtime.prepare_tick ->
# SchedulerService.reconcile_waiting_runs) and used to re-parse the whole owner ledger every time
# even when the file had not changed. The projection below binds the parsed waiting rows to the
# exact bytes they came from: (mtime_ns, size, inode, device) + a blake2b digest of the raw file.
# A hit therefore requires the same stat key *and* the same content digest, so any external or
# in-process rewrite (even same-size, same-timestamp) invalidates it. store.json stays the single
# authority; this is a read-through projection of it, never a second source of state.
# waiting 投影缓存以 4 个 owner 快照为下限，随已登记的常驻用户容量推导上限。
_WAITING_PROJECTION_MAX_ENTRIES_COUNT = 4
# 单个 waiting 投影最多 512 行：行数太多说明账本异常，按满行直接视为需要全量重读。
_WAITING_PROJECTION_MAX_ROWS_COUNT = 512
_WAITING_PROJECTION_CACHE: OrderedDict[tuple[str, str, str, str], _WaitingRunsProjection] = (
    OrderedDict()
)
_WAITING_PROJECTION_LOCK = threading.Lock()
# 结构化可观测计数:命中/回退/守卫。测试与现场体检用它证明缓存真的在生效、且异常时确实回退。
_WAITING_PROJECTION_STATS: dict[str, int] = {"hit": 0, "miss": 0, "guard": 0, "skip": 0}
# 三切片投影缓存以 64 个 owner 快照为下限，随已登记的常驻用户容量推导上限。
# 单条投影只含 waiting 完整行、queued 轻量键与 due 键；行数和单条字节预算独立保持有界。
_STORE_PROJECTION_MAX_ENTRIES_COUNT = 64
# 单条三切片投影最多 512 行（waiting + queued 键 + due 键合计）：行数太多说明账本异常，直接视为需要全量重读。
_STORE_PROJECTION_MAX_ROWS_COUNT = 512
# 单条三切片投影的载荷字节近似上限（waiting 行字符串 + 轻量键固定开销）：行数上限挡不住
# "少量超大行"，超限不缓存（下次全读，只慢不错）。
_STORE_PROJECTION_MAX_BYTES_COUNT = 256 * 1024
# 复用投影时，距最近一次全量核验（读字节+摘要）超过这个秒数
# 就无条件重核一次：防时间戳精度与极端竞态。命中复用的条目不会刷新这个时间。
_STORE_PROJECTION_FULL_READ_INTERVAL_SECONDS = 60.0
_STORE_PROJECTION_CACHE: OrderedDict[tuple[str, str, str, str], _StoreProjection] = (
    OrderedDict()
)
_STORE_PROJECTION_LOCK = threading.Lock()
# 结构化可观测计数:命中/回退/守卫/便宜命中。测试与现场体检用它证明缓存真的在生效、且异常时确实回退。
_STORE_PROJECTION_STATS: dict[str, int] = {
    "hit": 0,
    "miss": 0,
    "guard": 0,
    "skip": 0,
    "cheap_hit": 0,
}



# LLM: 对外只暴露稳定类别和安全诊断字段，不要求调用方解析文案或向用户展示私有路径。
# 类用途: 表示调度仓库故障，并给命令、日志提供结构化原因。
class SchedulerRepositoryError(RuntimeError):
    """Base class for durable scheduler failures."""

    # LLM: 子类沿用同一错误载荷；details 只存异常类型、errno、行列等无正文事实。
    # 函数用途: 初始化可定位的故障类别，同时保留现有异常消息与继承关系。
    def __init__(self, message: str, *, error_code: str = "SCHEDULER_UNAVAILABLE", details: dict | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.details = dict(details or {})
        self.errno = self.details.get("errno")


class SchedulerStateError(SchedulerRepositoryError):
    """The owner scheduler ledger cannot be read safely."""


# LLM: R1 守卫在原账本写锁内、写入前抛出，effect_outcome=not_started；候选只含编号、名称、描述首行和创建时间。
# 类用途: 拒绝同一会话近期重复新建监控，并把候选和两种处理方式交给模型。
class SchedulerRecentMonitorExists(SchedulerStateError):
    # LLM: 候选列表由调用方按创建时间倒序截断，消息固定以错误码开头；下一步只说明两种合规做法，不替用户做选择。
    # 函数用途: 生成带候选与下一步说明的守卫错误。
    def __init__(self, candidates: list[dict]):
        names = "、".join(f"{row['alias']}（{row['name']}）" for row in candidates[:3])
        super().__init__(
            f'SCHEDULER_RECENT_MONITOR_EXISTS: 同一会话最近已新建监控 {names}；按"一次需求就是一个监控"本次未新建。',
            error_code="SCHEDULER_RECENT_MONITOR_EXISTS",
            details={"effect_outcome": "not_started", "recent_monitors": candidates, "next_action": (
                "二选一：(a) 用 update 把这次要求加成上面某个监控的一条规则（rules），并同时给出更新后的完整 description；"
                "(b) 只有用户明确要求另建一个监控时，才重新 create，并在 new_monitor_basis 里原样引用用户要求另建的原话（1～500 字）。")},
        )


class SchedulerStoreBusyError(SchedulerStateError, RecoverableRuntimeError):
    """资产事务锁暂忙，调度账本尚未读取，可以稍后重试。"""


class SchedulerClaimProjectionPending(SchedulerStoreBusyError):
    """普通领取仍保留原排队记录及原唤醒，等投影写入可用后继续。"""

    def __init__(self):
        super().__init__(
            "定时领取需要先确认到期索引，原排队记录和唤醒均已保留。",
            error_code="SCHEDULER_STORE_BUSY",
            details={"lock_kind": "due_projection_sqlite", "effect_outcome": "not_started",
                     "next_action": "继续消费原待处理唤醒，重新核对原运行及到期索引。"},
        )


class SchedulerTickBudgetExhausted(SchedulerStateError):
    """本阶段的账本变更还未开始，下一拍可直接接续。"""


def _sqlite_lock_contended(error: BaseException | None) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _due_projection_contended(error: SchedulerDueIndexError) -> bool:
    cause = error.__cause__
    return isinstance(cause, BlockingIOError) or _sqlite_lock_contended(cause)


def projection_read_transient(cause: BaseException | None) -> bool:
    """只读投影一时读不到：写者换代、读忙或本片读超时；其余读错误照旧上抛。"""
    return (isinstance(cause, ProjectionReadUnavailableError) and cause.retryable is True
            and cause.effect_scope == "projection_read" and cause.operation in ("open", "query")
            and cause.effect_outcome in ("not_started", "started")
            and cause.reason in ("projection_generation_changed", "sqlite_read_busy", "projection_read_deadline"))


def _check_scheduler_write_budget(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise SchedulerTickBudgetExhausted(
            "调度分片期限已到，本次账本变更尚未开始。",
            error_code="SCHEDULER_TICK_BUDGET_EXHAUSTED",
            details={"effect_outcome": "not_started", "next_action": "下一拍从原续点重试，不增加锁退避。"},
        )


# LLM: 只读快照/投影在根共享锁内仍见资产批量文件=崩溃遗留待恢复；沿用既有恢复码，不在读路径上恢复。
# 函数用途: 构造读路径上 asset_batch_pending 的结构化错误。
def _asset_batch_pending_error() -> SchedulerStateError:
    return SchedulerStateError('asset_batch_pending: asset batch awaits recovery by the scheduler tick',
                               error_code='SCHEDULER_ASSET_RECOVERY_REQUIRED',
                               details={"effect_outcome": "not_started", "asset_batch_pending": True,
                                        "next_action": "等调度后台拍恢复资产批量后再查询或预约"})


class SchedulerHistoryIndexPending(SchedulerStateError):
    """本拍无法验证历史覆盖，原任务责任留在账本内。"""

    def __init__(self):
        super().__init__(
            "调度历史索引尚未覆盖当前来源，保留原运行等待后续核验。",
            error_code="SCHEDULER_HISTORY_INDEX_PENDING",
            details={"effect_outcome": "not_started", "next_action": "沿原历史索引续点推进后重新核验。"},
        )


class SchedulerHistoryIndexUnreadable(SchedulerStateError):
    """当前运行的历史归属无法从持久坏行或索引错误确认。"""

    def __init__(self, errors):
        super().__init__(
            "调度历史记录不可读取，无法确认原运行的提醒来源。",
            error_code="SCHEDULER_HISTORY_READ_FAILED",
            details={"effect_outcome": "not_started", "history_errors": list(errors),
                     "next_action": "保留历史原件，沿现有唤醒尝试上限复核或结案。"},
        )


_SCHEDULER_TICK_DEADLINE = ContextVar("scheduler_tick_deadline", default=None)
_CLAIM_HISTORY = ContextVar("scheduler_claim_history", default=None)


@contextmanager
def _claim_history_scope(repository):
    """领取中也可能结算死亡执行者；身份、终态和追加去重共用同一后备读量限制。"""
    token = _CLAIM_HISTORY.set(repository)
    try:
        yield
    finally:
        _CLAIM_HISTORY.reset(token)


@contextmanager
def scheduler_tick_deadline(deadline):
    """预算沿原取锁和历史读取调用链传播；显式调用保留原默认。"""
    from ..assets import bounded_asset_locks

    token = _SCHEDULER_TICK_DEADLINE.set(deadline)
    try:
        with bounded_asset_locks(deadline):
            yield
    finally:
        _SCHEDULER_TICK_DEADLINE.reset(token)


class SchedulerNotFoundError(SchedulerRepositoryError):
    """A requested job or run does not exist in this owner store."""


class SchedulerConflictError(SchedulerRepositoryError):
    """A version, claim, or lifecycle precondition changed concurrently."""


def scheduler_job_thread_ids(job: Mapping) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for key in ("thread_id", "source_thread_id")
                               if isinstance(value := job.get(key), str) and value))


@contextmanager
def scheduler_background_target_admission(conversation_store, owner_id, thread_ids):
    """拒绝为旧后台会话登记新工作，保留它已有的调度记录。"""
    from ..conversation.retired_business import legacy_business_thread

    if conversation_store is not None:
        for thread_id in sorted(set(thread_ids)):
            try:
                thread, error = conversation_store.threads.load_report(thread_id)
                if error or (thread is not None and legacy_business_thread(thread) and thread.owner_id != owner_id):
                    raise ValueError("线程来源不可验证")
            except (OSError, ValueError) as exc:
                raise SchedulerStateError(
                    "调度目标身份无法核验，未写入。请核对原会话。",
                    error_code="SCHEDULER_BACKGROUND_TARGET_UNVERIFIED",
                    details={"effect_outcome": "not_started", "thread_id": thread_id},
                ) from exc
            if thread is not None and legacy_business_thread(thread):
                raise SchedulerStateError(
                    "目标后台会话已移除，未写入。请从普通会话配置监控。",
                    error_code="SCHEDULER_BACKGROUND_TARGET_RETIRED",
                    details={"effect_outcome": "not_started", "thread_id": thread_id},
                )
    yield


# LLM: 创建值对象携带 job 级显式策略，不携带展开后的模型配置或凭据；规范化仍由原仓库执行。
# 类用途: 将计划时间、来源会话、执行策略、通知开关及预检作为一次创建事务的输入。
@dataclass(frozen=True)
class SchedulerJobCreateRequest:
    """Validated create inputs passed as one value through normalization."""

    name: str
    prompt: str
    thread_id: str
    schedule: dict[str, object]
    source_task_id: str = ""
    misfire_grace_seconds: object = None
    skill_refs: object = ()
    source_request_id: str = ""
    now: float | None = None
    source_thread_id: str = ""
    policy: object = None
    execution: object = None
    precheck: object = None
    delivery: object = None
    rules: object = None
    creator: object = None
    execution_target: object = field(default=None, kw_only=True)
    business_context: object = field(default=None, kw_only=True, metadata={"host_only": True})
    postcheck: object = field(default=None, kw_only=True)
    notice_policy: object = field(default=None, kw_only=True)
    pre_script: object = field(default=None, kw_only=True)
    pre_script_inputs: object = field(default=None, kw_only=True)
    credential_targets: list[str] | None = field(default=None, kw_only=True)
    # 加急方式和通知机器人名单，由 delivery_extras.prepare_delivery_extras 核对过；没有这些设置时为空。
    delivery_extras: object = field(default=None, kw_only=True)
    # 调度工具 create 才携带：描述、声明引用、新建依据与 R1 守卫（monitor_state.MonitorAssetChange）；其它入口保持 None。
    asset_change: object = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "thread_id", str(self.thread_id or "").strip())
        object.__setattr__(self, "source_task_id", str(self.source_task_id or "").strip())
        object.__setattr__(self, "source_request_id", str(self.source_request_id or "").strip())
        object.__setattr__(self, "source_thread_id", str(self.source_thread_id or self.thread_id).strip())


@dataclass(frozen=True)
class SchedulerRunFinish:
    """Bounded terminal result fields for one claimed scheduler run."""

    status: str
    response: str = ""
    delivery_status: str = ""
    delivery_reason: str = ""
    error_code: str = ""
    error_message: str = ""
    now: float | None = None
    model_call_count: int | None = field(default=None, kw_only=True)
    postcheck_observation: dict[str, object] | None = field(default=None, kw_only=True)
    failure_kind: str = field(default="", kw_only=True)
    failure_stage: str = field(default="", kw_only=True)
    reexecutable: bool | None = field(default=None, kw_only=True)
    transcript_delivered: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", str(self.status or "").strip().lower())


# LLM: CRUD只写原owner store，目标和每条规则写前校验，通知变更不复制调度或执行账。
# 类用途: 提供同一仓库的计划创建、查询及版本化更新。
class _SchedulerJobOperations:
    """Public job CRUD operations mixed into the owner repository."""

    def _target_admission(self, job):
        return scheduler_background_target_admission(
            self.conversation_store, self.owner["id"], scheduler_job_thread_ids(job),
        )

    def _read_legacy_targets(self, key, *, ledger=None):
        from ..user_space.task_credential_verification import read_job_binding_ledger
        from .recovery import _repository_owner_home

        try:
            if ledger is None:
                ledger = {}
            if 'jobs' not in ledger:
                ledger.update(read_job_binding_ledger(_repository_owner_home(self)))
            entry = ledger['jobs'].get(key, {'targets': []})
            targets = entry.get('targets') if isinstance(entry, dict) else None
            if targets != normalize_credential_targets(targets):
                raise ValueError('旧版目标格式无效')
        except (OSError, ValueError) as exc:
            raise SchedulerStateError(
                f"旧版监控 {key} 的凭据账无法读取或目标格式无效，未接管绑定。",
                error_code="CREDENTIAL_STORAGE_UNAVAILABLE",
                details={"effect_outcome": "not_started", "next_action": "请恢复该空间的凭据账后重试。"},
            ) from exc
        return targets.copy()

    def _adopt_job_targets(self, store, job, *, ledger=None):
        """只在原写锁内接管缺字段的旧定义。显式空列表同样是已经接管的证明。"""
        if 'credential_targets' in job:
            return job
        key = job['job_id']
        adopted = {**job, 'credential_targets': self._read_legacy_targets(key, ledger=ledger)}
        store['jobs'][key] = adopted
        return adopted

    def _freeze_legacy_claim(self, store, run):
        key = run['job_id']
        raw = store['jobs'].get(key)
        job, _error = self._parse_job(raw)
        if job is not None and job['job_id'] == key:
            return _legacy_run_targets(self._adopt_job_targets(store, job), run)
        # 旧轮可独立于定义恢复。只允许无脚本且两处都没有授权的轮次继续。
        if (run.get('pre_script') or _direct_script(run)
                or (isinstance(raw, Mapping) and raw.get('credential_targets'))
                or self._read_legacy_targets(key)):
            raise SchedulerStateError(
                f"旧轮缺少可核对的监控定义 {key}，无法确认脚本和凭据绑定，未启动。",
                error_code="SCHEDULER_CONFLICT",
                details={"effect_outcome": "not_started", "next_action": "请恢复原监控定义并核对脚本和 credential_targets 后重试。"},
            )
        return {**run, 'credential_targets': []}

    def _freeze_legacy_reservations(self, store, runs):
        """到期页可在锁外生成，旧账只在提交时读一次，不能写回可重试的草稿。"""
        ledger = {}
        frozen = []
        for run in runs:
            if 'credential_targets' not in run:
                job = self._adopt_job_targets(store, store['jobs'][run['job_id']], ledger=ledger)
                run = {**run, 'credential_targets': job['credential_targets'].copy()}
                store['runs'][run['run_id']] = run
            frozen.append(run)
        return frozen

    @contextmanager
    def _credential_projection(self, job, admission, *, switching_script=False):
        """跨脚本换绑先撤旧授权，提交主账后再授权。中途退出时 12-11 至多读到空绑定。"""
        from ..user_space.task_credential_verification import bind_job_credential_targets
        from .recovery import _repository_owner_home

        stamp = self._claim_store_generation()
        home = _repository_owner_home(self)
        targets = job['credential_targets']
        defer_grant = switching_script and bool(targets)
        try:
            restore = bind_job_credential_targets(home, job['job_id'], [] if defer_grant else targets, admission=admission)
        except (OSError, ValueError) as exc:
            raise SchedulerStateError(
                f"监控凭据目标写入失败（{type(exc).__name__}），未提交监控定义。",
                error_code="CREDENTIAL_STORAGE_UNAVAILABLE",
                details={"effect_outcome": "not_started", "next_action": "存储恢复后，重新提交同一组脚本和凭据目标。"},
            ) from exc
        try:
            yield
        except BaseException:
            # 写主账可能在原子替换后才报错，此时不能将副本退回旧代。
            if self._claim_store_generation() == stamp:
                restore()
            raise
        if defer_grant:
            try:
                bind_job_credential_targets(home, job['job_id'], targets, admission=admission)
            except (OSError, ValueError, OwnerQuotaExceeded, OwnerQuotaUnavailable) as exc:
                raise SchedulerStateError(
                    f"新脚本和凭据目标已提交，旧版凭据账同步失败（{type(exc).__name__}）。",
                    error_code="CREDENTIAL_STORAGE_UNAVAILABLE",
                    details={
                        "effect_outcome": "unknown", "committed": True, "job_id": job['job_id'],
                        "next_action": "不要重做脚本切换或撤销。回滚前请用 schedule get 核对当前定义，"
                                       "再用 update 原样提交 job_id 和 credential_targets 同步旧账。",
                    },
                ) from exc

    # LLM: 别名由原 due_index 分配，复合规则和旧单任务仍写同一个 store。
    # 函数用途: 在原owner仓库登记计划；新多通道目标写前复核原认证账，不允许直调仓库绕过工具权限。
    def create_job(
        self,
        request: SchedulerJobCreateRequest,
    ) -> tuple[dict[str, object], bool]:
        current = _now(request.now)
        normalized = sync_definition_generations(_new_job_payload(
            owner=self.owner,
            request=request,
            now=current,
        ))
        from .delivery_policy import validate_repository_delivery
        normalized["delivery"] = validate_repository_delivery(self, normalized.get("delivery"))
        for rule in normalized.get("rules", []):
            validate_repository_delivery(self, rule.get("delivery"))
        from .event_source_lifecycle import validate_event_job
        validate_event_job(normalized)
        require_current_monitor(normalized)
        with self._target_admission(normalized), self._mutation_scope() as (store, admission):
            for raw in store["jobs"].values():
                job, _error = self._parse_job(raw)
                if (
                    job is not None
                    and job["status"] != "deleted"
                    and request.source_request_id
                    and job.get("source_request_id") == request.source_request_id
                ):
                    self._sync_due_index_unlocked(store)
                    return deepcopy(job), True
            with self._credential_projection(normalized, admission) if normalized.get("credential_targets") else nullcontext():
                if request.asset_change is not None:
                    from .monitor_state import admit_new_monitor
                    normalized = admit_new_monitor(self, store, normalized, request.asset_change, admission, now=current)
                require_current_monitor(normalized)
                from .monitor_state import next_alias
                normalized["alias"] = self.due_index.allocate_job_alias() if self.due_index is not None else next_alias(store)
                # 共享索引可能仍记着上一代。首笔建账同时发表历史起点，其他实例也能按原件核验。
                start_history = (not store["jobs"] and not store["runs"]
                                 and (self._history_source_seen or self._history_read_index is not None
                                      or self.due_index is not None)
                                 and self._fast_store_stat_signature() is None)
                store["jobs"][str(normalized["job_id"])] = normalized
                self._write_store_unlocked(store, admission, start_history=start_history,
                                           source_changed_job_ids=(normalized['job_id'],))
        return deepcopy(normalized), False

    # LLM: 复用同代只读快照，schema/owner校验和原排序保留；公开结果仍为独立可变记录。
    # 函数用途: 查询本owner的计划列表，不复制无关runs账本。
    def list_jobs(
        self, *, include_deleted: bool = False
    ) -> tuple[list[dict[str, object]], list[str]]:
        store = self._store_snapshot(readonly=True, include_clock=False)
        jobs, errors = self._valid_jobs(store)
        selected = [job for job in jobs if include_deleted or job["status"] != "deleted"]
        selected.sort(key=lambda job: (_job_sort_time(job), str(job["job_id"])))
        return deepcopy(selected), errors

    # LLM: 只解冻选中的job，删除状态和不存在语义不变，不向调用方泄漏共享内核。
    # 函数用途: 读取一个计划并返回独立副本。
    def get_job(self, job_id: str, *, include_deleted: bool = False) -> dict[str, object]:
        store = self._tick_store_view()
        job = self._require_job(store, job_id)
        if job["status"] == "deleted" and not include_deleted:
            raise SchedulerNotFoundError(f"scheduler job not found: {job_id}")
        return deepcopy(job)

    def adopt_legacy_monitor_cards(self, run, claim_id, select_cards):
        """选卡与身份核验在写锁外，原版本和本轮认领同时匹配才发布整组绑定。"""
        from .monitor_state import MonitorAssetChange

        key = run['job_id']
        raw = self._tick_store_view()['jobs'].get(key)
        job, error = self._parse_job(raw)
        if error == 'SCHEDULER_OWNER_MISMATCH' or (job and job['owner'] != run['owner']):
            raise SchedulerStateError('监控与本轮认领的所有者不一致。', error_code='SCHEDULER_OWNER_MISMATCH')
        if (not job or job['job_id'] != key or job.get('creator') != run['creator']
                or not run.get('pre_script') or not run.get('credential_targets')
                or job.get('credential_targets') != run['credential_targets']
                or run['origin_thread_id'] != (job.get('source_thread_id') or job['thread_id'])):
            raise SchedulerConflictError('原监控或凭据目标已改变。')
        _legacy_run_targets(job, run)
        # 同代已预约的其它旧轮只继承首次提交的绑定，绝不重新选卡。
        change = None
        if 'credential_bindings' not in job:
            change = MonitorAssetChange(credential_bindings=select_cards())

        with self._mutation_scope() as (store, admission):
            current = self._require_mutable_job(store, key, job['version'])
            active = self._require_claim(store, run['run_id'], claim_id)
            if (active.get('status') != 'running' or active.get('cancel_requested_at')
                    or (active.get('pre_script_observation') or {}).get('status') != 'started'
                    or 'credential_bindings' in active
                    or any(active.get(k) != run.get(k) for k in (
                        'run_id', 'job_id', 'owner', 'creator', 'thread_id', 'origin_thread_id', 'pre_script',
                        'credential_targets', 'definition_generation', 'rule_id'))):
                raise SchedulerConflictError('本轮认领已改变。')
            if change is not None:
                if 'credential_bindings' in current:
                    raise SchedulerConflictError('监控已绑定卡片。')
                # 接管只补原授权的存储形态，不改用户定义代次，否则本轮无法正常结算。
                current = {**current, 'version': int(current['version']) + 1, 'updated_at': time.time()}
                _bind_monitor_cards(current, change, current['owner'], current['creator'])
                store['jobs'][key] = current
            frozen = {**active, 'credential_bindings': deepcopy(current['credential_bindings'])}
            store['runs'][run['run_id']] = frozen
            self._write_store_unlocked(store, admission)
        return deepcopy(frozen['credential_bindings'])

    # LLM: 原CAS内规范patch，目标认证失败在任何store写入之前抛出；已预留run保持原冻结策略。
    # 函数用途: 更新计划并验证多通道目标，不改原运行、创建者或执行位置。
    def update_job(
        self,
        job_id: str,
        *,
        patch: dict[str, object],
        expected_version: int | None,
        now: float | None = None,
        asset_change: object = None,
        receipt: dict | None = None,
    ) -> dict[str, object]:
        current = _now(now)
        guard = (self._target_admission(self.get_job(job_id))
                 if isinstance(patch.get("rules"), list) and any(
                     isinstance(rule, dict) and rule.get("enabled", True) for rule in patch["rules"]
                 ) else nullcontext())
        with guard, self._mutation_scope() as (store, admission):
            original = store['jobs'].get(str(job_id or '').strip())
            job = self._require_job_for_definition_change(store, job_id, expected_version)
            require_current_monitor(job)
            # 撤销的前像须在写兼容账以前核对，冲突时连临时授权也不能投影。
            revision = getattr(asset_change, 'reverted_revision', None)
            if revision is not None and revision != (job.get('attention') or {}).get('change_revision'):
                from .monitor_state import MonitorAssetInputError
                raise MonitorAssetInputError('ASSET_REVISION_CONFLICT', '监控已经再次修改，请核对最新变更后再决定是否改回去。')
            if 'notice_policy' in patch:
                patch = dict(patch)
                change = patch.pop('notice_policy')
                normalized = normalize_notice_policy(change)
                job = {**job, 'notice_policy': {**(job.get('notice_policy') or {}),
                                                **{key: normalized[key] for key in change or ()}}}
            base = job
            if getattr(asset_change, 'restore_single', False) and job.get('rules'):
                from .monitor_state import single_job_before_restore
                base = single_job_before_restore(job)
            has_binding = "credential_targets" in patch
            if has_binding:
                patch = dict(patch)
                base = {**base, "credential_targets": normalize_credential_targets(patch.pop("credential_targets"))}
            updated = _updated_job(base, patch, now=current)
            scripts = _monitor_scripts(updated)
            script_changed = _monitor_scripts(job) != scripts
            if script_changed and not has_binding:
                updated['credential_targets'] = []
            if has_binding or script_changed:
                updated.pop('credential_bindings', None)
                if has_binding:
                    _bind_monitor_cards(updated, asset_change, job['owner'], job.get('creator'))
            if has_binding and updated['credential_targets']:
                # 12-11 按监控编号晚读目标。不能把新授权投影给仍可能在旧版启动的另一脚本。
                for run in self._runs_for_jobs(store, {job_id}):
                    if (run.get('credential_targets') != updated['credential_targets']
                            and not _run_script_matches(scripts, run)):
                        raise SchedulerStateError(
                            "旧轮仍使用另一脚本，回滚时可能拿到新凭据，本次未修改监控。",
                            error_code="SCHEDULER_CONFLICT",
                            details={"effect_outcome": "not_started", "next_action": "请等旧轮结束或取消后，再提交脚本和 credential_targets。"},
                        )
            updated = sync_definition_generations(updated, job)
            if asset_change is None and job.get('credential_targets', []) != updated.get('credential_targets', []):
                from .monitor_state import MonitorAssetChange
                asset_change = MonitorAssetChange()
            from .delivery_policy import validate_repository_delivery
            updated["delivery"] = validate_repository_delivery(self, updated.get("delivery"))
            for rule in updated.get("rules", []):
                validate_repository_delivery(self, rule.get("delivery"))
            from .event_source_lifecycle import cancel_retired_event_runs, validate_event_job
            require_current_monitor(updated)
            validate_event_job(updated)
            if script_changed and job['credential_targets'] and 'credential_targets' not in original:
                # 旧账是首次换脚本前唯一的绑定证明。撤销副本前先落盘原定义，避免进程中断丢失原授权。
                self._write_store_unlocked(store, admission)
            updated = cancel_retired_event_runs(store, updated, now=current)
            if has_binding or script_changed:
                projection = self._credential_projection(updated, admission, switching_script=script_changed)
            else:
                projection = nullcontext()
            with projection:
                after_commit = []
                if asset_change is not None:
                    from .monitor_state import apply_monitor_asset_change
                    updated = apply_monitor_asset_change(self, job, updated, asset_change, admission, now=current,
                                                         after_commit=after_commit)
                require_current_monitor(updated)
                if job.get('script_repair') and (updated.get('rules') or definition_generation(updated) != definition_generation(job)):
                    from .script_repair import clear_repair

                    updated = {**clear_repair(updated), 'paused_reason': 'manual_pause'}
                    update_attention_due(store, updated, current)
                store["jobs"][job_id] = updated
                if (updated.get('attention') or {}).get('change_revision') != (job.get('attention') or {}).get('change_revision'):
                    update_attention_due(store, updated, current)
                from .monitor_state import disabled_rule_ids
                disabled = disabled_rule_ids(job, updated)
                cancelled = self._cancel_waiting_runs_unlocked(
                    store, job_id, current, 'rule_disabled', rule_ids=disabled,
                ) if disabled else []
                self._write_store_unlocked(store, admission, history_records=cancelled, source_changed_job_ids=(job_id,))
            for finish in after_commit:
                finish()
            if receipt is not None and script_changed and not has_binding and job['credential_targets']:
                receipt['credential_targets_cleared'] = True
        return deepcopy(updated)

    def record_script_repair(self, claim, proposal):
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, claim.run_id, claim.claim_id)
            if run.get('cancel_requested_at') or run['status'] != 'running':
                raise SchedulerConflictError('本轮已停止，不能登记修复。')
            store['runs'][claim.run_id] = {**run, 'script_repair': proposal}
            self._write_store_unlocked(store, admission)

    def pause_job(
        self,
        job_id: str,
        *,
        expected_version: int | None,
        reason: str = "",
        paused_by: dict | None = None,
        now: float | None = None,
    ) -> dict[str, object]:
        current = _now(now)
        with self._mutation_scope() as (store, admission):
            job = self._require_mutable_job(store, job_id, expected_version)
            if job["status"] != "paused" or job.get("script_repair"):
                if job.get('script_repair'):
                    from .script_repair import clear_repair

                    job = clear_repair(job)
                    update_attention_due(store, job, current)
                job = {
                    **job,
                    "status": "paused",
                    "paused_at": current,
                    "paused_reason": str(reason or "manual_pause")[:500],
                    "updated_at": current,
                    "version": int(job["version"]) + 1,
                }
                job = sync_definition_generations(job, store['jobs'][job_id], retire=True)
                from .event_source_lifecycle import cancel_retired_event_runs
                job = cancel_retired_event_runs(store, job, now=current)
                if paused_by is not None:
                    from .monitor_attention import record_manual_pause
                    job = record_manual_pause(job, paused_by, current)
                    update_attention_due(store, job, current)
                store["jobs"][job_id] = job
            cancelled = self._cancel_waiting_runs_unlocked(store, job_id, current, "job_paused")
            self._write_store_unlocked(store, admission, history_records=cancelled, source_changed_job_ids=(job_id,))
        return deepcopy(job)

    def resume_job(
        self,
        job_id: str,
        *,
        expected_version: int | None,
        now: float | None = None,
        repair_decision: str = "",
        expected_repair: dict | None = None,
    ) -> dict[str, object]:
        current = _now(now)
        candidate = self.get_job(job_id)
        require_current_monitor(candidate)
        with self._target_admission(candidate), self._mutation_scope() as (store, admission):
            job = self._require_mutable_job(store, job_id, expected_version)
            require_current_monitor(job)
            # 发布脚本期间通知回执也会推进版本。在原写事务内按完整提案和定义代次比较，避免重读后再竞态。
            if repair_decision and (
                not expected_repair or expected_repair.get('state') != 'staged'
                or job['status'] != 'paused' or job.get('paused_reason') != 'script_repair'
                or job.get('script_repair') != expected_repair
                or definition_generation(job) != expected_repair.get('generation')
            ):
                raise SchedulerConflictError('监控已变化，请重新核对修复。')
            if job.get('script_repair'):
                from .script_repair import clear_repair

                job = clear_repair(job)
                update_attention_due(store, job, current)
                if repair_decision == 'auto':
                    job['allow_self_repair'] = True
            if job.get("rules"):
                from .monitor_state import resume_monitor
                job = resume_monitor(job, current)
            next_run = float(job["next_run_at"]) if job.get("rules") else _resume_next_run(job, current)
            updated = sync_definition_generations({
                **job,
                "status": "active",
                "next_run_at": next_run,
                "paused_at": 0.0,
                "paused_reason": "",
                "updated_at": current,
                "version": int(job["version"]) + 1,
            }, job, retire=True)
            # 恢复已经回答了暂停请求。离线期间积压的旧问题不能在重连时再要求用户恢复。
            attention = updated.get('attention') or {}
            notices = attention.get('notices') or ()
            paused = ('model_paused', 'space_paused')
            if any(item['event'] in paused for item in notices):
                updated['attention'] = {**attention, 'notices': [n for n in notices if n['event'] not in paused]}
                update_attention_due(store, updated, current)
            updated.pop("paused_by", None)
            store["jobs"][job_id] = updated
            self._write_store_unlocked(store, admission, source_changed_job_ids=(job_id,))
        return deepcopy(updated)

    # LLM: 原 job version CAS 只取消本次已有 run；新周期保留，active run 记录持久意图，排队取消保留原历史。
    # 函数用途: 请求停止本人监控的当前所有规则，不暂停或删除未来计划。
    def cancel_job_runs(self, job_id, *, expected_version):
        current = _now(None)
        with self._mutation_scope() as (store, admission):
            job = self._require_mutable_job(store, job_id, expected_version)
            cancelled = self._cancel_waiting_runs_unlocked(store, job_id, current, 'job_cancelled')
            updated = {**job, 'version': int(job['version']) + 1, 'updated_at': current,
                'cancel_pending_run_ids': list(dict.fromkeys([*(job.get('cancel_pending_run_ids') or []),
                    *(row['run_id'] for row in cancelled)]))}
            updated = sync_event_sources(updated, retire=True)
            store['jobs'][job_id] = updated
            for run_id, raw in list(store['runs'].items()):
                run, _error = self._parse_run(raw)
                if run is not None and run['job_id'] == job_id and run['status'] in {'running', 'waiting'}:
                    if run.get('cancel_initiated_by') == 'system':
                        store['runs'][run_id] = {**run, 'watchdog': {**run['watchdog'], 'manual_cancelled_at': current}}
                    elif not run.get('cancel_requested_at'):
                        store['runs'][run_id] = {**run, 'cancel_requested_at': current, 'cancel_reason': 'job_cancelled'}
                    updated['cancel_pending_run_ids'].append(run_id)
            # 用户已要求停止当前工作，收回同一轮尚未发放的补跑；保留共享故障计数。
            if job_id in (store.get('stall_batch') or {}).get('jobs', {}):
                store['stall_batch']['jobs'][job_id] = []
            updated['cancel_pending_run_ids'] = list(dict.fromkeys(updated['cancel_pending_run_ids']))
            self._write_store_unlocked(store, admission, history_records=cancelled, source_changed_job_ids=(job_id,))
        return deepcopy(updated)

    # P1-1：本轮已按执行结果收口、投递记为 pending 时，同一唤醒重投完成后把最终投递状态记到原 job 的有界映射
    #   （终态历史每个 run 只有一行，不改写）；history() 读出时按它补上最终状态。只接受本 owner 仍为 pending 的终态。
    # 函数用途: 记录已结束运行的最终投递状态，返回是否写入。
    def record_terminal_delivery(self, run_id, *, delivery_status, delivery_reason, lost=None):
        with self._mutation_scope() as (store, admission):
            if not run_id or run_id in store["runs"]:
                return False

            def pending(terminal):
                return terminal.get("delivery_status") == "pending"

            terminal = self._locate_history_terminals_unlocked((run_id,), pending, allow_missing=True).get(run_id)
            job = store["jobs"].get(terminal.get("job_id")) if terminal is not None else None
            if terminal is None or terminal.get("owner") != self.owner or not isinstance(job, dict):
                return False
            now = time.time()
            if lost is not None:
                from .monitor_attention import queue_delivery_failure
                # 旧唤醒、并发补账和已外发路线都不能被较早的失效观察覆盖。
                if (job.get('status') == 'deleted' or terminal.get('wake_signal_id') != lost.wake_id
                        or run_id in (job.get('delivery_final') or {})):
                    return False
                if lost.event_key:
                    outbox = job.get('delivery_outbox') or {}
                    key = f'{run_id}:{lost.event_key}'
                    targets = outbox.get(key)
                    if not targets or targets != lost.receipts:
                        return False
                    for row in targets.values():
                        if row.get('state') == 'pending' and not row.get('external_sent'):
                            row.update(state='superseded', delivery_status='failed', updated_at=now,
                                       error_code='SCHEDULE_DELIVERY_TARGET_UNAUTHORIZED')
                        row['run_delivery_complete'] = True
                    _compact_delivery_outbox(outbox, key)
                job = queue_delivery_failure(job, run_id, delivery_reason, now)
                job['version'] += 1
                update_attention_due(store, job, now)
            final = {key: value for key, value in (job.get("delivery_final") or {}).items() if key != run_id}
            final[run_id] = {"delivery_status": str(delivery_status), "delivery_reason": str(delivery_reason),
                             "at": now}
            if str(delivery_status) in {"sent", "local_only"}:
                job = _commit_delivered_precheck(job, terminal, now=now)
            store["jobs"][terminal["job_id"]] = {**job, "delivery_final": dict(list(final.items())[-_DELIVERY_FINAL_MAX_ENTRIES:])}
            self._write_store_unlocked(store, admission, source_changed_job_ids=(terminal["job_id"],))
        return True

    # P1-1：本轮已收口、投递记为 pending 且尚未补记最终状态的终态行（同一唤醒的重投还在路上）。只读历史与 job 快照，
    #   不进调度写事务；读不到、读失败或已补记时返回 None，调用方按"没有可核对的运行"处理。
    # 函数用途: 返回本 owner 一条仍待重投的终态运行副本。
    def pending_delivery_terminal(self, run_id):
        run_id = str(run_id or '')
        if not run_id:
            return None

        def pending(terminal):
            return terminal.get('delivery_status') == 'pending'

        try:
            terminal = self._locate_history_terminals_unlocked((run_id,), pending, allow_missing=True).get(run_id)
            job = self.get_job(str(terminal['job_id']), include_deleted=True) if terminal is not None else None
        except (OSError, SchedulerRepositoryError):
            return None
        if (terminal is None or terminal.get('owner') != self.owner or not isinstance(job, dict)
                or run_id in (job.get('delivery_final') or {})):
            return None
        return deepcopy(terminal)

    # LLM: 只记录准确 run 已请求取消后的资源清理确认；终态仍归执行者或 waiting 对账，不能用该字段替代 claim 死亡事实。
    # 函数用途: 在原 run 保存清理是否确认，Gateway 重启后能继续原取消意图。
    def record_cancel_cleanup(self, run_id, *, confirmed, proof=None, expected_waiting=None):
        source = self._tick_store_source() if _SCHEDULER_TICK_DEADLINE.get() is not None else None
        with self._mutation_scope(source=source) as (store, admission):
            run, _error = self._parse_run(store["runs"].get(run_id))
            if expected_waiting is not None:
                # 同值的新确认也必须胜出：在原事务中同时核整行与观察前的账本代次。
                expected, generation = expected_waiting
                if (confirmed is not False or proof is not None or run is None or run != expected
                        or run["status"] != "waiting" or run.get("cancel_cleanup_confirmed") is not True
                        or run.get("cancel_initiated_by") == "system" or not run.get("cancel_requested_at")
                        or not generation or self._claim_store_generation() != generation):
                    return
            if proof is not None:
                if confirmed is not True or proof.run["owner"] != self.owner or proof.run["run_id"] != run_id:
                    return
                job_id = proof.run["job_id"]
                if proof.active:
                    # 活跃原行上的取消代次仍可复核；旧 job 墓碑可能已经被清除。
                    if (run is None or not run.get("cancel_requested_at") or run.get("cancel_cleanup_confirmed") is True
                            or any(run.get(key) != proof.run.get(key) for key in _CANCEL_CLEANUP_IDENTITY)):
                        return
                else:
                    job, _error = self._parse_job(store["jobs"].get(job_id))
                    if job is None or run_id not in job.get("cancel_pending_run_ids", ()) or run_id in store["runs"]:
                        return
                    def matches(terminal):
                        return not terminal.get("pending_effects") and all(
                            terminal.get(key) == proof.run.get(key) for key in _CANCEL_CLEANUP_IDENTITY)
                    if run_id not in self._locate_history_terminals_unlocked(
                        (run_id,), matches, allow_missing=False,
                    ):
                        return
                    store["jobs"][job_id] = _clear_cancel_cleanup(store["jobs"][job_id], run_id)
                    self._write_store_unlocked(store, admission)
                    return
            if run is not None and run.get("cancel_requested_at"):
                store["runs"][run_id] = {**run, "cancel_cleanup_confirmed": confirmed is True}
            elif confirmed:
                for identifier, job in self._cancellation_job_rows(store):
                    pending = job.get("cancel_pending_run_ids", ())
                    if run_id in pending:
                        archived = self._locate_history_terminals_unlocked(
                            (run_id,), lambda row: row.get("job_id") == identifier, allow_missing=False)
                        if run_id in archived and not archived[run_id].get("pending_effects"):
                            store["jobs"][identifier] = _clear_cancel_cleanup(store["jobs"][identifier], run_id)
            else:
                return
            self._write_store_unlocked(store, admission)

    def record_cancel_cleanup_check(self, run, *, trees=None, retry=False):
        """记录同一取消墓碑的树观察和有限重试。结清未知结果时仍保留墓碑。"""
        run_id, job_id = run["run_id"], run["job_id"]
        source = self._tick_store_source() if _SCHEDULER_TICK_DEADLINE.get() is not None else None
        with self._mutation_scope(source=source) as (store, admission):
            job, _error = self._parse_job(store["jobs"].get(job_id))
            active, _error = self._parse_run(store["runs"].get(run_id))
            if (run["owner"] != self.owner or job is None or run_id not in job.get("cancel_pending_run_ids", ())
                    or (active is not None and any(active.get(key) != run.get(key) for key in _CANCEL_CLEANUP_IDENTITY))
                    or (retry and (run_id in store["runs"] or run["status"] not in _TERMINAL_RUN_STATUSES))):
                return {}
            checks = job.get("cancel_cleanup_checks", {})
            before = dict(cancel_cleanup_check(job, run_id))
            if retry and before.get("outcome") == "unknown":
                return {}
            check = dict(before)
            if trees:
                check["runner_trees"] = _merge_cancel_runner_trees(check.get("runner_trees", {}), trees)
            if retry:
                attempts = int(check.get("attempts", 0)) + 1
                check["attempts"] = attempts
                if attempts >= ARCHIVED_CANCEL_RETRY_LIMIT_COUNT:
                    check.update(outcome="unknown", outcome_at=time.time())
            if check != before:
                store["jobs"][job_id] = {**store["jobs"][job_id],
                                         "cancel_cleanup_checks": {**checks, run_id: check}}
                self._write_store_unlocked(store, admission)
            return deepcopy(check)

    def acknowledge_archived_cancel_cleanup(self, run_id, *, job_id, expected_check):
        """只确认已限次结案的原清理责任，保留归档轮次、进程观察和墓碑。"""
        now = time.time()
        with self._mutation_scope() as (store, admission):
            job, _error = self._parse_job(store["jobs"].get(job_id))
            if run_id in store["runs"] or job is None or run_id not in job.get("cancel_pending_run_ids", ()):
                return {}
            check = cancel_cleanup_check(job, run_id)
            if check != expected_check or check.get("outcome") != "unknown" or check.get("admin_acknowledged_at"):
                return {}
            checks = {**job["cancel_cleanup_checks"], run_id: {**check, "admin_acknowledged_at": now}}
            store["jobs"][job_id] = {**store["jobs"][job_id], "cancel_cleanup_checks": checks}
            self._write_store_unlocked(store, admission)
            return {"cleanup_outcome": "unknown", "stop_retry_attempts": check["attempts"],
                    "settled_at": now, "admin_authorized": True}

    # LLM: 仅管理员显式结清入口（runtime-stale-attempts --settle）调用；CAS 复核同一取消事实身份且仍为未确认的 waiting，
    #   结构化回执随原 run 进入终态历史。不改 claim、任务终态或其它 run；身份变化返回 False 留待重新预览。
    # 函数用途: 以管理员结清回执确认一次长期未确认的定时运行取消清理。
    def record_admin_cancel_settlement(self, run_id, *, expected, receipt) -> bool:
        with self._mutation_scope() as (store, admission):
            run, _error = self._parse_run(store["runs"].get(run_id))
            if (run is None or run.get("status") != "waiting" or not run.get("cancel_requested_at")
                    or run.get("cancel_cleanup_confirmed") is True
                    or any(run.get(key) != expected.get(key) for key in _CANCEL_CLEANUP_IDENTITY)):
                return False
            store["runs"][run_id] = {**run, "cancel_cleanup_confirmed": True,
                                     "cancel_cleanup_settlement": deepcopy(dict(receipt))}
            self._write_store_unlocked(store, admission)
        return True

    # LLM: 取消范围由原job tombstone与准确ID决定；逐id点查终态，不解析整个历史，归属仍逐次校验。
    # 函数用途: 为冷启动及重复删除取回尚待取消的准确执行，包含已归档的排队运行。
    def pending_cancellation_runs(self, *, include_review=True):
        store = self._store_snapshot(readonly=True, include_clock=False)
        runs, _errors = self._valid_runs(store)
        result = [run for run in runs if run.get('cancel_requested_at')]
        pending = {key for _identifier, job in self._cancellation_job_rows(store)
            for key in job.get('cancel_pending_run_ids', ())
            if include_review or cancel_cleanup_check(job, key).get("outcome") != "unknown"}
        if pending:
            active_ids = {row['run_id'] for row in result}
            for run_id in sorted(pending - active_ids):
                run = self.effect_run(run_id)
                if run is not None:
                    result.append(deepcopy(run))
        return result

    def pending_cancellation_run_page(self, page):
        def load_rows():
            store = self._tick_store_view(page)
            runs = store["runs"]
            return chain(
                (("", key, row, runs) for key, row in runs.items()),
                ((key, key, row, runs) for key, row in store["jobs"].items()),
            )

        if page.expired():
            return
        candidates = page.prepare_keys(load_rows, _cancellation_keys)
        if candidates is None:
            return
        if not candidates:
            page.complete_keys()
            return
        for run_id, job_id in page.consume_keys(candidates):
            store = self._tick_store_view()
            raw = store["runs"].get(run_id)
            run, _error = self._parse_run(raw)
            if not job_id:
                if (run is not None and run["run_id"] == run_id and run.get("cancel_requested_at")
                        and run.get("cancel_cleanup_confirmed") is not True):
                    yield deepcopy(run)
                continue
            parsed = next(self._cancellation_job_rows(store, job_ids=(job_id,)), None)
            if parsed is None or run_id not in parsed[1].get("cancel_pending_run_ids", ()):
                continue
            if cancel_cleanup_check(parsed[1], run_id).get("outcome") == "unknown":
                continue
            if run is not None and run.get("cancel_requested_at"):
                # 同一候选页中的原运行键负责活跃取消。
                continue
            if run is None:
                rows, errors = self._history_index.read(run_id=run_id, deadline=page.deadline)
                if not rows and errors:
                    raise SchedulerHistoryIndexPending()
                if rows:
                    run, _error = self._parse_run(rows[0], terminal=True)
            if run is not None and run["run_id"] == run_id and run["job_id"] == job_id:
                yield deepcopy(run)

    def _cancellation_job_rows(self, store, *, job_ids=None):
        """取消引用只消费同 owner 合法 job；坏记录留在原账，不授权也不阻断健康条目。"""
        jobs = store["jobs"]
        rows = jobs.items() if job_ids is None else ((key, jobs.get(key)) for key in job_ids)
        for position, (identifier, raw) in enumerate(rows):
            try:
                job, error = self._parse_job(raw)
            except (AttributeError, KeyError):
                # 嵌套旧记录的非法形状也属于该条 schema 错误，不能终止整拍派发。
                job, error = None, 'SCHEDULER_JOB_INVALID'
            if job is not None and job['job_id'] != identifier:
                job, error = None, 'SCHEDULER_JOB_ID_MISMATCH'
            if job is None:
                _LOGGER.warning('%s field=jobs entry_position=%d actual_type=%s '
                    'effect_outcome=not_started next_action=retain_invalid_record_and_repair_schema; '
                    'healthy_entries_continue=true', error or 'SCHEDULER_JOB_INVALID', position, type(raw).__name__)
                continue
            yield identifier, job

    # LLM: 原 job CAS 保存通知绑定；调用方已验证认证入口，本方法不接受任意 patch 或改来源，预留 run 不变。
    # 函数用途: 原子保存未来通知接管并增加 job 版本，保留原创建和来源审计。
    def update_notification_binding(self, job_id, binding, *, expected_version):
        normalized = normalize_notification_binding(binding)
        if normalized is None or normalized['owner'] != self.owner:
            raise SchedulerConflictError('notification owner mismatch')
        current = _now(None)
        with self._mutation_scope() as (store, admission):
            job = self._require_mutable_job(store, job_id, expected_version)
            previous = job.get('notification_binding')
            if normalized['version'] != int((previous or {}).get('version') or 0) + 1:
                raise SchedulerConflictError('notification binding version changed')
            updated = {**job, 'notification_binding': deepcopy(normalized),
                'notification_binding_history': [*(job.get('notification_binding_history') or []),
                    *([deepcopy(previous)] if previous else [])],
                'delivery': {**normalize_delivery(job.get('delivery')), 'mode': 'origin'},
                'version': int(job['version']) + 1, 'updated_at': current}
            updated = sync_definition_generations(updated, job)
            store['jobs'][job_id] = updated
            self._write_store_unlocked(store, admission, source_changed_job_ids=(job_id,))
        return deepcopy(updated)

    # LLM: 原 CAS 关闭未来并持久记录准确 active run 取消意图，已删除重复请求不新增账；运行清理由控制服务消费。
    # 函数用途: 留下监控 tombstone 和历史，取消排队并请求正在执行或等待的整树停止。
    def delete_job(
        self,
        job_id: str,
        *,
        expected_version: int | None,
        now: float | None = None,
        own_run_id: str = "",
    ) -> dict[str, object]:
        """own_run_id 是正在执行这次删除的那一轮：它不收停止请求，说完自己收口；其余轮次照旧停止。"""
        current = _now(now)
        with self._mutation_scope() as (store, admission):
            job = self._require_job(store, job_id)
            if job['status'] == 'deleted':
                if expected_version is not None and expected_version not in {job['version'], job.get('delete_expected_version')}:
                    raise SchedulerConflictError('job version changed')
                return deepcopy(job)
            job = self._require_mutable_job(store, job_id, expected_version)
            deleted = {
                **job,
                "status": "deleted",
                "deleted_at": current,
                "delete_expected_version": expected_version,
                "next_run_at": 0.0,
                "updated_at": current,
                "version": int(job["version"]) + 1,
            }
            deleted = sync_definition_generations(deleted, job, retire=True)
            store["jobs"][job_id] = deleted
            cancelled = self._cancel_waiting_runs_unlocked(store, job_id, current, "job_deleted")
            for run_id, raw in list(store['runs'].items()):
                run, _error = self._parse_run(raw)
                if (run is not None and run['job_id'] == job_id and run['status'] in {'running', 'waiting'}
                        and run_id != own_run_id):
                    store['runs'][run_id] = {**run, 'cancel_requested_at': current, 'cancel_reason': 'job_deleted'}
            # 非对象的坏 run 条目原样保留，不阻断健康计划的删除与取消意图记录。
            deleted['cancel_pending_run_ids'] = list(dict.fromkeys([*(job.get('cancel_pending_run_ids') or []),
                *(row['run_id'] for row in cancelled),
                *(key for key, row in store['runs'].items()
                  if isinstance(row, dict) and row.get('job_id') == job_id and row.get('cancel_requested_at'))]))
            self._write_store_unlocked(store, admission, history_records=cancelled, source_changed_job_ids=(job_id,))
        return deepcopy(deleted)


# LLM: run 的预留、领取与终态只写原 owner 仓库；错过周期和退避不创建第二个执行者，恢复仍服从原 claim CAS。
# 类用途: 管理定时运行的单次身份、实际开工和结果历史，修改时联测过期与交付重试。
# LLM: 可选内容投影只排除不存在的候选，规则与取消仍在原写事务重核，不缓存时间结论。
# LLM: 预留只生成原 owner 账本中的 run；候选快路不授权写入，实际预约仍遵循原锁顺序及状态复核。
# 类用途: 集中手动和到期预约，避免执行/历史操作类继续堆积预留职责。
class _SchedulerReservationOperations:
    """Public durable manual and due run reservation operations."""

    # LLM: job状态检查后在原锁内对账终态，再沿原rule/活动运行检查预留；失败不提交清理。
    # 函数用途: 手动预约前清掉已完成的旧副本，不绕过任务状态与活动车道。
    def reserve_manual_run(self, job_id: str, *, rule_id: str = "", now: float | None = None,
                           stopped=None, redo_occurrence: tuple[str, str, int] | None = None) -> dict[str, object]:
        current = _now(now)
        # 目标准入只需调度账本快照，独立资产写者无需阻塞预约；在途批次仍由读口与提交锁内各自检查。
        candidate = self._require_job(
            self._store_snapshot(readonly=True, asset_lock=False, include_clock=False), job_id,
        )
        if candidate["status"] == "deleted":
            raise SchedulerNotFoundError(f"scheduler job not found: {job_id}")
        require_current_monitor(candidate)
        with self._target_admission(candidate), self._mutation_scope(asset_lock=False) as (store, admission):
            job = self._require_job(store, job_id)
            require_current_monitor(job)
            if job["status"] == "deleted":
                raise SchedulerNotFoundError(f"scheduler job not found: {job_id}")
            if scheduler_job_thread_ids(job) != scheduler_job_thread_ids(candidate):
                raise SchedulerConflictError(
                    "预约前调度任务的目标线程已变化，未创建运行。请重新读取任务后再预约。",
                    error_code="SCHEDULER_BACKGROUND_TARGET_UNVERIFIED",
                    details={"effect_outcome": "not_started"},
                )
            self._reconcile_history_runs_unlocked(store, job_id=job_id)
            job = self._adopt_job_targets(store, job)
            if job.get("rules"):
                from .monitor_state import manual_rule
                job = manual_rule(job, rule_id, current)
            lane = str(job.get('rule_id') or '')
            history = []
            if stopped is not None:
                expected, receipt = stopped
                active = self._require_run(store, expected['run_id'])
                if (active != expected or active['job_id'] != job_id or lane and active.get('rule_id') != lane
                        or not owner_stopped_round(active)):
                    raise SchedulerConflictError("原轮已变化，请查看当前运行后再决定是否重跑。")
                from .monitor_attention import CANCEL_UNCONFIRMED_CODE
                # 用户授权释放执行车道，资源退出仍以原轮的清理回执为准。
                closed = {**active, 'cancel_cleanup_confirmed': active.get('cancel_cleanup_confirmed') is True,
                          'cancel_cleanup_settlement': receipt}
                terminal = _terminal_run_payload(closed, SchedulerRunFinish(status='unknown', error_code=CANCEL_UNCONFIRMED_CODE,
                    error_message='原轮已停止，部分操作结果未确认；已按要求开始新一轮。', reexecutable=False), now=current)
                self._record_terminal_unlocked(store, closed, terminal, now=current)
                history.append(terminal)
            if self._job_has_active_run(store, job_id, lane):
                raise SchedulerConflictError(
                    "此监控已有未结束的轮次，未预约新一轮。",
                    details={"active_rule_id": lane, "effect_outcome": "not_started",
                             "next_action": "用 execution 查看当前轮。可以等它结束；确需中止时，用 cancel，并确认停止后再预约。"},
                )
            run = _reserved_run(
                job,
                trigger="manual",
                scheduled_for=current,
                dispatch_after=current if history else current + _MANUAL_DISPATCH_DELAY_SECONDS,
                now=current,
            )
            if redo_occurrence is not None:
                from .monitor_attention import record_uncertain_decision
                original_id, channel, version = redo_occurrence
                original = self._require_mutable_job(store, job_id, version)
                changed = record_uncertain_decision(original, original_id, 'redo', now=current,
                                                    channel=channel, redo_run_id=run['run_id'])
                if changed is None:
                    raise SchedulerConflictError('原轮已不再待确认，未重做。请查看最新执行记录。')
                store['jobs'][job_id] = {**changed, 'version': version + 1}
            store["runs"][str(run["run_id"])] = run
            self._write_store_unlocked(store, admission, history_records=history)
        return deepcopy(run)

    # LLM: 空轮排除不读账本；旧副本终态由恢复在预留前对账；退避、规则与活动运行仍在原锁内重核。
    # 函数用途: 清掉历史已完成的旧活动副本后预约到期计划，无变化不重写账本。
    def reserve_due_runs(
        self,
        *,
        now: float | None = None,
        limit: int = 32,
        cheap_checks: bool = True,
        page=None,
    ) -> list[dict[str, object]]:
        return _run_bounded_asset_tick(
            self,
            "reserve_due_runs",
            lambda: self._reserve_due_runs_bounded(now=now, limit=limit, cheap_checks=cheap_checks, page=page),
        )

    def _reserve_due_runs_bounded(
        self,
        *,
        now: float | None = None,
        limit: int = 32,
        cheap_checks: bool = True,
        page=None,
    ) -> list[dict[str, object]]:
        if page is not None and page.expired():
            return []
        if page is None:
            self._advance_history_index_slice()
        if self._foreign_asset_batch_visible():
            return []
        current = _now(now)
        if (page is None or page.after is None) and not self._cheap_due_candidates_exist(now=current):
            return []
        if page is not None:
            return self._reserve_due_page(page, current=current, limit=limit)
        if not _snapshot_due_candidates_exist(self, now=current, asset_lock=False):
            return []
        from .monitor_state import due_rule_views

        committed = ()
        with self._mutation_scope(asset_lock=False) as (store, admission):
            reconciled = self._reconcile_history_runs_unlocked(store)
            active_runs = self._valid_runs(store)[0]
            jobs = sorted(
                (job for job in self._valid_jobs(store)[0] if _raw_job_due(job, current)),
                key=lambda job: (float(job["next_run_at"]), str(job["job_id"])),
            )
            views = (view for job in jobs for view in due_rule_views(job, current))
            reserved, skipped = self._reserve_due_views(store, views, active_runs, current, limit)
            if reserved or skipped or reconciled:
                reserved = self._freeze_legacy_reservations(store, reserved)
                committed = self._write_store_unlocked(store, admission, history_records=skipped)
        if committed:
            self._publish_skipped_pickup(store, committed)
        return deepcopy(reserved)

    def _reserve_due_page(self, page, *, current, limit):
        def plan_reservations(store, candidates, active_runs):
            views = self._due_job_views_page(store, candidates, current)
            # 在生成本批新 UUID 之前固定原件边界。旧排队行、重启读回的编号不能取得这份证明。
            anchor = history_source_anchor(self.history_path)
            reserved, skipped = self._reserve_due_views(
                store, views, active_runs, current, page.after.reservation_limit or limit,
                scan_started_at=page.due_scan_started_at,
            )
            if anchor is not None and anchor["stamp"][2] > _TICK_HISTORY_TAIL_MAX_BYTES:
                self._remember_history_prefix((row["run_id"] for row in chain(reserved, skipped)), anchor)
            return reserved, skipped

        return self._reserve_tick_page(
            page,
            keys_for_row=lambda job_id, row: _raw_due_rule_keys(job_id, row, current),
            candidate_job=lambda key: key[1],
            plan_reservations=plan_reservations,
        )

    def _reserve_tick_page(self, page, *, keys_for_row, candidate_job, plan_reservations):
        """先推进发现、车道检查与编码；原事务只接收当前仍相符的提交。"""
        candidates = page.prepare_keys(
            lambda: self._tick_discovery_source(page).store["jobs"].items(), keys_for_row,
        )
        if candidates is None:
            return []
        if not candidates:
            page.complete_keys()
            return []
        sweep = page.after
        if sweep.draft is None:
            if page.expired():
                return []
            if sweep.inputs is None:
                source = self._tick_discovery_source(page)
                sweep.inputs = (
                    source, source.editable_rows(),
                    self._tick_active_runs(source, {candidate_job(key) for key in candidates}),
                )
            if page.expired():
                page.resume_phase = True
                return []
            source, store, active_runs = sweep.inputs
            reserved, skipped = plan_reservations(store, page.prepared_keys(candidates), active_runs)
            sweep.inputs = None
            if not reserved and not skipped:
                page.complete_keys()
                return []
            patch = source.patch(store, {row["job_id"] for row in chain(reserved, skipped)})
            sweep.draft = _SchedulerReservationWrite(source, store, reserved, skipped, page.examined, patch)
        plan = sweep.draft
        try:
            if not page.expired() and not plan.rebased:
                latest = self._prepare_tick_rebase(plan.source, plan.patch, needed=plan.rebase_pending)
                if latest is not None:
                    source, store = latest
                    plan = sweep.draft = replace(plan, source=source, store=store, encoding=None, rebased=True)
            if plan.encoding is None and not page.expired():
                plan = sweep.draft = replace(plan, encoding=self._encode_store_write(plan.store))
            if plan.skipped and plan.history is None and not page.expired():
                plan = sweep.draft = replace(plan, history=self._prove_new_history_rows(plan.skipped))
            if page.expired():
                page.resume_phase = True
                return []
            with self._owned_store_write(asset_lock=False) as admission:
                current_source = self._current_tick_write_source(plan.source, allow_reload=plan.rebased)
                if current_source is None:
                    sweep.draft = replace(plan, rebase_pending=True)
                    page.resume_phase = True
                    return []
                if current_source is plan.source and page.expired():
                    # 首次逐字复核可能占满一片。留住草稿和核过的代次，原截止时间内不再启动索引写。
                    page.resume_phase = True
                    return []
                store, encoding, reserved = plan.store, plan.encoding, plan.reserved
                if current_source is not plan.source:
                    store = plan.patch.rebase(plan.source, current_source)
                    encoding = None
                if any('credential_targets' not in run for run in reserved):
                    store = {**store, 'jobs': dict(store['jobs'].items()), 'runs': dict(store['runs'].items())}
                    reserved = self._freeze_legacy_reservations(store, reserved)
                    encoding = None
                committed = self._write_store_unlocked(
                    store, admission, history_records=plan.skipped, prepared=encoding or self._encode_store_write(store),
                    history_proof=plan.history,
                )
        except SchedulerStoreBusyError as exc:
            if exc.error_code == "SCHEDULER_STORE_CHANGED":
                sweep.draft = None
            raise
        except SchedulerHistoryIndexPending:
            # 原候选、运行编号与编码可重用，历史来源必须重新证明。
            sweep.draft = replace(plan, history=None)
            raise
        except (OwnerQuotaExceeded, OwnerQuotaUnavailable) as exc:
            # 配额拒绝发生在历史和主账写入之前。保留未消费的键，当前扫描切为逐条提交。
            if (not plan.skipped or len({(r['job_id'], r.get('rule_id')) for r in chain(plan.skipped, plan.reserved)}) <= 1
                    or isinstance(exc, OwnerQuotaUnavailable) and exc.reason_code != "reconciliation_pending"):
                raise
            sweep.draft = None
            sweep.reservation_limit = 1
            _LOGGER.info(
                "SCHEDULER_MISFIRE_BATCH_SPLIT entries=%d error_type=%s "
                "effect_outcome=not_started next_action=retry_one_reservation_at_a_time",
                len(plan.skipped) + len(plan.reserved), type(exc).__name__,
            )
            return []
        page.examined = plan.examined
        sweep.draft = None
        page.complete_keys()
        if committed:
            self._publish_skipped_pickup(store, committed)
        return deepcopy(reserved)

    def _publish_skipped_pickup(self, store, rows):
        # 同一批预留共享 owner 和观察时刻。只认真正新增的历史，不把条件未满足或重算草稿算成迟到。
        for row in rows:
            if (not isinstance(row, Mapping) or row.get('error_code') != 'SCHEDULER_MISFIRE_GRACE_EXPIRED'
                    or row.get('trigger') != 'due' or row.get('rule_id') or row.get('owner') != self.owner):
                continue
            job_id, ended = row.get('job_id'), row.get('ended_at')
            job = store['jobs'].get(job_id) if isinstance(job_id, str) else None
            if (not isinstance(job, Mapping) or job.get('job_id') != job_id or job.get('owner') != self.owner
                    or not isinstance(job.get('schedule'), Mapping) or job['schedule'].get('kind') != 'every'
                    or job.get('rules') or not watchdog.pickup_streak(job)):
                continue
            generation = job.get('definition_generation', 1)
            if (type(generation) is int and generation > 0 and type(row.get('definition_generation')) is int
                    and generation == row['definition_generation'] and type(ended) in (int, float)
                    and 0 < ended < math.inf):
                self._publish_pickup_lag(ended)
                return

    def gateway_back_at(self) -> float:
        """这次网关是几点起来的。没有网关在跑（一次性命令）时是 0。"""
        return (self.due_index.gateway_started_at() if self.due_index is not None else None) or 0.0

    def _pickup_cutoff(self, current, scan_started_at=None):
        # 注册覆盖同库所有 owner。独立调度器只能证明正在续扫的这一轮，不能倒推此前在线。
        since = self.due_index.gateway_started_at() if self.due_index is not None else None
        if since is None:
            since = scan_started_at
        return min(since, current) if since is not None else current

    def _reserve_due_views(self, store, views, active_runs, current, limit, *, scan_started_at=None):
        from .monitor_state import condition_matches, has_own_grace, merge_rule_view

        reserved, skipped = [], []
        cutoff = self._pickup_cutoff(current, scan_started_at)
        clock_moved_at = (self.due_index.gateway_clock_moved_at() if self.due_index is not None else None) or 0
        back_at = self.gateway_back_at()
        active_jobs = {str(run["job_id"]) for run in active_runs}
        active_rules = {(str(run["job_id"]), str(run.get("rule_id") or "")) for run in active_runs}
        max_selected = max(1, int(limit or 1))
        for job in views:
            job_id = str(job["job_id"])
            rule_id = str(job.get("rule_id") or "")
            if (job_id, rule_id) in active_rules if rule_id else job_id in active_jobs:
                continue
            scheduled_for = float(job["next_run_at"])
            coalesced = dict(job.get("coalesced_occurrences") or {})
            occurrence = coalesced.pop(rule_id, None)
            grace_start = scheduled_for
            if (isinstance(occurrence, dict) and occurrence.get("scheduled_for") == scheduled_for
                    and occurrence.get("definition_generation") == definition_generation(job)):
                released = occurrence.get("released_at")
                if type(released) in (int, float) and scheduled_for <= released <= current:
                    grace_start = released
            # 宽限只计未在线或明确退避的时间。运行身份、实际迟到和排队期限仍按原时点与真实当前时间记录。
            pickup = max(cutoff, grace_start, job.get("backoff_until") or 0)
            slot = _due_pickup_slot(job, pickup, scheduled_for, grace_start, overlap=occurrence is not None)
            # 到点时网关没开，又等过了宽限：开起来后补跑一次并告诉布置的人。用户自己定过宽限的照他的来。
            # 因为连续失败还在退避的不算，那段时间开着也不会跑。
            missed = slot != scheduled_for and pickup == back_at
            make_up = missed and not has_own_grace(job)
            # 墙钟跳过的那段时间没有发生过。拨动之前到期的时点合成一轮，不逐个补跑，随后按新时间继续。
            if normalize_policy(job.get("policy"))["misfire"] == "coalesce" or scheduled_for < clock_moved_at or make_up:
                slot, pickup = scheduled_for, current
            if slot != scheduled_for:
                skipped.append(_terminal_misfire_run(job, scheduled_for=scheduled_for, now=current))
            if slot is None:
                view = _advance_after_misfire(job, current, after=pickup)
            else:
                scheduled_for = slot
                view = _advance_after_reservation(job, current, after=pickup)
                if not condition_matches(store["jobs"][job_id], job, current):
                    skipped_run = _terminal_misfire_run(job, scheduled_for=scheduled_for, now=current)
                    skipped_run.update(error_code="SCHEDULER_CONDITION_UNMET", error_message="结构化依赖未完成、过期或条件未满足")
                    skipped.append(skipped_run)
                    missed = False  # 条件不满足，网关开着也不会跑。
                else:
                    run = _reserved_run(job, trigger="due", scheduled_for=scheduled_for, dispatch_after=current, now=current)
                    if missed:
                        run["missed_until"] = back_at
                    store["runs"][str(run["run_id"])] = run
                    active_jobs.add(job_id)
                    active_rules.add((job_id, rule_id))
                    reserved.append(run)
            if "coalesced_occurrences" in job:
                view.pop("coalesced_occurrences", None)
                if coalesced:
                    view["coalesced_occurrences"] = coalesced
            if slot != job["next_run_at"] and not rule_id:
                view = record_pickup(view, job["next_run_at"], current, skipped=True, replacement=slot)
                update_attention_due(store, view, current)
            merged = merge_rule_view(store["jobs"][job_id], view)
            if missed:
                due = float(job["next_run_at"])
                merged = record_missed(merged, due, back_at, current, made_up=slot is not None,
                                       later=compute_next_run(job["schedule"], after=due))
                update_attention_due(store, merged, current)
            store["jobs"][job_id] = merged
            if len(reserved) + len(skipped) >= max_selected:
                break
        return reserved, skipped

    def _due_job_views_page(self, store, candidates, now):
        from .monitor_state import due_rule_views

        views = {}
        for _, job_id, rule_id in candidates:
            if job_id not in views:
                job, _error = self._parse_job(deepcopy(store["jobs"].get(job_id)))
                views[job_id] = (
                    {str(view.get("rule_id") or ""): view for view in due_rule_views(job, now)}
                    if job is not None and job["job_id"] == job_id and _raw_job_due(job, now) else {}
                )
            view = views[job_id].get(rule_id)
            if view is not None:
                yield view


# LLM: 执行状态与历史仍由同一 owner 账本及 claim CAS 管理；预留职责在独立组合类中，不新增存储或权限。
# 类用途: 提供原运行的队列查询、领取、执行、收尾及历史读取操作。
def round_not_started(run) -> bool:
    """这一轮的业务还没有开始，也没有往外发过东西。required_notice 在开工前即可外发，不能只看开工时间。"""
    return bool((not run.get("started_at") or (run.get("target_start") or {}).get("phase") == "not_started")
                and not run.get("pending_effects") and not run.get("effect_receipts") and run.get("reexecutable") is not False)


class _SchedulerRunOperations:
    """Public durable run claim, completion, and history operations."""

    # LLM: 便宜路径只排除仍在未来的轻量键；exclude_active_lanes可先排除被活动同车道阻挡的积压再限量，最终派发仍须原事务CAS。
    # 函数用途: 按当前时间列出排队运行，未到期的空轮可省去完整账本读取。
    def queued_runs(
        self,
        *,
        now: float | None = None,
        limit: int = 64,
        cheap_checks: bool = True,
        exclude_active_lanes: bool = False,
    ) -> list[dict[str, object]]:
        current = _now(now)
        hit = self._cheap_projection_hit()
        if hit is not None and not any(dispatch_after <= current for dispatch_after, _scheduled_for, _run_id in hit.queued_keys):
            return []
        store = self._store_snapshot(readonly=True)
        if exclude_active_lanes:
            runs, _errors = self._valid_runs(store)
            rows = _ready_job_runs(runs, current)
            return deepcopy(rows[: max(1, int(limit or 1))])
        rows: list[dict[str, object]] = []
        for raw in store["runs"].values():
            run, _error = self._parse_run(raw)
            if run is None or run["status"] != "queued":
                continue
            if float(run.get("dispatch_after") or 0.0) > current:
                continue
            rows.append(run)
        rows.sort(key=lambda run: (float(run["scheduled_for"]), str(run["run_id"])))
        return deepcopy(rows[: max(1, int(limit or 1))])

    def dispatchable_run_page(self, page, *, now):
        if page.expired():
            return
        sweep = page.after
        if sweep is None:
            hit = self._cheap_projection_hit()
            if hit is not None and not hit.queued_keys:
                return
            store = self._tick_store_view(page)
            sweep = page.after = _DispatchRunSweep(now, iter(store["runs"].items()))

        delivered = 0
        for _ in range(STORAGE_LANE_SLICE_ENTRIES):
            if page.expired() or delivered == page.limit:
                return
            if sweep.rows is not None:
                item = next(sweep.rows, None)
                if item is not None:
                    sweep.record(self, *item)
                    continue
                sweep.rows = None

            if not sweep.queued:
                page.after = None
                return
            key, lane, dispatch_after, raw = sweep.queued[0]
            if (lane in sweep.busy or sweep.admitted.get(lane, key) != key
                    or dispatch_after > now):
                sweep.advance()
                continue
            if sweep.prepared is None:
                sweep.prepared, _error = self._parse_run(deepcopy(raw) if isinstance(raw, dict) else raw)
                if sweep.prepared is None:
                    heappop(sweep.queued)
                    continue
                if page.expired():
                    return
            yield sweep.prepared
            # 消费者异常时保留当前候选，下一拍仍由原 CAS 判断能否派发。
            sweep.busy.add(lane)
            sweep.advance()
            delivered += 1
            if not sweep.queued:
                page.after = None
                return

    # LLM: 只读候选每车道一条，先排除被活动同车道阻挡的积压再限量，不能挤掉别的job或规则；最终派发仍须原事务CAS。
    # 函数用途: 按当前时间选择不互相重叠的排队候选，避免同job/同rule积压造成队首阻塞。
    def dispatchable_queued_runs(self, *, now: float | None = None, limit: int = 64, cheap_checks: bool = True) -> list[dict[str, object]]:
        return self.queued_runs(now=now, limit=limit, cheap_checks=True, exclude_active_lanes=True)

    # LLM: 只解冻选中的run，严格沿用原schema和owner验证；不复制未命中的账本行。
    # 函数用途: 从不可变快照取得一个活跃run的独立可变副本。
    def get_active_run(self, run_id: str, *, include_clock: bool = True) -> dict[str, object] | None:
        """Return one nonterminal run without exposing the mutable store object."""

        key = str(run_id or "")
        if _SCHEDULER_TICK_DEADLINE.get() is None:
            raw = self._store_snapshot(readonly=True, include_clock=False)["runs"].get(key)
        else:
            raw = self._tick_store_view()["runs"].get(key)
        # 续租时钟只对持有 claim 的运行生效；不为查询一条排队记录而合并其它运行的续租。
        if include_clock and isinstance(raw, Mapping) and raw.get("status") in {"claimed", "running"}:
            # 只复用同一份不可变原行，跨拍、换账或写时钟后重新叠合。写事务始终现读。
            family = SchedulerClaimClock.apply_renewals
            observed = step_looks.known_record(family, key)
            if observed is None or observed[0] is not raw:
                observed = raw, self._with_claim_clock({"runs": {key: raw}}, readonly=True)["runs"][key]
                step_looks.remember_record(family, key, observed)
            raw = observed[1]
        run, _error = self._parse_run(raw)
        return deepcopy(run) if run is not None else None

    def restart_handoff_run(self, run_id: str, *, deadline: float | None) -> dict[str, object] | None:
        """在交接期限内核原调度账，避免续租时钟和进程内投影锁。"""
        with locked_json_path(self.store_path, deadline_s=deadline):
            if self._foreign_asset_batch_visible():
                raise _asset_batch_pending_error()
            content = _read_store_bytes(self.store_path)
            if content is None:
                return None
            store = self._load_store_from_bytes_unlocked(content)
            run, _error = self._parse_run(store["runs"].get(run_id))
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("读取原定时运行交接证明已超过期限")
            if run is None or not self._restart_handoff_run_safe(store, run):
                return None
            return run

    def _restart_handoff_run_safe(self, store, run, *, delivery_only=False, own_claim=False) -> bool:
        # 只有原后台模型或未开工的领取可由此协议续接；原业务运行和未知运输留给原处置路径。
        if (run.get("cancel_requested_at") or run.get("pending_effects")
                or run.get("reexecutable") is False and not delivery_only):
            return False
        # 原领取者自己交回时，目标的开工事实先于调用落盘，还没开工就没有业务在跑；重启续接仍走原处置路径。
        unstarted = own_claim and (run.get("target_start") or {}).get("phase") == "not_started"
        if run["status"] == "running" and not unstarted and (run.get("execution_target") or not run.get("use_llm", True)):
            return False
        job, _error = self._parse_job(store["jobs"].get(run["job_id"]))
        if job is None:
            return False
        from .event_sources import event_run_current

        state = (job.get("event_source_state") or {}).get(run.get("rule_id")) or {}
        return event_run_current(job, run) and all(
            lease.get("run_id") != run["run_id"] or (
                not delivery_only and lease.get("kind") == "model" and lease.get("claim_epoch") == run["claim_epoch"]
                and lease.get("runner_pid") == run.get("runner_pid")
                and lease.get("runner_start_time") == run.get("runner_start_time")
            ) for lease in (state.get("active_effects") or {}).values()
        )

    def recover_background_restart_run(
        self, claim: dict, *, thread_id: str, wake_id: str, runner_pid: int, runner_start_time: str,
        unstarted_only: bool, settle: bool,
    ) -> str:
        """同一原领取已安全停车时，将它交还原队列，保留 wake 和领取 epoch。"""
        run_id = claim["run_id"]
        with self._mutation_scope(asset_lock=False) as (store, admission):
            run, _error = self._parse_run(store["runs"].get(run_id))
            if (run is None or run["job_id"] != claim["job_id"] or run["thread_id"] != thread_id
                    or run.get("wake_signal_id") != wake_id or run["claim_epoch"] != claim["claim_epoch"]):
                return "background_scheduler_run_identity_changed"
            if not self._restart_handoff_run_safe(store, run) or (unstarted_only and run["status"] == "running"):
                return "background_scheduler_effect_unsettled"
            if run["status"] == "queued" and not run.get("claim_id"):
                return ""
            if (run["status"] not in {"claimed", "running"} or not _claim_matches(run, claim["claim_id"])
                    or run.get("runner_pid") != runner_pid or run.get("runner_start_time") != runner_start_time
                    or _runner_liveness(run) != "dead"):
                return "background_scheduler_claim_changed"
            if settle:
                store["runs"][run_id] = _queued_after_dead_runner(run, now=time.time())
                self._write_store_unlocked(store, admission)
        return ""

    # LLM: 列表和详情只从同一owner权威账本投影排队、领取、运行及等待事实；不能因last_run_at为空推断没有活动运行。
    # 函数用途: 一次读取当前 owner 的全部在途定时执行，供状态展示区分排队、执行与等待后续事件。
    def active_runs_by_job(self) -> tuple[dict[str, dict[str, object]], list[str]]:
        store = self._store_snapshot(readonly=True)
        runs, errors = self._valid_runs(store)
        active: dict[str, dict[str, object]] = {}
        for run in sorted(
            runs,
            key=lambda item: (float(item.get("scheduled_for") or 0.0), str(item["run_id"])),
        ):
            if str(run.get("status") or "") not in _ACTIVE_RUN_STATUSES:
                continue
            active[str(run["job_id"])] = deepcopy(run)
        return active, errors

    # LLM: 绑定活跃 run 的唤醒信号编号；若已绑定同一编号则跳过无变化的整库重写与配额扫描。
    # 函数用途: 记录当前排队或等待中的定时运行所关联的唤醒信号编号。
    def attach_wake_signal(self, run_id: str, wake_signal_id: str) -> None:
        normalized_wake_id = str(wake_signal_id or "")
        options = {"asset_lock": False} if _SCHEDULER_TICK_DEADLINE.get() is not None else {}
        with self._mutation_scope(**options, include_clock=not options) as (store, admission):
            run = self._require_run(store, run_id)
            if run["status"] not in _ACTIVE_RUN_STATUSES:
                return
            if str(run.get("wake_signal_id") or "") == normalized_wake_id:
                return
            store["runs"][run_id] = {
                **{key: value for key, value in run.items() if key != "dispatch_reserved"},
                "wake_signal_id": normalized_wake_id,
                "dispatch_admitted": True,
                "updated_at": time.time(),
            }
            # 仅排队挂接不改到期时间、运行状态或领取时钟输入。
            keep_projection = bool(options) and run["status"] == "queued"
            if options and not keep_projection:
                store = self._with_claim_clock(store)
            self._write_store_unlocked(
                store, admission, publish_due=not keep_projection, refresh_clock=not keep_projection,
            )

    # LLM: 原owner事务先复核本run已持久终态；未命中仍按原job/claim/PID合同领取，不授第二份执行权。
    # 函数用途: 拒绝历史已完成的旧副本，再原子领取任务唯一执行权。
    def claim_run(
        self,
        run_id: str,
        *,
        lease_seconds: int,
        now: float | None = None,
        expected_queued: Mapping[str, object] | None = None,
        wake_signal_id: str | None = None,
    ) -> dict[str, object] | None:
        current = _now(now)
        history = self._dispatch_history_proof(run_id, expected_queued)
        later_due = None
        with self._mutation_scope() as (store, admission), _claim_history_scope(self):
            run = None
            if expected_queued is not None:
                run, _error = self._parse_run(store["runs"].get(run_id))
                if run is None or run["status"] != "queued" or run != expected_queued:
                    return None
            if self._reconcile_dispatch_history_unlocked(store, run_id, history):
                self._write_store_unlocked(store, admission)
                return None
            if run is None:
                run, _error = self._parse_run(store["runs"].get(run_id))
                if run is None:
                    return None
            if wake_signal_id is not None and run.get("wake_signal_id") != wake_signal_id:
                return None
            if run.get("cancel_requested_at") or run.get("dispatch_retired"):
                return None  # 原 wake 尚待清理也不能重新领取已停止或已退役的工作。
            resolved = _resolve_expired_claim(run, current)
            if resolved is None:
                return None
            fresh_queued = resolved is run and run["status"] == "queued"
            if resolved is not run:
                if resolved["status"] == "unknown":
                    return None  # 已开工的轮次先由恢复阶段核对执行账：能重来就回队列，再按同一唤醒领取。
                run = resolved
                store["runs"][run_id] = run
                # 已确认未开工且旧 runner 死亡，先提交 queued，再产生新领取 epoch。
                self._write_store_unlocked(store, admission)
            if run["status"] not in _ACTIVE_RUN_STATUSES:
                return None
            if _job_run_blocker(self, store, run) is not None:
                return None
            if 'credential_targets' not in run:
                run = self._freeze_legacy_claim(store, run)
            claim_epoch = int(run.get("claim_epoch") or 0) + 1
            claim_id = f"claim_{claim_epoch}_{uuid.uuid4().hex}"
            claimed = {
                **run,
                "status": "claimed",
                "claim_id": claim_id,
                "claim_epoch": claim_epoch,
                "claimed_at": current,
                "claim_expires_at": current + max(1, int(lease_seconds or 1)),
                # P0-4: 记录持有 claim 的进程身份(崩溃恢复判活的死亡证明来源);
                # runner_start_time 是跨平台启动指纹字符串(schedstart 统一口径), 不可读时 None。
                "runner_pid": os.getpid(),
                "runner_start_time": process_start_time(os.getpid()),
                "runner_host": tool_operation_host_id(),
                "updated_at": current,
            }
            store["runs"][run_id] = claimed
            if (self.due_index is not None and wake_signal_id and fresh_queued
                    and _SCHEDULER_TICK_DEADLINE.get() is None):
                later_due = self._write_queued_claim_unlocked(store, admission, run, claimed)
            else:
                self._write_store_unlocked(store, admission)
        if later_due is not None:
            next_due_at, confirmed_at = later_due
            try:
                self.due_index.publish_covered_later_due(
                    self.due_owner, next_due_at, confirmed_at=confirmed_at,
                    deadline=time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0,
                )
            except SchedulerDueIndexError as exc:
                cause = exc.__cause__ or exc
                contended = _due_projection_contended(exc)
                reason = "SCHEDULER_CLAIM_LATER_DUE_DEFERRED" if contended else "SCHEDULER_CLAIM_LATER_DUE_FAILED"
                _LOGGER.warning(
                    "%s error_type=%s sqlite_errorcode=%s effect_outcome=claimed prior_projection=covered "
                    "next_action=recheck_due_projection_on_next_scheduler_pass",
                    reason, type(cause).__name__, getattr(cause, "sqlite_errorcode", None), exc_info=not contended,
                )
        return deepcopy(claimed)

    def _write_queued_claim_unlocked(self, store, admission, previous, claimed) -> tuple[float, float] | None:
        """同一活动车道只把原排队到期换成领取到期，较早的可靠投影仍覆盖新账本。"""
        previous_updated_at = _positive_timestamp(store.get("updated_at"))
        prepared = self._encode_store_write(store)
        next_due = prepared.earliest_due
        release_due = float(claimed["claim_expires_at"])
        queued_due = _queued_due_at(previous, self.owner["id"], store["updated_at"])
        deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0
        projection = None
        try:
            if previous_updated_at and 0 < queued_due <= release_due and next_due > 0:
                try:
                    projection = self.due_index.owner_due_projection(self.due_owner, deadline=deadline)
                except SchedulerDueIndexError as exc:
                    if not projection_read_transient(exc.__cause__):
                        raise
                    # 覆盖核对只是只读优化：一时读不到即覆盖未知，按未覆盖随本次账本写发布，领取照常继续；
                    # 不退回排队、不让整条线程退避。读超时已用掉本片，发布另给一片。
                    deadline = max(deadline, time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0)
            covered = (projection is not None and 0 < projection[0] <= next_due
                       and projection[1] >= previous_updated_at)
            self._write_store_unlocked(
                store, admission, prepared=prepared, publish_due=not covered, due_deadline=deadline,
            )
        except (SchedulerStoreBusyError, SchedulerTickBudgetExhausted) as exc:
            raise SchedulerClaimProjectionPending() from exc
        except SchedulerDueIndexError as exc:
            # 写入期只有锁竞争可按原 wake 重试，不能把写入期的未知结果当作未开始。
            if not _due_projection_contended(exc):
                raise
            raise SchedulerClaimProjectionPending() from exc
        return (next_due, time.time()) if covered and projection[0] < next_due else None

    # LLM: 开始沿原claim CAS，事件代次必须仍有效；实际模型/运输仍需原副作用开始CAS，不能只靠这一快照。
    # 函数用途: 登记当前领取者开始工作，并拒绝已经暂停或更新的事件运行。
    def mark_run_running(
        self, run_id: str, claim_id: str, *, now: float | None = None,
        execution_root_ref: dict[str, object] | None = None,
        skill_refs: list[dict[str, str]] | None = None,
    ) -> None:
        current = _now(now)
        seed = None
        existing = self.get_active_run(run_id, include_clock=False)
        if existing and not existing.get('watchdog'):
            prior_job = self.get_job(existing['job_id'], include_deleted=True)
            key = str(existing.get('rule_id') or '')
            if key not in (prior_job.get('round_durations') or {}) and self.history_path.is_file():
                rows, errors = self._history_index.read(job_id=existing['job_id'], statuses=('done',),
                                                      limit=watchdog.HISTORY_SAMPLE_COUNT,
                                                      deadline=time.monotonic() + watchdog.EVIDENCE_DB_WAIT_SECONDS)
                if not errors:
                    seed = [row['ended_at'] - row['started_at'] for row in reversed(rows)
                            if str(row.get('rule_id') or '') == key and row.get('started_at')
                            and row['ended_at'] >= row['started_at']]
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, run_id, claim_id)
            from .event_sources import event_run_current
            if not event_run_current(self._require_job(store, run['job_id']), run):
                raise SchedulerConflictError('事件订阅已停止或更新')
            if watchdog.budget_expired(run, current):
                raise SchedulerConflictError('定时轮次已到执行时限，不能重新开工')
            from .monitor_state import record_run_start
            late = record_run_start(self, store, run, current)
            if not run.get('watchdog'):
                job = store['jobs'][run['job_id']]
                samples = job.get('round_durations') or {}
                key = str(run.get('rule_id') or '')
                if key not in samples and seed is not None:
                    store['jobs'][run['job_id']] = job = {**job, 'round_durations': {**samples, key: seed}}
                watch = watchdog.start_watch(job, run, run.get('started_at') or current, compute_next_run)
                run = {**run, 'watchdog': watch}
                if run.get('execution_target') and not run.get('started_at'):
                    run['target_start'] = {'phase': 'not_started'}
            if run.get("postcheck") and not run.get("started_at") and "execution_root_ref" not in run:
                run = {**run, "execution_root_ref": deepcopy(execution_root_ref)}
            if skill_refs is not None and not run.get('started_at'):
                run = {**run, 'skill_refs': _normalize_skill_refs(skill_refs)}
            started = float(run.get("started_at") or current)
            if run.get("run_timeout_seconds") and not run.get("run_deadline_at"):
                run = {**run, "run_deadline_at": started + run["run_timeout_seconds"]}
            store["runs"][run_id] = {
                **run,
                "status": "running",
                "started_at": started,
                "updated_at": current,
            }
            self._write_store_unlocked(store, admission)
        if late:
            self._publish_pickup_lag(current)

    # LLM: Heartbeat is a CAS on claim identity and monotonic epoch; a late old owner cannot extend a replacement.
    # 函数用途: 仅为当前 claim epoch 续租，旧 runner 的迟到心跳返回 False。
    def heartbeat_run(
        self,
        run_id: str,
        claim_id: str,
        *,
        lease_seconds: int,
        now: float | None = None,
    ) -> bool:
        current = _now(now)
        return self._renew_claim_clock(
            run_id, claim_id, expiry=current + max(1, int(lease_seconds or 1)), current=current,
        )

    # LLM: Release uses the same identity/epoch CAS as heartbeat and finish, so stale owners cannot requeue a newer claim.
    # 函数用途: 只释放当前 runner 的租约，避免旧执行者把新 epoch 退回队列。
    def release_run_claim(self, run_id: str, claim_id: str, *, now: float | None = None, expected_claim=None,
                          retired=False, heartbeat_failed=False, delivery_only=False, own_claim=False) -> bool:
        current = _now(now)
        with self._mutation_scope() as (store, admission):
            raw = store["runs"].get(run_id)
            run, _error = self._parse_run(raw)
            if (run is None or not _claim_matches(run, claim_id)
                    or expected_claim is not None and run != expected_claim or own_claim and not round_not_started(run)):
                return False
            # 到期续领退回原队列前，复用同一事务里的事件来源与在途副作用检查。
            if delivery_only and (expected_claim is None or run["status"] != "claimed" or not run.get("started_at")):
                return False
            if ((expected_claim is not None or own_claim) and not retired and run.get("started_at")
                    and not self._restart_handoff_run_safe(store, run, delivery_only=delivery_only, own_claim=own_claim)):
                return False
            # 只在原领取归还事务消耗心跳重试，普通让行、续租和换代均不计数。
            waiting = retired or bool(run.get("cancel_requested_at") and run.get("cancel_initiated_by") != "system")
            store["runs"][run_id] = {
                **run,
                "status": "waiting" if waiting else "queued",
                **({"waiting_since": current} if waiting else {}),
                **({"heartbeat_start_failures": 1} if heartbeat_failed else {}),
                **({"dispatch_retired": True} if retired else {}),
                "claim_id": "",
                "claimed_at": 0.0,
                "claim_expires_at": 0.0,
                "updated_at": current,
            }
            self._write_store_unlocked(store, admission)
        return True

    # LLM: 收回"领取后一直没开工"的原领取（两条入口同一写法）：派发对账在续租到期、无车道时立即交回（exact=True 按整行 CAS，
    #   开工与续租都使原行失配）；看门狗在开工期限后三十分钟交回仍在续租却始终没开工的领取。会话执行权由调用方先核
    #   （executor_live）：仍在或核不清时不收回，只记 start_check_at，看门狗隔一个观察窗再看，不在维护工位每拍重访同一条。
    #   首次交回队列并记 start_redispatched_at（下次领取换新 epoch）；已重派过的不回队列，原地接管这条领取（新 epoch、
    #   本进程、与 fail_unstarted 相同的 30 秒租约），调用方在同一领取上按开工超时如实结清。
    #   旧领取者之后的开工/心跳/收口按 claim epoch 失效，不需要新锁。
    # 函数用途: 收回逾期未开工的领取：首次返回排队记录，重派过的返回接管后的领取；记录已变化或执行者仍在时返回 None。
    def release_unstarted_claim(self, expected: Mapping[str, object], *, now: float,
                                executor_live: bool = False, exact: bool = False) -> dict[str, object] | None:
        key = str(expected["run_id"])
        with self._mutation_scope() as (store, admission):
            run, _error = self._parse_run(store["runs"].get(key))
            if (run is None or run["status"] != "claimed" or run.get("started_at")
                    or run.get("claim_id") != expected.get("claim_id") or exact and run != expected):
                return None
            kept = {name: value for name, value in run.items() if name != "start_check_at"}
            if executor_live:
                store["runs"][key] = {**kept, "start_check_at": now + watchdog.STALL_WINDOW_SECONDS}
                self._write_store_unlocked(store, admission)
                return None
            if run.get("start_redispatched_at"):
                epoch = int(run.get("claim_epoch") or 0) + 1
                updated = {**kept, "claim_id": f"claim_{epoch}_{uuid.uuid4().hex}", "claim_epoch": epoch,
                           "claimed_at": now, "claim_expires_at": now + 30, "runner_pid": os.getpid(),
                           "runner_start_time": process_start_time(os.getpid()), "updated_at": now}
            else:
                updated = {**kept, "status": "queued", "claim_id": "", "claimed_at": 0.0, "claim_expires_at": 0.0,
                           "start_redispatched_at": now, "updated_at": now}
            store["runs"][key] = updated
            self._write_store_unlocked(store, admission)
        return deepcopy(updated)

    # LLM: 终态必须匹配原 claim/epoch，在原 quota→锁事务移出活动 run、更新 job 并追加历史，不能由回复正文触发。
    # 函数用途: 保存准确领取者的执行结果；与 waiting 和死亡恢复共用原终态状态变更入口。
    def finish_run(
        self,
        run_id: str,
        claim_id: str,
        result: SchedulerRunFinish,
        *,
        expected_claim: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        terminal_status = result.status
        if terminal_status not in _TERMINAL_RUN_STATUSES:
            raise SchedulerConflictError(f"invalid terminal scheduler run status: {result.status}")
        current = _now(result.now)
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, run_id, claim_id)
            if watchdog.budget_expired(run, current):
                raise SchedulerConflictError('定时轮次已到执行时限，等待原轮撤权收口')
            if expected_claim is not None:
                # 开工与续租不换 claim_id；旧快照不能终结已经开工、续租或已留终态回执的运行。
                if run != expected_claim or self._history_terminal_runs(store, run_id=run_id):
                    raise SchedulerConflictError("调度领取已变化，需重新核对开工与结清状态。")
            terminal = _terminal_run_payload(self._with_notice_outcomes(store["jobs"], run), result, now=current)
            late = self._record_terminal_unlocked(store, run, terminal, now=current)
            prepared = self._encode_store_write(store) if run.get('execution_target') else None
            committed = self._write_store_unlocked(store, admission, history_records=[terminal], prepared=prepared)
        if late and committed:
            self._publish_pickup_lag(current)
        return deepcopy(terminal)

    def record_target_start(self, run_id, claim_id, target, effects, operation):
        """在实际固定的目标调用前随原 claim 撤权，旧代或已取消的调用不能越过此边界。"""
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, run_id, claim_id)
            if run.get('cancel_requested_at') or run['status'] != 'running' or watchdog.budget_expired(run, time.time()):
                raise SchedulerConflictError('本轮已停止，定时目标尚未开始')
            store['runs'][run_id] = {**run, 'target_start': {'phase': 'started', 'effects': effects,
                'operation': operation, 'definition': target['execution_definition_ref'], 'epoch': run['claim_epoch']}}
            # target_start 不改变租约或监督时间。检查仅涉及该作业时，冷读取旧代可从原账核对；
            # 首次心跳仍在原叶锁下按新代重建，刚读到的外部续租也照常写回主账。
            refresh_clock = len(store["runs"]) != 1 or not _round_checks_local_to_job(store, run["job_id"])
            self._write_store_unlocked(store, admission, prepared=self._encode_store_write(store),
                                       refresh_clock=refresh_clock)

    # LLM: 数字只来自同 run 的原模型账汇总，原 claim CAS 下存历史投影，不作为执行或授权依据。
    # 函数用途: 在投递冻结或终态前保存本次资产执行的实际模型调用数。
    def record_target_usage(self, run_id, claim_id, model_call_count):
        check_model_call_count(model_call_count)
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, run_id, claim_id)
            store['runs'][run_id] = {**run, 'model_call_count': model_call_count}
            self._write_store_unlocked(store, admission)

    def record_model_fallback(self, run_id, claim_id, profile_id):
        """仅记录本轮采用的默认档案，不覆盖用户设置或已冻结的执行策略。"""
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, run_id, claim_id)
            if run.get('cancel_requested_at') or run['status'] != 'running':
                raise SchedulerConflictError('本轮已停止，未切换监控模型')
            store['runs'][run_id] = {**run, 'model_fallback_profile_id': profile_id}
            self._write_store_unlocked(store, admission)

    @staticmethod
    def _with_notice_outcomes(jobs, run):
        """给一轮带上监控账里它的加急和转告结果：收口时随终态进历史，查询时补上之后才到的。"""
        job = jobs.get(run["job_id"])
        outcome = notice_outcomes(job).get(run["run_id"]) if isinstance(job, Mapping) else None
        return {**run, "notice_outcomes": _thaw_store_payload(outcome)} if outcome else run

    # LLM: 正常 claim、waiting 与死亡恢复共用同一终态状态变更；调用方必须先持原锁并证明自己的状态或死亡事实。
    # 函数用途: 移出活动 run 并更新原 job；历史提交仍由同一 _write_store_unlocked 事务入口执行。
    def _record_terminal_unlocked(self, store, run, terminal, *, now: float) -> bool:
        late = False
        store["runs"].pop(str(run["run_id"]), None)
        job_id = str(run["job_id"])
        job, _error = self._parse_job(store["jobs"].get(job_id))
        if job is not None:
            pending = job.get("cancel_pending_run_ids", ())
            run_id = run["run_id"]
            if terminal.get("cancel_cleanup_confirmed") is True:
                if run_id in pending:
                    job = _clear_cancel_cleanup(job, run_id)
            elif (terminal.get("cancel_cleanup_confirmed") is False and run_id not in pending
                  and (terminal.get("cancel_cleanup_settlement") or terminal.get("pending_effects"))):
                job = {**job, "cancel_pending_run_ids": [*pending, run_id]}
            if missing_monitor_model(terminal) or retired_space_monitor(terminal):
                # 在原终态事务里暂停，不给同一坏配置再预约调查或重试。旧代只能写历史。
                if job['status'] == 'active' and _current_monitor_definition(job, terminal):
                    pause = pause_for_missing_model if missing_monitor_model(terminal) else pause_for_retired_space
                    job = pause(job, terminal, now)
                    update_attention_due(store, job, now)
                store['jobs'][job_id] = job
                return False
            fallback = terminal.get('model_fallback_profile_id') or (job.get('attention') or {}).get('model_fallbacks')
            if fallback and _current_monitor_definition(job, terminal):
                job = record_model_choice(job, terminal, now)
            provider = self.interval_overlap_policy_provider
            overlap_policy = provider() if provider is not None else "backlog"
            if job.get("rules") is not None:
                from .monitor_state import finish_rule

                store["jobs"][job_id] = finish_rule(job, terminal, now, store=store,
                                                   overlap_policy=overlap_policy)
            else:
                matched = run_matches_definition(job, terminal)
                updated_job = _job_after_run(job, terminal, now=now, overlap_policy=overlap_policy)
                store["jobs"][job_id] = _apply_failure_streak_and_followups(
                    store, updated_job, terminal, now=now, matched_definition=matched
                )
            # 同一终态事务里更新需处理事项、同因计数与退避（P0-3）；提醒正文在事务外发送。
            from .monitor_attention import apply_attention
            updated = watchdog.remember_duration(store["jobs"][job_id], terminal)
            if (terminal.get('trigger') == 'due' and job.get('rules') is None
                    and job['schedule']['kind'] == 'every' and run_matches_definition(updated, terminal)):
                if terminal.get('error_code') == 'SCHEDULER_QUEUE_EXPIRED' and not terminal.get('started_at'):
                    # 旧排队轮已经为停机留痕。沿用预约器的宽限判断，只折叠启动前不可补领的时点。
                    start = self.due_index.gateway_started_at() if self.due_index is not None else None
                    pending = updated.get("next_run_at") or 0
                    replacement = None
                    if (start is not None and terminal["scheduled_for"] < pending < start <= now
                            and updated["status"] == "active" and terminal.get("misfire_policy") == "skip"
                            and not updated.get("coalesced_occurrences")):
                        replacement = _due_pickup_slot(updated, start, pending, pending, overlap=False)
                        updated["next_run_at"] = replacement or compute_next_run(updated["schedule"], after=start)
                    updated = record_pickup(updated, terminal['scheduled_for'], now, skipped=True, replacement=replacement)
                    late = True
                prior = updated
                updated = record_interval_overrun(updated, terminal, next_due=job.get('next_run_at') or 0,
                                                   now=now, shared_delay=self._shared_pickup_delay)
                late = late or (updated is not prior and 'pickup_overrun' in updated['attention'])
            automatic_stop = (terminal.get('cancel_initiated_by') == 'system' and
                              (terminal.get('cancel_cleanup_settlement') or {}).get('source') != 'owner_requested_new_round')
            updated = _pending_rounds_after(updated, terminal)
            if automatic_stop and terminal.get('cancel_reason') != watchdog.RUN_BUDGET_CODE:
                updated = register_stall(store, updated, terminal, now)
            question = ''
            if not automatic_stop and terminal['status'] == 'failed':
                updated, question = _hold_for_repair(updated, terminal, now, previous=job)
            store["jobs"][job_id] = apply_attention(updated, terminal, now=now, repair_question=question,
                frozen_notice_ids={i for batch in _notice_batches(store).values()
                                   for i in batch['members'].get(job_id, ())})
            update_attention_due(store, store["jobs"][job_id], now)
            if automatic_stop and terminal.get('cancel_reason') != watchdog.RUN_BUDGET_CODE:
                from .monitor_state import register_shared_decisions
                register_shared_decisions(store, now)
        return late

    def observe_queued_pickup(self, run_id, now):
        # 观察索引只是候选。与开工、改计划、取消共用原事务，已换代的候选不能提醒。
        with self._mutation_scope() as (store, admission):
            run = self._require_run(store, run_id)
            job = self._require_job(store, run['job_id'])
            if not run_matches_definition(job, run) or not (0 < watchdog.queued_pickup_at(run, job) <= now):
                return False
            updated = record_pickup(job, run['scheduled_for'], now, queue_stalled=True)
            store['jobs'][job['job_id']] = {**updated, 'version': job['version'] + 1}
            update_attention_due(store, updated, now)
            self._write_store_unlocked(store, admission)
        self._publish_pickup_lag(now)
        return True

    # 只改 attention 一个字段（提醒发送结果、未确认轮次裁决）；沿原变更事务与版本号，不新增锁。
    # 函数用途: 在原事务内用 update(job)->job 更新监控的 attention。
    def update_job_attention(self, job_id, update, *, expected_version: int | None = None, now=None):
        with self._mutation_scope() as (store, admission):
            job, error = self._parse_job(store["jobs"].get(job_id))
            if job is None:
                raise SchedulerNotFoundError(error or job_id)
            if expected_version is not None and job["version"] != expected_version:
                # 路由观察只适用于当时的作业版本，换代后的待发记录留给下一拍。
                return job
            changed = update(job)
            store["jobs"][job_id] = {**job, 'attention': changed.get('attention'), 'version': int(job['version']) + 1}
            update_attention_due(store, store['jobs'][job_id], _now(now))
            if store.get('health_dispatch') and len((changed.get('attention') or {}).get('notices', ())) < len(
                    (job.get('attention') or {}).get('notices', ())):
                _prune_notice_batches(store, _notice_batches(store), {})
            self._write_store_unlocked(store, admission)
            return store["jobs"][job_id]

    def freeze_owner_notice(self, route, members, now):
        """按同一目的地冻结当前批次；重投期间新到的决定随该批退避。"""
        import hashlib

        from .monitor_attention import (
            missed_text,
            monitor_name,
            monitor_ref,
            route_notice_pending,
            route_notice_retry_at,
            stall_decision_text,
        )

        with self._mutation_scope() as (store, admission):
            batches = _notice_batches(store)
            previous = batches.get(route) or {}
            legacy = batches.get('')
            if legacy and any(set(ids) & set(members.get(k, ())) for k, ids in legacy['members'].items()):
                # 仅完整同路线的旧批次可复用投递键，混合目的地的旧正文必须重组。
                if all(set(ids) <= set(members.get(k, ())) for k, ids in legacy['members'].items()):
                    previous = legacy
                del batches['']
            selected, pending = {}, {}
            for key, ids in members.items():
                job = store['jobs'].get(key) or {}
                if job.get('status') == 'deleted':
                    continue
                for row in (job.get('attention') or {}).get('notices', ()):
                    if row['notice_id'] in ids and row['status'] == 'pending' and route_notice_pending(row, route):
                        pending.setdefault(key, {})[row['notice_id']] = row

            for key, ids in previous.get('members', {}).items():
                remaining = [i for i in ids if i in pending.get(key, {})]
                if remaining:
                    selected[key] = remaining
            if selected:
                retry = max(route_notice_retry_at(pending[k][i], route) for k, ids in selected.items() for i in ids)
                if retry > now:
                    for key, rows in pending.items():
                        for row in rows.values():
                            if route_notice_retry_at(row, route) < retry:
                                if row.get('route_receipts'):
                                    row['route_receipts'].setdefault(route, {})['retry_at'] = retry
                                else:
                                    row['retry_at'] = retry
                                update_attention_due(store, store['jobs'][key], now)
                    if legacy is previous:
                        batches[route] = {**previous, 'route': route}
                    store['health_dispatch'] = {'routes': batches}
                    self._write_store_unlocked(store, admission)
                    return None
            else:
                selected = {k: due for k, rows in pending.items()
                            if (due := [i for i, row in rows.items() if max(row['created_at'], route_notice_retry_at(row, route)) <= now])}
                if selected:
                    # 旧版失读提醒已用作业级幂等键投递。按创建顺序单独冻结，保留原键、原文和其他决定。
                    _, member, notice_id = min((pending[k][i]['created_at'], k, i) for k, ids in selected.items() for i in ids)
                    if pending[member][notice_id]['event'] == 'wake_read_unavailable':
                        selected = {member: [notice_id]}
                    else:
                        selected = {k: group for k, ids in selected.items()
                                    if (group := [i for i in ids if pending[k][i]['event'] != 'wake_read_unavailable'])}
            if not selected:
                return None
            key = next(iter(selected))
            first = pending[key][selected[key][0]]
            if previous.get('members') == selected:
                item = previous['notice']
            elif first['event'] == 'wake_read_unavailable':
                item = {**first, 'dispatch_key': first.get('dispatch_key') or f"monitor-attention:{key}:{first['notice_id']}"}
            else:
                escalations, uncertain, shared, missed = [], [], [], []
                for member, ids in selected.items():
                    job = store['jobs'][member]
                    ref = f"「{monitor_name(job)}」（{monitor_ref(job)}）"
                    for i in ids:
                        row = pending[member][i]
                        if row['event'] == 'gateway_away':
                            missed.append(row)
                        elif row['event'] == 'stall_uncertain':
                            runs = row.get('run_ids') or [row['run_id']]
                            count = int(row.get('count') or len(runs))
                            uncertain.append(f"{ref}（{count} 轮，{'、'.join(runs)}）" if count > 1 else f"{ref} {runs[0]}")
                        elif row['cause_key'] == 'shared':
                            shared.append(ref)
                        elif ref not in escalations:
                            escalations.append(ref)
                identity = '|'.join(sorted(i for ids in selected.values() for i in ids))
                notice_id = hashlib.sha256(identity.encode()).hexdigest()
                item = {**first, 'notice_id': notice_id,
                        'dispatch_key': 'monitor-attention:owner:' + notice_id,
                        'text': '\n'.join(filter(None, [
                            missed_text(missed) if missed else '',
                            stall_decision_text(escalations, uncertain, shared)]))}
            frozen = {'job_id': key, 'notice': item, 'members': selected, 'route': route}
            if frozen != batches.get(route) or legacy:
                batches[route] = frozen
                store['health_dispatch'] = {'routes': batches}
                self._write_store_unlocked(store, admission)
            return frozen

    def record_owner_notice_results(self, frozen, status, now, *, expected_versions=None, member_routes=None):
        from .monitor_attention import record_notice_results

        with self._mutation_scope() as (store, admission):
            batches = _notice_batches(store)
            if batches.get(frozen['route']) != frozen:
                return
            checked_routes = {}
            for key, ids in frozen['members'].items():
                job, _ = self._parse_job(store['jobs'].get(key))
                if job is None:
                    continue
                outcome = status[key] if isinstance(status, dict) else status
                if ((outcome == 'no_route' or isinstance(status, dict)) and expected_versions is not None
                        and job['version'] != expected_versions.get(key)):
                    continue
                if expected_versions is None or job['version'] == expected_versions.get(key):
                    if member_routes is not None and key in member_routes:
                        checked_routes[key] = member_routes[key]
                    elif outcome != 'deferred' and not (job.get('delivery') or {}).get('targets'):
                        checked_routes[key] = (frozen['route'],)
                result = outcome
                if member_routes is not None and key in member_routes:
                    result = dict.fromkeys(member_routes[key])
                    result[frozen['route']] = outcome
                updated = record_notice_results(job, dict.fromkeys(ids, result), now=now)
                store['jobs'][key] = {**updated, 'version': int(job['version']) + 1}
                update_attention_due(store, updated, now)
            _prune_notice_batches(store, batches, checked_routes)
            self._write_store_unlocked(store, admission)

    @property
    def last_history_coverage(self) -> str:
        """保留历史查询覆盖说明属性。"""
        return str(getattr(self._history_index, "last_read_coverage", ""))

    # LLM: 只解码索引B+1行并沿原owner/schema校验；覆盖不足披露errors，不在读路径回填或全扫。
    # 函数用途: 保持原排序和公开签名，按有界页查询当前owner历史。
    def history(
        self,
        *,
        job_id: str = "",
        limit: int = 50,
        statuses: tuple[str, ...] | list[str] = (),
        since: float | None = None,
        until: float | None = None,
        trigger: str = "",
    ) -> tuple[list[dict[str, object]], list[str]]:
        page_limit = max(1, min(int(limit or 50), 200))
        status_tuple = tuple(str(item) for item in (statuses or ()) if str(item))
        trigger_str = str(trigger or "")
        if status_tuple or since is not None or until is not None or trigger_str:
            raw_rows, errors = self._history_index.read(
                job_id=job_id,
                limit=page_limit,
                statuses=status_tuple,
                since=since,
                until=until,
                trigger=trigger_str,
            )
        else:
            raw_rows, errors = self._history_index.read(job_id=job_id, limit=page_limit)
        status_set = set(status_tuple)
        selected = []
        for raw in raw_rows:
            run, error = self._parse_run(raw, terminal=True)
            if error:
                errors.append(error)
                continue
            if run is None or (job_id and run["job_id"] != job_id):
                continue
            if status_set and run.get("status") not in status_set:
                continue
            if trigger_str and str(run.get("trigger") or "") != trigger_str:
                continue
            ended_value = float(run.get("ended_at") or run.get("created_at") or 0.0)
            if since is not None and ended_value < float(since):
                continue
            if until is not None and ended_value > float(until):
                continue
            selected.append(run)
        selected = selected[:page_limit]
        pending_jobs = {str(run["job_id"]) for run in selected if run.get("delivery_status") == "pending"}
        finals = {}
        for pending_job in pending_jobs:  # 待重投的轮次按原 job 上记下的最终投递状态显示
            try:
                finals.update(self.get_job(pending_job, include_deleted=True).get("delivery_final") or {})
            except (SchedulerNotFoundError, SchedulerStateError):
                continue
        jobs = self._tick_store_view()["jobs"]
        # 转告在轮次收口后才有最终结果，显示时以原 job 上最新的为准。
        selected = [self._with_notice_outcomes(jobs, run) for run in selected]
        selected = [{**run, **{key: finals[run["run_id"]][key] for key in ("delivery_status", "delivery_reason")}}
                    if run.get("delivery_status") == "pending" and isinstance(finals.get(run["run_id"]), dict) else run
                    for run in selected]
        return deepcopy(selected), sorted(set(errors))

    def _advance_indexed_history(self, before, after):
        prior = self._history_maintenance_complete
        if prior is None or prior[0][0] != before or time.monotonic() >= prior[1]:
            return
        # 只推进已经证明干净的原索引，不能因连续有写入就推迟原来约定的定期复核。
        published = self._history_index.maintenance_stamp()
        if published and published[0] == after and published[1][:2] == prior[0][1][:2]:
            self._history_maintenance_complete = published, prior[1]

    # LLM: 显式维护入口保持原契约：每次恰好一批有界回填(≤256行/256KiB)，完整后才退役旧派生遗留；
    #      构造、恢复与读路径都不做；失败保留持久游标及不完整诊断，不妨碍其他原job判断。
    # 函数用途: 推进一批旧历史回填，读history/effect时不做这项工作。
    def maintain_history_index(self):
        try:
            return self._history_index.maintain(max_bytes=0, deadline=0.0)
        except (OSError, ValueError) as exc:
            return {"complete": False, "rows": 0, "bytes": 0, "error": type(exc).__name__}

    # LLM: 只供原scheduler后台拍的维护片：复用存储通道单片字节/墙钟预算(8MiB/25ms)，同一连接多批，批间释放历史锁。
    # 函数用途: 在调度后台拍内按片预算推进历史回填，不进入构造与启动恢复。
    def _advance_history_index_slice(self, *, deadline=None):
        try:
            stamp = None
            if deadline is not None:
                if time.monotonic() >= deadline:
                    return {"complete": False, "rows": 0, "bytes": 0, "deadline_exhausted": True}
                info = self._tick_history_info()
                if info is None:
                    return {"complete": True, "rows": 0, "bytes": 0}
                stamp = self._history_index.planning_stamp(info)
            cached = self._history_maintenance_complete
            if stamp is not None and cached is not None and cached[0] == stamp and time.monotonic() < cached[1]:
                return {"complete": True, "rows": 0, "bytes": 0, "cleanup_pending": False}
            result = self._history_index.maintain(
                max_bytes=STORAGE_LANE_SLICE_BYTES,
                deadline=time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0 if deadline is None else deadline,
                **({"io_deadline": deadline} if deadline is not None else {}),
            )
            if stamp is not None and result.get('complete') and not result.get('cleanup_pending'):
                published = self._history_index.maintenance_stamp()
                # maintain 自己可提交游标或退役状态，索引指纷取提交后；规范源和索引文件身份须仍匹配。
                if published and published[0] == stamp[0] and published[1][:2] == stamp[1][:2]:
                    self._history_maintenance_complete = (published, time.monotonic() + _STORE_PAYLOAD_CACHE_RECHECK_SECONDS)
            return result
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"complete": False, "rows": 0, "bytes": 0, "error": type(exc).__name__}

    # LLM: 只读健康投影不参与执行裁决；完整现读快照不取写锁，job/run 损坏均报告 degraded，读取失败标记 unavailable。
    # 函数用途: 汇总监控与活动运行数量，保留无法查询的原因，不把不可用的零计数当没有监控。
    def runtime_snapshot(self) -> dict[str, object]:
        try:
            active_jobs, paused_jobs, active_runs, errors, schedule_kinds = (
                self._runtime_snapshot_summary()
            )
        except Exception as exc:  # noqa: BLE001 - capability projection must stay read-only and bounded
            return {
                "state": "unavailable",
                "health": "unavailable",
                "active_jobs": 0,
                "paused_jobs": 0,
                "active_runs": 0,
                "load_error_codes": [type(exc).__name__],
            }
        return {
            "state": "available",
            "health": "degraded" if errors else "healthy",
            "active_jobs": active_jobs,
            "paused_jobs": paused_jobs,
            "active_runs": active_runs,
            "load_error_codes": sorted(set(errors)),
            "schedule_kinds": schedule_kinds,
        }

    # LLM: 健康读取与普通查询共用完整只读快照，不申请写锁，不用上一代缓存冒充当前状态。
    # 函数用途: 从一次原子快照汇总监控与活动运行，并保留损坏事实。
    def _runtime_snapshot_summary(self) -> tuple[int, int, int, list[str], list[str]]:
        return self._runtime_summary_from_store(self._store_snapshot(readonly=True))

    # 只读热命中经批量标记和文件代次复核后直接返回；冷读仍用根读锁排除半提交。
    # 函数用途: 读取同一代调度账本，热单记录查询只解冻所选记录。
    def _store_snapshot(
        self, *, readonly: bool = False, asset_lock: bool = True, include_clock: bool = True,
    ) -> Mapping[str, Any]:
        if readonly and asset_lock:
            warm = self._warm_readonly_snapshot(include_clock=include_clock)
            if warm is not None:
                return warm
        scope = self._asset_read_scope() if asset_lock else nullcontext()
        with scope:
            if not asset_lock and self._foreign_asset_batch_visible():
                raise _asset_batch_pending_error()
            raw = self._raw_store_snapshot(readonly=readonly)
            if not asset_lock and self._foreign_asset_batch_visible():
                raise _asset_batch_pending_error()
            return self._with_claim_clock(raw, readonly=readonly) if include_clock else raw

    def _warm_readonly_snapshot(self, *, include_clock: bool) -> Mapping[str, Any] | None:
        """在未观察到在途批量且文件代次稳定时复用不可变快照。"""
        if self._foreign_asset_batch_visible():
            return None
        stamp = self._fast_store_stat_signature()
        hit = self._store_payload_cache_hit(stamp, readonly=True)
        if hit is None or self._foreign_asset_batch_visible() or self._fast_store_stat_signature() != stamp:
            return None
        return self._with_claim_clock(hit, readonly=True) if include_clock else hit

    def _raw_store_snapshot(self, *, readonly: bool) -> Mapping[str, Any]:
        stamp = _store_payload_stamp(self.store_path)
        hit = self._store_payload_cache_hit(stamp, readonly=readonly)
        if hit is not None:
            return hit
        with getattr(self, '_store_payload_flight_lock', nullcontext()):
            cache_epoch = self._store_payload_cache_version()
            stamp = _store_payload_stamp(self.store_path)
            hit = self._store_payload_cache_hit(stamp, readonly=readonly)
            if hit is not None:
                return hit
            probe = _probe_store_bytes(self.store_path, digest=False)
            if probe is not None:
                try:
                    store = self._load_store_from_bytes_unlocked(probe.data)
                except SchedulerStateError:
                    store = None
                if store is not None and _store_stat_key(self.store_path) == probe.stat_key:
                    if readonly:
                        store = _freeze_store_payload(store)
                    self._remember_store_payload(stamp, store, len(probe.data), expected_epoch=cache_epoch)
                    return store
            store = self._load_store_unlocked(recover=False, include_clock=False)
            return _freeze_store_payload(store) if readonly else store

    # LLM: 纯函数式的账本投影(不做 I/O、不读共享状态),因此锁内锁外调用都不改变语义:
    # jobs 侧与 list_jobs(include_deleted=False) 同源同过滤,schedule 种类只看未删除 job;
    # runs 侧共用 _valid_runs；坏 run 跳过计数但错误码必须进入健康事实，不影响健康记录执行。
    # 函数用途: 从已解析的 store 字典里数出 runtime_snapshot 需要的计数与错误码。
    def _runtime_summary_from_store(
        self, store: dict[str, Any]
    ) -> tuple[int, int, int, list[str], list[str]]:
        jobs, errors = self._valid_jobs(store)
        active_jobs = sum(1 for job in jobs if job["status"] == "active")
        paused_jobs = sum(1 for job in jobs if job["status"] == "paused")
        schedule_kinds = sorted(
            {str(rule["schedule"]["kind"]) for job in jobs if job["status"] != "deleted" for rule in (job.get("rules") or [job])}
        )
        runs, run_errors = self._valid_runs(store)
        return active_jobs, paused_jobs, len(runs), errors + run_errors, schedule_kinds


# LLM: waiting是无进程claim的持久阶段；可选缓存仅提供当前内容投影，每条终态仍回原owner账本按准确run做CAS。
# 类用途: 管理模型工作片结束后、根任务仍在继续时的等待、重启对账读取和最终结算。
class _SchedulerWaitingRunOperations:
    # LLM: 统一使用2秒可信窗口/60秒重读的有界内容投影；兼容关键字不选分支，读取仍不取写锁。
    # 函数用途: 读取等待任务终态的执行，缓存未变账本的解析结果，不创建锁文件或等待写方。
    def waiting_runs(self, *, cheap_checks: bool = True) -> tuple[list[dict[str, object]], list[str]]:
        hit = self._cheap_projection_hit()
        if hit is None:
            hit = self._store_projection_unlocked(_probe_store_bytes(self.store_path))
        return [deepcopy(row) for row in hit.waiting_rows], list(hit.errors)

    def update_round_check(self, expected, watch, *, cancel_at=None):
        """心跳只续租；核对业务代次和观察游标后才可设置系统停止。"""
        key = expected['run_id']
        with self._mutation_scope() as (store, admission):
            current = store['runs'].get(key)
            fields = (*_CANCEL_CLEANUP_IDENTITY, 'started_at', 'waiting_since', 'watchdog', 'target_start',
                      'effect_policy', 'active_effects', 'effect_receipts', 'delivery_status')
            if current is None or any(expected.get(k) != current.get(k) for k in fields):
                return None
            updated = {**current, 'watchdog': watch}
            if watch.get('wake_decision') and not (current.get('watchdog') or {}).get('wake_decision'):
                from .monitor_attention import queue_wake_read_decision
                job = queue_wake_read_decision(store['jobs'][current['job_id']], current, watch['wake_decision'])
                store['jobs'][current['job_id']] = job
                update_attention_due(store, job, watch['wake_decision'])
            if cancel_at is not None:
                if current.get('cancel_requested_at'):
                    return None
                updated.update(cancel_requested_at=cancel_at, cancel_initiated_by='system',
                               cancel_reason=(watchdog.RUN_BUDGET_CODE if watchdog.budget_expired(current, cancel_at)
                                              else watchdog.STALL_CODE), cancel_cleanup_confirmed=False,
                               status='waiting', claim_id='', claim_expires_at=0,
                               waiting_since=current.get('waiting_since') or cancel_at)
            store['runs'][key] = updated
            self._write_store_unlocked(store, admission)
            return updated

    def close_stall_batch(self, now):
        with self._mutation_scope() as (store, admission):
            if close_batch(store, now):
                self._write_store_unlocked(store, admission)
                return True
            return False

    def waiting_run_id_page(self, page, *, include=None):
        if page.expired():
            return
        candidates = page.prepare_keys(
            lambda: self._tick_store_view(page)["runs"].items(),
            lambda key, row: (key,) if isinstance(row, Mapping) and (
                row.get("status") == "waiting" or (include is not None and include(row))
            ) else (),
        )
        if candidates is None:
            return
        if not candidates:
            page.complete_keys()
            return
        yield from page.consume_keys(candidates)

    # LLM: A model slice may legitimately yield after spawning durable child work. Preserve the
    # scheduler run as waiting without a live process claim; queued dispatch must never reclaim it.
    # 函数用途: 主代理已派工但任务仍未终结时，把定时执行停在等待后续事件状态而不是误记完成。
    def park_run_waiting(
        self,
        run_id: str,
        claim_id: str,
        *,
        response: str = "",
        delivery_status: str = "",
        delivery_reason: str = "",
        transcript_delivered: bool = False,
        now: float | None = None,
    ) -> dict[str, object]:
        current = _now(now)
        with self._mutation_scope() as (store, admission):
            run = self._require_claim(store, run_id, claim_id)
            waiting = {
                **run,
                "status": "waiting",
                "claim_id": "",
                "claim_expires_at": 0.0,
                "waiting_since": current,
                "response": str(response or "")[:4000],
                "delivery_status": str(delivery_status or "")[:80],
                "delivery_reason": str(delivery_reason or "")[:160],
                "updated_at": current,
            }
            if transcript_delivered:
                waiting["transcript_delivered"] = True
            else:
                waiting.pop("transcript_delivered", None)
            store["runs"][run_id] = waiting
            self._write_store_unlocked(store, admission)
        return deepcopy(waiting)

    # LLM: Only the exact waiting scheduler run may be closed without a process claim. The caller
    # must first prove the same-id durable conversation task reached a structured terminal state.
    # 函数用途: 后续生命周期或重启对账确认任务终态后，结算等待中的定时执行。
    def finish_waiting_run(
        self,
        run_id: str,
        result: SchedulerRunFinish,
        *,
        expected_waiting: Mapping[str, object] | None = None,
        expected_deleted_job: Mapping[str, object] | None = None,
        cancel_settlement: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        terminal_status = result.status
        if terminal_status not in _TERMINAL_RUN_STATUSES:
            raise SchedulerConflictError(f"invalid terminal scheduler run status: {result.status}")
        current = _now(result.now)
        bounded = _SCHEDULER_TICK_DEADLINE.get() is not None
        source = self._tick_store_source() if bounded else None
        with self._mutation_scope(source=source) as (store, admission):
            run = self._require_run(store, run_id)
            if str(run.get("status") or "") != "waiting":
                raise SchedulerConflictError("scheduler run is not waiting for task completion")
            if expected_waiting is not None and run != expected_waiting:
                raise SchedulerConflictError("定时运行的等待状态已变化，请从当前任务与取消记录重新核对。")
            if watchdog.budget_expired(run, current):
                raise SchedulerConflictError('定时轮次已到执行时限，等待原轮撤权收口')
            if cancel_settlement is not None:
                # 停止重试退避到上限后的系统结清：结清回执与终态同一事务落账，只收口取消已请求而清理仍未确认的原行。
                if not run.get("cancel_requested_at") or (run.get("cancel_cleanup_confirmed") is True
                        and run.get("cancel_initiated_by") != "system"):
                    raise SchedulerConflictError("定时运行的取消清理已确认或未请求取消，不能按未确认清理结清。")
                # 仍可能在运行的原轮次退出活动账后，由原取消墓碑继续清理。
                confirmed = (run.get('cancel_cleanup_confirmed') is True if run.get('cancel_initiated_by') == 'system'
                             else 'held_reason_code' not in cancel_settlement)
                run = {**run, "cancel_cleanup_confirmed": confirmed,
                       "cancel_cleanup_settlement": deepcopy(dict(cancel_settlement))}
            if expected_deleted_job is not None:
                job = self._require_job(store, str(run["job_id"]))
                if job["status"] != "deleted" or job != expected_deleted_job:
                    raise SchedulerConflictError("计划删除证明已变化，请重新核对原计划。")
            if bounded:
                recorded = self._history_terminal_runs(store, run_id=run_id).get(run_id)
                if recorded is not None:
                    self._apply_history_terminal_unlocked(store, run_id, recorded)
                    self._write_store_unlocked(store, admission)
                    return deepcopy(recorded)
            terminal = _terminal_run_payload(self._with_notice_outcomes(store["jobs"], run), result, now=current)
            late = self._record_terminal_unlocked(store, run, terminal, now=current)
            committed = self._write_store_unlocked(store, admission, history_records=[terminal])
        if late and committed:
            self._publish_pickup_lag(current)
        return deepcopy(terminal)


# LLM: 私有冻结节点保留JSON数组类型，不改变对外dict/list合同，也不成为新的持久事实。
# 类用途: 标记冻结前是list的调度快照节点。
class _FrozenStoreList(tuple):
    __slots__ = ()


# 只有空节点不携带账本内容；私有冻结图可共享，解冻时仍为每个位置新建容器。
_EMPTY_STORE_LIST = _FrozenStoreList()


# LLM: 只用于已经解析的私有快照，构造期间不持实例缓存锁；已有冻结内核按引用复用。
# 函数用途: 递归冻结账本，避免热读复制整份jobs和runs。
def _freeze_store_payload(value):
    if isinstance(value, MappingProxyType):
        return value
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_store_payload(item) for key, item in value.items()})
    if isinstance(value, _FrozenStoreList):
        return value
    if isinstance(value, list):
        if type(value) is list and not value:
            return _EMPTY_STORE_LIST
        return _FrozenStoreList(_freeze_store_payload(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_store_payload(item) for item in value)
    return value


# LLM: 只在所选记录或显式可变兼容入口解冻，不放宽记录校验，也不在缓存锁内遍历。
# 函数用途: 从冻结子图生成调用者独占的原生dict/list/tuple。
def _thaw_store_payload(value):
    if isinstance(value, MappingProxyType):
        return {key: _thaw_store_payload(item) for key, item in value.items()}
    if isinstance(value, _FrozenStoreList):
        return [_thaw_store_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_thaw_store_payload(item) for item in value)
    return value


@dataclass(frozen=True)
class _IdleSummary:
    generation: str | None
    has_jobs: bool
    can_idle: bool = False
    min_due: float = 0.0
    closed: bool = False


def _summarize_store_idle_eligibility(
    generation: str | None, store: Mapping[str, Any], *, closed=False,
) -> _IdleSummary:
    runs = store.get("runs") or {}
    jobs = store.get("jobs") or {}
    has_jobs = bool(jobs)
    if runs or closed and (len(jobs) > STORAGE_LANE_SLICE_ENTRIES or store.get("health_due")
                           or store.get("health_dispatch") or store.get("stall_batch")):
        return _IdleSummary(generation, has_jobs)
    min_due = math.inf
    for job in jobs.values():
        if not isinstance(job, Mapping):
            return _IdleSummary(generation, has_jobs)
        if job.get("cancel_pending_run_ids") or closed and retryable_notices(job, include_held=True):
            return _IdleSummary(generation, has_jobs)
        if job.get("status") != "active":
            continue
        if job.get("event_source") or job.get("event_source_state") or job.get("rules"):
            return _IdleSummary(generation, has_jobs)
        due = job.get("next_run_at")
        if not isinstance(due, (int, float)) or isinstance(due, bool) or not math.isfinite(due) or due <= 0:
            return _IdleSummary(generation, has_jobs)
        backoff = job.get("backoff_until")
        effective = float(due)
        if isinstance(backoff, (int, float)) and not isinstance(backoff, bool) and math.isfinite(backoff):
            effective = max(effective, float(backoff))
        if effective < min_due:
            min_due = effective
    return _IdleSummary(generation, has_jobs, True, min_due, closed)


# LLM: 集中原解析/owner校验/配额锁顺序；缓存只交换引用与代次，不因缓存缺失推断运行结束。
# 类用途: 提供调度账本读写、恢复、身份与同job活动运行检查。
class _SchedulerStoreSupport:
    """Private owner-store parsing, locking, quota admission, and validation support."""

    def _tick_source_candidate(self):
        """仅用轻量指纹淘汰旧候选；返回值仍须正式核验或写锁下 CAS。"""
        source = self._bounded_store_source
        if source is None or source.generation is None or source.store["owner"] != self.owner:
            return None
        try:
            stamp = cache_stat_signature(self.store_path.stat(follow_symlinks=False))
        except OSError:
            return None
        if source.generation != json.dumps(stamp) or self._foreign_asset_batch_visible():
            return None
        return source

    def _tick_store_source(self, *, asset_lock=True):
        """调度拍内复用一代原账本。选中记录修改前由原事务校验文件指纹。"""
        cached = self._bounded_store_source
        if cached is not None and cached.committed_generation is None:
            cached = self._tick_source_candidate()
            if (cached is not None and cached.committed_generation is None
                    and self._claim_store_generation() == cached.generation and self._bounded_store_source is cached):
                return cached
        committed = self._observed_commit(self._fast_store_stat_signature())
        if committed is not None and not self._foreign_asset_batch_visible():
            if cached is not None and cached.committed_generation is committed:
                return cached
            source = committed.tick_source()
            self._bounded_store_source = source
            self._last_tick_idle_summary = _summarize_store_idle_eligibility(source.generation, source.store)
            return source
        with self._asset_read_scope() if asset_lock else nullcontext():
            if not asset_lock and self._foreign_asset_batch_visible():
                raise _asset_batch_pending_error()
            generation = self._claim_store_generation()
            # 可信窗口冻结在读取之前；耗时读解码不能把刚写入的来源变成可跨拍的判空证明。
            trusted = generation is not None and cache_entry_trustworthy(max(json.loads(generation)[3:]))
            # 原子读取自己会核验读前后身份。解析之后仍须核对完整代次和资产门。
            content = self._planning_bytes(generation)
        # 账本解码只消费已读出的字节，原资产读锁无须覆盖耗时解析。
        store = (self._load_store_from_bytes_unlocked(content) if content is not None
                 else self._validate_store_unlocked({}, None))
        if self._foreign_asset_batch_visible():
            raise _asset_batch_pending_error()
        if self._claim_store_generation() != generation:
            raise _scheduler_store_changed()
        source = _SchedulerStoreSource(generation, _freeze_store_payload(store), content, trusted_at_read=trusted)
        self._bounded_store_source = source
        self._last_tick_idle_summary = _summarize_store_idle_eligibility(generation, store)
        return source

    def _planning_bytes(self, generation):
        if generation is None or not step_looks.in_step():
            return _read_store_bytes(self.store_path)
        path = self.store_path
        info = step_looks.entry(path)
        if info is None or json.dumps(cache_stat_signature(info)) != generation:
            step_looks.forget_file(path)

        def read(name):
            data = _read_store_bytes(Path(name))
            if data is None:
                raise _scheduler_store_changed()
            return data

        try:
            return step_looks.StepFile(path, read).read_bytes()
        except FileNotFoundError as exc:
            raise _scheduler_store_changed() from exc

    def _tick_discovery_source(self, page, *, asset_lock=False):
        """仅供候选发现；消费、执行和变更不接收页内提示。"""
        source = getattr(page, "discovery", None)
        if source is not None and source is self._bounded_store_source and source.store["owner"] == self.owner:
            return source
        return self._tick_store_source(asset_lock=asset_lock)

    def _tick_store_view(self, page=None):
        if _SCHEDULER_TICK_DEADLINE.get() is None:
            return self._store_snapshot(readonly=True, include_clock=False)
        return self._tick_discovery_source(page).store

    def _release_tick_store_source(self):
        self._bounded_store_source = None

    def _tick_active_runs(self, source, job_ids):
        runs = source.store["runs"]
        return [
            run for job_id in job_ids for key in source.job_run_ids(job_id)
            if (run := self._parse_run(runs[key])[0]) is not None
        ]

    def _same_verified_store(self, source):
        """只续用原叶锁内逐字核过或原子发表的同代快照，普通发现缓存不授予写权。"""
        if source is not self._bounded_store_source or source.write_witness is None:
            return False
        return (_verify_committed_witness(self.root, self.store_path.name, source.generation, source.write_witness)
                and self._claim_store_generation() == source.generation)

    def _check_tick_write_source(self, source):
        committed = source.committed_generation
        if committed is not None and self._active_committed_generation() is committed:
            return
        generation = self._claim_store_generation()
        if generation == source.generation and source.store["owner"] == self.owner:
            if committed is None:
                if generation is not None and cache_entry_trustworthy(max(json.loads(generation)[3:])):
                    return
                if self._same_verified_store(source):
                    return
            # 只在锁内读前、读后代次相同且正文精确相等时留下续点。旧快照不得提升为判空依据。
            if _read_store_bytes(self.store_path) == source.content and self._claim_store_generation() == generation:
                source.note_verified_write_source()
                return
        self._release_tick_store_source()
        raise _scheduler_store_changed()

    def _prepare_tick_rebase(self, source, patch, *, needed):
        """普通换代先在锁外重建草稿；提交时仍按原写锁复核。"""
        if not needed and self._claim_store_generation() == source.generation:
            return None
        current = self._tick_store_source(asset_lock=False)
        return current, patch.rebase(source, current)

    def _current_tick_write_source(self, source, *, allow_reload):
        """多片均换代时，在已准入的原事务内只收口这一批的精确增量。"""
        try:
            self._check_tick_write_source(source)
        except SchedulerStoreBusyError:
            if not allow_reload:
                return None
            current = self._tick_store_source(asset_lock=False)
            self._check_tick_write_source(current)
            return current
        return source

    # LLM: 只撤销缓存发布，不替代领域事实版本或授权；读取前捕获才能防旧flight复活。
    # 函数用途: 获取当前实例解析缓存的失效代次。
    def _store_payload_cache_version(self) -> int | None:
        lock = getattr(self, '_store_payload_cache_lock', None)
        if lock is None:
            return None
        with lock:
            return self._store_payload_cache_epoch

    @contextmanager
    def store_consumer_scope(self):
        """复用一次后台消费内的提交。最后一个消费者离开时撤掉大账本的强引用。"""
        with self._store_payload_cache_lock:
            self._store_consumers += 1
        try:
            yield
        finally:
            with self._store_payload_cache_lock:
                self._store_consumers -= 1
                published = self._committed_generation
                if (not self._store_consumers and isinstance(published, _CommittedStoreGeneration)
                        and published.stamp[2] > _STORE_PAYLOAD_CACHE_MAX_BYTES):
                    self._committed_generation = weakref.ref(published)

    def _observed_commit(self, stamp):
        # 只供只读查询和候选发现。认领、写回和结清判空仍须在原位置现核。
        return step_looks.file_look(self.store_path, (self, self._store_payload_cache_version(), stamp),
                                    self._active_committed_generation)

    def _active_committed_generation(self) -> _CommittedStoreGeneration | None:
        with self._store_payload_cache_lock:
            published = self._committed_generation
            summary = self._last_tick_idle_summary
        committed = published() if isinstance(published, weakref.ReferenceType) else published
        if committed is None:
            return None
        valid = not committed.expired() and committed.owner == self.owner
        # 结清后可能直接判空。同一时钟刻度内的等长原地写可以连 updated_at 都不动，
        # 所以对这批小账本逐字核对。核完仍查路径代次，防止打开以后又被换走。
        if valid and summary is not None and summary.closed and summary.generation == committed.generation:
            valid = _verify_committed_witness(self.root, self.store_path.name, committed.generation, (0, committed.content))
        elif valid and not cache_entry_trustworthy(max(committed.stamp[3:])):
            valid = (
                self._fast_store_stat_signature() == committed.stamp
                and _verify_committed_witness(self.root, self.store_path.name, committed.generation, committed.write_witness)
            )
        if valid:
            valid = self._claim_store_generation() == committed.generation
        with self._store_payload_cache_lock:
            if self._committed_generation is not published:
                return None
            if valid:
                return committed
            self._committed_generation = None
            source = self._bounded_store_source
            if source is not None and source.committed_generation is committed:
                self._bounded_store_source = None
            self._store_payload_cache_epoch += 1
        return None

    # LLM: 锁内只取不可变引用与代次；文件检查、必要解冻均在锁外，末尾CAS拒绝失效命中。
    # 函数用途: 为只读查询共享快照，为原写方和兼容入口提供独立可变账本。
    def _store_payload_cache_hit(self, stamp: tuple | None, *, readonly: bool = False) -> Mapping | None:
        lock = getattr(self, "_store_payload_cache_lock", None)
        if lock is None:
            return None
        with lock:
            epoch = self._store_payload_cache_epoch
        committed = self._observed_commit(stamp) if readonly else self._active_committed_generation()
        if committed is not None:
            copied = committed.frozen_store if readonly else _thaw_store_payload(committed.frozen_store)
            # 只读返回的就是刚才核过的不可变引用。只有深复制才需要在复制后再查文件。
            if copied["owner"] != self.owner or (not readonly and self._claim_store_generation() != committed.generation):
                return None
            with lock:
                valid = self._store_payload_cache_epoch == epoch
            return copied if valid else None
        if stamp is None or not cache_entry_trustworthy(stamp[3]):
            return None
        with lock:
            entry = self._cached_store_entry
            epoch = self._store_payload_cache_epoch
        if entry is None:
            return None
        cached_stamp, payload, verified_at = entry
        if (stamp != cached_stamp or payload['owner'] != self.owner
                or time.monotonic() - verified_at >= _STORE_PAYLOAD_CACHE_RECHECK_SECONDS):
            return None
        try:
            if not regular_file_exists_beneath(self.root, (self.store_path.name,)):
                return None
        except OSError:
            return None
        copied = payload if readonly else _thaw_store_payload(payload)
        if copied['owner'] != self.owner or _store_payload_stamp(self.store_path) != stamp:
            return None
        with lock:
            valid = self._store_payload_cache_epoch == epoch and self._cached_store_entry is entry
        return copied if valid else None

    # LLM: 深冻结和文件复核均在锁外；只允许读取前同代次发布，不可变旧引用在锁外释放。
    # 函数用途: 以实例代次CAS发布最多4MiB来源的深不可变解析快照。
    def _remember_store_payload(self, stamp: tuple | None, store: Mapping, byte_count: int,
                                *, expected_epoch: int | None) -> None:
        lock = getattr(self, "_store_payload_cache_lock", None)
        if (lock is None or expected_epoch is None or stamp is None
                or byte_count > _STORE_PAYLOAD_CACHE_MAX_BYTES
                or byte_count != stamp[2] or not cache_entry_trustworthy(stamp[3])):
            return
        verified_at = time.monotonic()
        copied = _freeze_store_payload(store)
        if copied.get('owner') != self.owner or _store_payload_stamp(self.store_path) != stamp:
            return
        with lock:
            if self._store_payload_cache_epoch != expected_epoch:
                return
            discarded = self._cached_store_entry
            self._cached_store_entry = (stamp, copied, verified_at)
            self._store_payload_cache_epoch += 1
        del discarded

    # LLM: 只撤销进程内副本及待发布flight，不改事实文件；大对象释放在实例锁外。
    # 函数用途: 成功写入或恢复后递增缓存代次并丢弃旧引用。
    def _invalidate_store_payload(self) -> None:
        self.__dict__["_inproc_mutation_seq"] = self.__dict__.get("_inproc_mutation_seq", 0) + 1
        lock = self.__dict__.get("_store_payload_cache_lock")
        if lock is not None:
            with lock:
                discarded = self._cached_store_entry
                discarded_committed = self._committed_generation
                self._cached_store_entry = None
                self._committed_generation = None
                self._store_payload_cache_epoch += 1
            del discarded, discarded_committed
        self._bounded_store_source = None

    # LLM: 只对原data/scheduler规范路径生效；恢复先quota→root→store，已持root的事务不递归恢复或重入quota。
    # 函数用途: 调度器独立入口自动恢复未提交资产批量，并丢弃旧内存投影。
    def _recover_pending_asset_batch(self) -> bool:
        from ..assets import asset_root_lock

        if not self._foreign_asset_batch_visible():
            return False
        home = self.root.parent.parent
        quota_options = {} if _SCHEDULER_TICK_DEADLINE.get() is None else {"blocking": False}
        with self.quota_enforcer.admission(**quota_options), asset_root_lock(home):
            pass
        self._invalidate_store_payload()
        _drop_store_projection(self.waiting_projection_cache_key())
        _drop_waiting_projection(self.waiting_projection_cache_key())
        return True

    @contextmanager
    def _readonly_asset_lock(self, home):
        from ..assets import bounded_asset_locks
        from ..assets.workspace_assets import _read_lock

        try:
            with bounded_asset_locks(time.monotonic() + _ASSET_LOCK_WAIT_SECONDS):
                with _read_lock(home, ('.asset-batch.lock',)):
                    yield
        except BlockingIOError as exc:
            raise SchedulerStoreBusyError(
                "资产事务锁繁忙，调度读取暂不可用",
                error_code="SCHEDULER_STORE_BUSY",
                details={"lock_kind": "asset_batch_read_gate", "error_type": type(exc).__name__,
                         "effect_outcome": "not_started", "next_action": "等待当前资产写入结束后重试读取"},
            ) from exc

    @contextmanager
    def _asset_read_scope(self):
        """读取在途批量只等待已存在的共享根锁，崩溃批量交后台恢复。"""
        from ..assets import asset_root_lock_held
        from ..assets.workspace_assets import _BATCH_FILE

        home = self.root.parent.parent
        if self.root.parts[-2:] != ('data', 'scheduler') or asset_root_lock_held(home):
            yield
            return
        with self._readonly_asset_lock(home):
            if regular_file_exists_beneath(home, (_BATCH_FILE,)):
                raise _asset_batch_pending_error()
            yield

    # LLM: 读路径专用：无批量文件直接返回 False；有则取根共享锁等在途写者提交（不恢复、不取写锁），
    #   锁内仍在即崩溃遗留，抛结构化 pending；在途写者已提交则丢弃旧投影并返回 True（调用方弃用旧 probe）。
    # 函数用途: 只读投影前确认资产批量已提交，绝不在读路径上恢复批量。
    def _await_committed_asset_batch(self) -> bool:
        from ..assets.workspace_assets import _BATCH_FILE

        if not self._foreign_asset_batch_visible():
            return False
        home = self.root.parent.parent
        with self._readonly_asset_lock(home):
            if regular_file_exists_beneath(home, (_BATCH_FILE,)):
                raise _asset_batch_pending_error()
        self._invalidate_store_payload()
        _drop_store_projection(self.waiting_projection_cache_key())
        _drop_waiting_projection(self.waiting_projection_cache_key())
        return True

    # LLM: 只看规范 data/scheduler 根，且本线程未持该资产根（持根者自己的在途批量不算待恢复）；只 stat 不取锁。
    # 函数用途: 判断资产根下是否存在别的事务留下的批量文件。
    def _foreign_asset_batch_visible(self) -> bool:
        from ..assets import asset_root_lock_held
        from ..assets.workspace_assets import _BATCH_FILE

        home = self.root.parent.parent
        if self.root.parts[-2:] != ('data', 'scheduler') or asset_root_lock_held(home):
            return False
        try:
            (home / _BATCH_FILE).lstat()
        except FileNotFoundError:  # absent: 没有跨事务遗留的 .asset-batch.json 时无需逐级打开目录复核。
            return False
        return regular_file_exists_beneath(home, (_BATCH_FILE,))

    # LLM: 写口：只给后台调度拍在本拍首个只读快照之前调用；整拍有界等待资产根锁，繁忙本拍跳过下一拍再试。
    # 函数用途: 由调度后台拍恢复崩溃遗留的资产批量，使本拍后续只读快照读到一致账本。
    def recover_pending_asset_batch(self) -> list[bool]:
        return _run_bounded_asset_tick(
            self,
            "recover_pending_asset_batch",
            lambda: [True] if self._recover_pending_asset_batch() else [],
        )

    # LLM: 规范调度写共享资产root锁，固定quota→root→store序；旧独立scheduler路径仍维持原锁，恢复回调不重入root。
    # 函数用途: 在读取和修改调度账本前先恢复监控事务，保护已确认的普通调度写入。
    @contextmanager
    def _owned_store_write(self, *, asset_lock=True):
        """Lock quota before the scheduler authority to keep one lock order."""

        from ..assets import asset_root_lock, asset_root_lock_held

        deadline = _SCHEDULER_TICK_DEADLINE.get()
        _check_scheduler_write_budget(deadline)
        quota_options = {} if deadline is None else {"blocking": False}
        lock_options = {} if deadline is None else {"deadline_s": deadline}
        # 历史派生投影登记在最外层，quota/资产根/账本锁全部释放后才补写（R2：写锁不跨历史索引 SQLite）。
        with deferred_history_projections(), self.quota_enforcer.admission(**quota_options) as admission, \
                ExitStack() as locks:
            home = self.root.parent.parent
            _check_scheduler_write_budget(deadline)
            if asset_lock and self.root.parts[-2:] == ('data', 'scheduler') and not asset_root_lock_held(home):
                locks.enter_context(asset_root_lock(home))
            _check_scheduler_write_budget(deadline)
            try:
                locks.enter_context(locked_json_path(self.store_path, **lock_options))
            except BlockingIOError as exc:
                if deadline is None:
                    raise
                raise SchedulerStoreBusyError(
                    "调度账本锁繁忙，本次变更尚未开始。",
                    error_code="SCHEDULER_STORE_BUSY",
                    details={"lock_kind": "scheduler_store_leaf", "effect_outcome": "not_started",
                             "next_action": "保留调度续点，退避后重新读取。"},
                ) from exc
            if not asset_lock and self._foreign_asset_batch_visible():
                raise _asset_batch_pending_error()
            # 锁前读到的覆盖提示不能用来决定是否发布这次认领。
            step_looks.forget_records(SchedulerDueIndex.owner_due_projection)
            self.__dict__["_inproc_mutation_seq"] = self.__dict__.get("_inproc_mutation_seq", 0) + 1
            try:
                yield admission
            finally:
                self.__dict__["_inproc_mutation_seq"] = self.__dict__.get("_inproc_mutation_seq", 0) + 1

    @contextmanager
    def _mutation_scope(
        self, *, asset_lock: bool = True, source: _SchedulerStoreSource | None = None,
        include_clock: bool = True,
    ) -> Iterator[tuple[dict[str, Any], OwnerQuotaAdmission]]:
        current = source
        if current is None and _SCHEDULER_TICK_DEADLINE.get() is not None:
            # 候选在锁外不消费；原叶锁内 _check_tick_write_source 仍逐次检查代次、正文和 owner。
            current = self._tick_source_candidate() or self._tick_store_source(asset_lock=asset_lock)
        with self._owned_store_write(asset_lock=asset_lock) as admission:
            if current is None:
                committed = self._active_committed_generation()
                if committed is not None:
                    store = committed.open_mutable_store()
                    if include_clock:
                        store = self._with_claim_clock(store)
                else:
                    store = self._load_store_unlocked(recover=False, include_clock=include_clock)
            else:
                self._check_tick_write_source(current)
                store = current.editable_rows()
                if include_clock:
                    store = self._with_claim_clock(store)
            yield store, admission

    def _with_claim_clock(self, store: Mapping[str, Any], *, readonly: bool = False) -> Mapping[str, Any]:
        # 缓存只保存原始 JSON，跨进程续租不会被旧缓存盖掉。
        try:
            result = self._claim_clock.apply_renewals(store)
        except (sqlite3.Error, OSError, SchedulerDueIndexError) as exc:
            raise SchedulerStateError(
                f"续租时钟不可读取（{type(exc).__name__}）",
                error_code="SCHEDULER_CLAIM_CLOCK_READ_FAILED",
                details={"sqlite_error": getattr(exc, "sqlite_errorname", None),
                         "effect_outcome": "not_started",
                         "next_action": "核对 owner 的调度续租时钟文件和 SQLite 可用性后再查"},
            ) from exc
        return _freeze_store_payload(result) if readonly else result

    def _renew_claim_clock(self, run_id: str, claim_id: str, *, expiry: float, current: float) -> bool:
        claim_id = str(claim_id or "")
        if _claim_epoch_from_id(claim_id) is None:
            return False
        clock = self._claim_clock
        later_publication = None
        tick_deadline = _SCHEDULER_TICK_DEADLINE.get()
        # 续租与发布共用单叶锁，持锁区不读历史或拿资产 root 锁。
        with self.quota_enforcer.admission() as admission, locked_json_path(self.store_path):
            if self._foreign_asset_batch_visible():
                raise _asset_batch_pending_error()
            source = self._claim_store_generation()
            if source is None:
                return False
            source = f"{_CLAIM_CLOCK_PROJECTION_PREFIX}{source}"
            old_size = clock.file_size() or 0
            raw = None
            if not old_size:
                raw = self._load_store_unlocked(recover=False, include_clock=False)
                if not self._can_renew_claim(raw, run_id, claim_id):
                    return False
                admission.check([OwnerQuotaChange(clock.path, clock.BOOTSTRAP_BYTES)])
            # 函数用途: 同一主账叶锁内合并续租，重建也须复核原领取。
            def renew(conn):
                nonlocal raw, later_publication
                previous_source = clock.current_source(conn)
                rebuilding = previous_source != source
                if rebuilding:
                    if raw is None:
                        raw = self._load_store_unlocked(recover=False, include_clock=False)
                    if not self._can_renew_claim(raw, run_id, claim_id):
                        return False
                    clock.sync(conn, source, raw, now=time.time())
                previous_due = clock.earliest(conn)
                if not clock.renew(conn, run_id, claim_id, expiry, current):
                    return False
                next_due = clock.earliest(conn)
                size = clock.logical_bytes(conn)
                # 旧库已单独保全，首写不能用旧文件的字节抵扣新库。
                if previous_source is None or size > old_size:
                    admission.check([OwnerQuotaChange(clock.path, size)], bounded_control_growth_bytes=65536)
                # 续租仍持 owner 账本叶锁，不能让其它 owner 的 SQLite 写事务长时间阻塞它。
                due_deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0
                if tick_deadline is not None:
                    due_deadline = min(due_deadline, tick_deadline)
                if self.due_index is not None and (rebuilding or not previous_due or next_due < previous_due):
                    first_due = min((due for due in (previous_due, next_due) if due > 0), default=0.0)
                    self.due_index.publish_due(self.due_owner, first_due, now=time.time(), deadline=due_deadline)
                conn.commit()
                if self.due_index is not None and next_due > previous_due:
                    # 本地续租已落盘，偏早的投影仍能唤醒原执行端。排序时间必须在持 owner 锁时记录。
                    later_publication = (next_due, time.time())
                return True

            if not clock.write_projection(renew):
                return False
        if later_publication is not None:
            started = time.monotonic()
            later_deadline = started + STORAGE_LANE_SLICE_MS / 1000.0
            if tick_deadline is not None:
                later_deadline = min(later_deadline, tick_deadline)
            if later_deadline > started:
                try:
                    self.due_index.publish_covered_later_due(
                        self.due_owner, later_publication[0],
                        confirmed_at=later_publication[1], deadline=later_deadline,
                    )
                except SchedulerDueIndexError:
                    # 独立的实际写锁或 I/O 故障仍须显式报告，不能回滚已经承诺的续租。
                    _LOGGER.warning("SCHEDULER_CLAIM_DUE_PUBLISH_DEFERRED", exc_info=True)
        return True

    def _can_renew_claim(self, store, run_id: str, claim_id: str) -> bool:
        run, _error = self._parse_run(store["runs"].get(run_id))
        return run is not None and _claim_matches(run, claim_id) and run["status"] in {"claimed", "running"}

    def replan_after_clock_moved_back(self) -> None:
        """墙钟被向后拨动后，按新时间重排仍等着旧时钟的监控。没有这种监控时不写账本。"""
        current = time.time()

        def late(store):
            pairs = ((job, _regular_plan(job, current)) for job in self._valid_jobs(store)[0] if job["status"] == "active")
            return [planned for job, planned in pairs if planned is not job]

        if not late(self._store_snapshot(readonly=True)):
            return
        with self._mutation_scope() as (store, admission):
            for job in late(store):
                store["jobs"][job["job_id"]] = {**job, "updated_at": current, "version": job["version"] + 1}
            self._write_store_unlocked(store, admission)

    def refresh_due_projection(self, expected, *, now: float, deadline: float,
                               commit_slice: float | None = None) -> float | None:
        """只重建匹配的到期提示。原账代次和运行续租在同一叶锁下复核。"""
        with scheduler_tick_deadline(deadline):
            source = self._tick_store_source(asset_lock=False)
            static, claims = _due_components(source.editable_rows(), now=now)
            if commit_slice is not None:
                # 旧账已完成一次读证，单独限制发表阶段，避免大账每片读到末尾又从头来。
                deadline = time.monotonic() + commit_slice
            _check_scheduler_write_budget(deadline)
            if source.generation is None:
                # 缺失的 owner 不建目录。并发创建先发表新投影，旧投影的比较写会失败。
                return self.due_index.publish_due(
                    self.due_owner, 0.0, now=max(time.time(), expected[1]), deadline=deadline,
                    expected_projection=expected,
                )
            with locked_json_path(self.store_path, deadline_s=deadline):
                if self._foreign_asset_batch_visible():
                    raise _asset_batch_pending_error()
                self._check_tick_write_source(source)
                renewals = self._claim_clock.apply_selected_renewals(
                    source.store["runs"], {key: row[0] for key, row in claims.items()}, deadline=deadline,
                    static_projection=(f"{_CLAIM_CLOCK_PROJECTION_PREFIX}{source.generation}", static),
                )
                lease_due = min((_positive_timestamp(renewals[key].get("claim_expires_at")) or row[1]
                                 for key, row in claims.items()), default=0.0)
                next_due = min((due for due in (static, lease_due) if due), default=0.0)
                return self.due_index.publish_due(
                    self.due_owner, next_due, now=max(time.time(), expected[1]), deadline=deadline,
                    expected_projection=expected,
                )

    def _fast_store_stat_signature(self) -> tuple[int, int, int, int, int] | None:
        try:
            st = self.store_path.stat(follow_symlinks=False)
        except FileNotFoundError:  # absent: 用户尚未创建定时任务时 store.json 不存在就是真实空账状态。
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return (-1, -1, -1, -1, -1)
        return cache_stat_signature(st)

    def _claim_store_generation(self) -> str | None:
        # 从已核实的父目录下取单链接普通文件的完整身份，避免另查路径时把两代拼在一起。
        try:
            if os.name == "posix":
                return json.dumps(cache_stat_signature(stat_regular_file_beneath(self.root, (self.store_path.name,))))
            stamp = cache_stat_signature(self.store_path.stat(follow_symlinks=False))
        except (FileNotFoundError, NoFollowPathError):  # absent: 缺失或链接均不能提供可用的调度账本代次。
            return None
        if not regular_file_exists_beneath(self.root, (self.store_path.name,)):
            return None
        return json.dumps(stamp)

    def _refresh_claim_clock(
        self, store: dict[str, Any], *, admission: OwnerQuotaAdmission | None = None, components=None,
        wait_for_clock: bool = True, round_checks=None, generation=None,
        clock_delta: _ClaimClockDelta | None = None,
    ) -> None:
        clock = self._claim_clock
        if generation is None:
            generation = self._claim_store_generation()
        if generation is None:
            return
        if round_checks is None:
            round_checks = watchdog.due_entries(store, compute_next_run)
        self._round_check_hint = (generation, round_checks[0][0] if round_checks else 0.)
        old_size = clock.file_size()
        runs = store["runs"]
        # 拍内派发要为下一笔领取保留连续的时钟代次。拍外独立排队仍按原合同省去短连接。
        in_tick = _SCHEDULER_TICK_DEADLINE.get() is not None
        if not in_tick:
            sole = _sole_unleased_run(runs)
            if (sole is not None and sole["status"] == "queued" and sole.get("claim_epoch") == 0
                    and _round_checks_local_to_job(store, sole.get("job_id"))):
                return
        if old_size is None and not (in_tick and runs):
            has_claims = bool(components[1]) if components is not None else any(
                isinstance(row, Mapping) and row.get("status") in {"claimed", "running"} for row in runs.values()
            )
            if not has_claims:
                return
        source = f"{_CLAIM_CLOCK_PROJECTION_PREFIX}{generation}"
        if not old_size:
            if admission is None:
                return  # 批量恢复不隐式新建时钟账本，旧 claim 由下一写入拍播种。
            admission.check([OwnerQuotaChange(clock.path, clock.BOOTSTRAP_BYTES)])
        # 函数用途: 只投影已提交的主账，新库无旧代次时由 sync 全量播种。
        def publish(conn):
            previous_source = clock.current_source(conn)
            if previous_source != source:
                clock.sync(
                    conn,
                    source,
                    store,
                    now=time.time(),
                    components=components,
                    round_checks=round_checks,
                    clock_delta=clock_delta,
                    # 同一 BEGIN IMMEDIATE 内已取过时钟来源，提交前没有第二个写者。
                    previous_source=previous_source,
                )
                if admission is not None:
                    size = clock.logical_bytes(conn)
                    if previous_source is None or size > (old_size or 0):
                        admission.check([OwnerQuotaChange(clock.path, size)], bounded_control_growth_bytes=65536)
            conn.commit()

        clock.write_projection(publish, timeout=None if wait_for_clock else 0.0)

    # LLM: 先恢复pending再取实例冷读门；等待后重新核对代次和stat，异常自动释放门且不缓存。
    # 函数用途: 读取校验原账本并缓存稳定代次，缺失与坏内容保留原语义。
    def _load_store_unlocked(self, *, recover: bool = True, include_clock: bool = True) -> dict[str, Any]:
        if recover:
            self._recover_pending_asset_batch()
        store = self._load_raw_store_unlocked()
        return self._with_claim_clock(store) if include_clock else store

    def _load_raw_store_unlocked(self) -> dict[str, Any]:
        stamp = _store_payload_stamp(self.store_path)
        hit = self._store_payload_cache_hit(stamp)
        if hit is not None:
            return hit
        with getattr(self, '_store_payload_flight_lock', nullcontext()):
            cache_epoch = self._store_payload_cache_version()
            stamp = _store_payload_stamp(self.store_path)
            hit = self._store_payload_cache_hit(stamp)
            if hit is not None:
                return hit
            content = _read_store_bytes(self.store_path)
            if content is None:
                return self._validate_store_unlocked({}, None)
            store = self._load_store_from_bytes_unlocked(content)
            self._remember_store_payload(stamp, store, len(content), expected_epoch=cache_epoch)
            return store

    def _load_store_from_bytes_unlocked(self, data: bytes) -> dict[str, Any]:
        """从"已经读进内存的 store.json 字节"解析,语义与 _load_store_unlocked 逐字一致。

        LLM: 缓存路径必须先拿到内容摘要再解析,若先摘要后重新读盘,解析到的字节和摘要绑定的
        字节可能不是同一份(外部原地改写窗口)→ 会缓存一份"内容摘要属于新文件、结果属于旧
        文件"的投影。这里让"读一次字节"同时供摘要和解析使用,绑定天然精确。坏 JSON/非对象/
        缺字段的处理与 read_json_object_report 同款(runtime_error_report + path),
        因此两条路径的异常语义不漂移,见 tests/test_scheduler_scan_costs.py 的一致性用例。
        """
        payload, load_error = _parse_json_object_bytes(self.store_path, data)
        return self._validate_store_unlocked(payload, load_error)

    # LLM: 只接受原 schema/owner 与对象形状；空缺账本维持初始化语义，坏内容不回落历史或其他 owner。
    # 函数用途: 校验同一代账本，给命令提供内容、schema、身份不同的稳定诊断码。
    def _validate_store_unlocked(
        self,
        payload: dict[str, Any],
        load_error: dict[str, object] | None,
    ) -> dict[str, Any]:
        return validate_scheduler_store(payload, load_error, self.owner)

    # LLM: 投影前恢复pending时弃用旧probe；其它stat/摘要及缓存判定保持，投影不授予写权。
    # 函数用途: 查找 waiting 的有界缓存，文件变化或内容变化时现读解析，错误不留脏缓存。
    def _waiting_runs_projection_unlocked(self, probe: _StoreBytesProbe | None) -> _WaitingRunsProjection:
        if self._await_committed_asset_batch():
            probe = None
        cache_key = self.waiting_projection_cache_key()
        stat_key = _store_stat_key(self.store_path)
        if stat_key is None:
            # 文件缺失/不可 stat:不能绑定任何投影,冷路径(语义: 空账本或结构化读失败)。
            _drop_waiting_projection(cache_key)
            return self._parse_waiting_projection_unlocked(None)
        usable_probe = probe if (probe is not None and probe.stat_key == stat_key) else None
        if usable_probe is not None:
            hit, stale = _lookup_waiting_projection(
                cache_key, stat_key=stat_key, digest=usable_probe.digest
            )
            if hit is not None:
                _bump_projection_stat("hit")
                return hit
            if stale:
                _bump_projection_stat("guard")
                _LOGGER.warning(
                    "scheduler waiting projection guard fallback: stat key unchanged but content "
                    "digest differs; re-parsing owner store",
                    extra={
                        "event": "scheduler_waiting_projection_guard",
                        "store_path": str(self.store_path),
                        "stat_key": stat_key,
                    },
                )
                _drop_waiting_projection(cache_key)
        return self._parse_waiting_projection_unlocked(usable_probe)

    def waiting_projection_cache_key(self) -> tuple[str, str, str, str]:
        """投影缓存键: 账本路径 + owner 身份(owner 参与逐条校验,不能跨 owner 复用)。"""
        return (
            str(self.store_path),
            str(self.owner.get("provider") or ""),
            str(self.owner.get("kind") or ""),
            str(self.owner.get("id") or ""),
        )

    # LLM: probe 与现读 stat 匹配才缓存；fallback 仍为 no-follow 完整快照，读取失败移除缓存而非返回旧结论。
    # 函数用途: 解析本次 waiting 记录，使用原有界缓存减少重复扫描，全程不取写锁。
    def _parse_waiting_projection_unlocked(
        self,
        probe: _StoreBytesProbe | None,
    ) -> _WaitingRunsProjection:
        cache_key = self.waiting_projection_cache_key()
        try:
            if probe is not None:
                store = self._load_store_from_bytes_unlocked(probe.data)
            else:
                store = self._load_store_unlocked(recover=False, include_clock=False)
            runs, errors = self._valid_runs(store)
        except Exception:
            _drop_waiting_projection(cache_key)
            raise
        rows = tuple(_select_waiting_runs(runs))
        projection = _WaitingRunsProjection(
            stat_key=probe.stat_key if probe is not None else (-1, -1, -1, -1),
            digest=probe.digest if probe is not None else "",
            rows=rows,
            errors=tuple(errors),
        )
        _bump_projection_stat("miss")
        if probe is None or len(rows) > _WAITING_PROJECTION_MAX_ROWS_COUNT:
            # 字节不可用 / 超界行数: 不缓存,退化为逐次全量解析(与改动前同,不会更差)。
            _bump_projection_stat("skip")
            return projection
        if _store_stat_key(self.store_path) != probe.stat_key:
            # 解析期间账本又被改写: 本次结论照常返回,但不写缓存(下次重新解析,不赌)。
            _bump_projection_stat("skip")
            return projection
        with _WAITING_PROJECTION_LOCK:
            _WAITING_PROJECTION_CACHE[cache_key] = projection
            _WAITING_PROJECTION_CACHE.move_to_end(cache_key)
            while len(_WAITING_PROJECTION_CACHE) > cache_capacity.resident_owners(_WAITING_PROJECTION_MAX_ENTRIES_COUNT):
                _WAITING_PROJECTION_CACHE.popitem(last=False)
        return projection

    # LLM: 回执只读原job outbox；不创建run、不改变配置版本或恢复执行，目标引用由发送层校验。
    # 函数用途: 读取一个准确运行的独立目标回执，不返回其它运行或owner内容。
    def delivery_receipts(self, run_id, *, event_key=None):
        run = self.effect_run(run_id)
        if run is None or run['owner'] != self.owner:
            raise SchedulerNotFoundError('定时运行不存在')
        job = self.get_job(run['job_id'], include_deleted=True)
        outbox = job.get('delivery_outbox', {})
        key = f'{run_id}:{event_key}' if event_key is not None else run_id
        if event_key is None and key not in outbox:
            # 兼容只有一个事件的旧只读调用；多事件必须明确指定，不能猜最新一条来授权发送。
            matches = [value for name, value in outbox.items() if name.startswith(f'{run_id}:')]
            if len(matches) > 1:
                raise SchedulerConflictError('通知运行包含多个事件，必须提供event_key')
            return deepcopy(matches[0] if matches else {})
        return deepcopy(outbox.get(key, {}))

    # LLM: quota→原store锁内只更新原运行的outbox；committed不可降级，网络运输不在锁内。
    # 函数用途: 原子保存每目标状态、整封已发回执和canonical编号，支持部分失败重投。
    def record_delivery_receipt(self, run_id, target_key, receipt, *, event_key=None):
        run = self.effect_run(run_id)
        if run is None or run['owner'] != self.owner or not isinstance(target_key, str) or not target_key:
            raise SchedulerNotFoundError('定时运行不存在')
        with self._mutation_scope() as (store, admission):
            job = self._require_job(store, run['job_id'])
            outbox = job.setdefault('delivery_outbox', {})
            outbox_key = f'{run_id}:{event_key}' if event_key is not None else run_id
            targets = outbox.setdefault(outbox_key, {})
            if targets.get(target_key, {}).get('state') == 'committed':
                return
            targets[target_key] = {**deepcopy(receipt), 'updated_at': time.time()}
            policy = run.get('delivery', {})
            expected = {spec.get('binding_id') or spec['target_kind'] for spec in policy.get('targets', [])}
            if policy.get('include_origin'):
                expected.add('origin')
            if 'planned_specs' in receipt:
                expected = set(receipt['planned_specs'])
            covered = {spec for row in targets.values() for spec in row.get('specs', [])}
            fallback_complete = policy.get('mode') == 'fallback_on_failure' and any(row.get('state') == 'committed' for row in targets.values())
            if fallback_complete or expected <= covered and all(row.get('state') == 'committed' for row in targets.values()):
                for row in targets.values():
                    row['run_delivery_complete'] = True
                    if fallback_complete and row.get('state') != 'committed' and not row.get('external_sent'):
                        row['state'] = 'superseded'
            _compact_delivery_outbox(outbox, outbox_key)
            store['jobs'][run['job_id']] = job
            self._write_store_unlocked(store, admission)

    # LLM: 原quota→原store锁→历史锁追加/索引→原子store顺序不变；源先落盘，投影中止由游标回放。
    # 函数用途: 持久化当前owner账本与可重建的有界历史查询投影。
    def _encode_store_write(self, store):
        return self._prepare_store_write_unlocked(store, update_timestamp=True)

    def _prepare_store_write_unlocked(
        self, store: dict[str, Any], *, update_timestamp: bool
    ) -> _SchedulerStoreEncoding:
        if update_timestamp:
            now = store["updated_at"] = time.time()
        else:
            now = float(store["updated_at"])
        jobs_map = store.get("jobs")
        runs_map = store.get("runs")
        committed = jobs_map.base_state if isinstance(jobs_map, _TrackedTable) else None
        can_reuse = (
            committed is not None
            and isinstance(runs_map, _TrackedTable)
            and runs_map.base_state is committed
            and store.get("owner") == committed.owner
        )
        if can_reuse:
            changed_jobs = jobs_map.changed_keys()
            changed_runs = runs_map.changed_keys()
            text, next_encoding = committed.encoding_state.encode_incremental(
                store, changed_jobs=changed_jobs, changed_runs=changed_runs
            )
            prev_source = f"{_CLAIM_CLOCK_PROJECTION_PREFIX}{committed.generation}"
            due_input = _DueIncrementalInput(
                prior_state=committed.due_state,
                changed_jobs=changed_jobs,
                changed_runs=changed_runs,
                previous_source=prev_source,
            )
        else:
            changed_jobs = set()
            changed_runs = set()
            text, next_encoding = _LedgerEncodingState.encode_full(store)
            due_input = _DueIncrementalInput(
                prior_state=None,
                changed_jobs=changed_jobs,
                changed_runs=changed_runs,
                previous_source=None,
            )
        data = _store_text_bytes(text)
        components = _due_components(store, now=now, incremental_input=due_input)
        bundle = _PreparedLedgerCommit(
            base_generation=committed if can_reuse else None,
            changed_jobs=changed_jobs,
            changed_runs=changed_runs,
            encoding_state=next_encoding,
            due_state=due_input.next_state,
            clock_delta=due_input.clock_delta,
        )
        return _SchedulerStoreEncoding(
            text,
            data,
            components,
            due_input.round_checks,
            claim_due=due_input.claim_due,
            commit_bundle=bundle,
        )

    def _carry_recovery_absence(self, bundle, committed):
        """只沿本次提交未改变的历史匹配条件移交阴性结果。历史、索引与期限仍由恢复页现查。"""
        previous = self._recovery_history_absent
        base = bundle.base_generation
        if (not previous or base is None or previous[0][0] != base.generation
                or len(bundle.changed_runs) > STORAGE_LANE_SLICE_ENTRIES):
            return
        (_, stamp, proof), known = previous
        for key in bundle.changed_runs:
            if key not in known:
                continue
            old = base.due_state.run_parsed.get(key)
            new = committed.due_state.run_parsed.get(key)
            # 只有两边都是已校验的活跃记录才不涉及旧版 unknown 的代次匹配。
            if (old is None or new is None or old["run_id"] != key
                    or any(old.get(k) != new.get(k) for k in ("run_id", "job_id", "thread_id", "origin_thread_id"))):
                return
        self._recovery_history_absent = (committed.generation, stamp, proof), known

    def _install_committed_generation_unlocked(
        self, store: dict[str, Any], prepared: _SchedulerStoreEncoding, *, closed=False,
    ) -> str | None:
        generation = self._claim_store_generation()
        bundle = prepared.commit_bundle
        if (
            generation is None
            or bundle is None
            or bundle.due_state is None
            or store.get("owner") != self.owner
            or not isinstance(store.get("jobs"), dict)
            or not isinstance(store.get("runs"), dict)
        ):
            self._invalidate_store_payload()
            return generation
        stamp = tuple(json.loads(generation))
        if stamp[2] != len(prepared.data):
            self._invalidate_store_payload()
            return generation
        jobs_map = store["jobs"]
        runs_map = store["runs"]
        if bundle.base_generation is None:
            frozen = _freeze_store_payload(store)
        else:
            base = bundle.base_generation.frozen_store
            top = {key: _freeze_store_payload(value) for key, value in store.items() if key not in ("jobs", "runs")}
            for name, changed in (("jobs", bundle.changed_jobs), ("runs", bundle.changed_runs)):
                if not changed:
                    top[name] = base[name]
                    continue
                rows = base[name].copy()
                table = store[name]
                for key in changed:
                    if key in table:
                        rows[key] = _freeze_store_payload(table.peek(key))
                    else:
                        rows.pop(key, None)
                top[name] = MappingProxyType(rows)
            frozen = MappingProxyType(top)
        committed = _CommittedStoreGeneration(
            stamp=stamp, generation=generation, frozen_store=frozen, content=prepared.data,
            encoding_state=bundle.encoding_state, due_state=bundle.due_state,
            write_witness=_store_write_witness(prepared.data, store),
            verified_at=time.monotonic(),
        )
        if isinstance(jobs_map, _TrackedTable):
            jobs_map.mark_committed(frozen["jobs"], committed)
        if isinstance(runs_map, _TrackedTable):
            runs_map.mark_committed(frozen["runs"], committed, committed.due_state.runs_by_job)
        self._carry_recovery_absence(bundle, committed)
        # 只把本次确实写过终态、且一页可以查清的结果交给下一拍，大账继续按原游标推进。
        summary = (_summarize_store_idle_eligibility(generation, frozen, closed=True)
                   if closed and stamp[2] <= _STORE_PAYLOAD_CACHE_MAX_BYTES else None)
        tick_source = committed.tick_source() if _SCHEDULER_TICK_DEADLINE.get() is not None else None
        with self._store_payload_cache_lock:
            discarded = self._cached_store_entry, self._committed_generation, self._bounded_store_source
            self._cached_store_entry = None
            # 大账本只在执行期间保留。原事务仍持有草稿时可借用同代基座，仓库不延长其寿命。
            self._committed_generation = (
                committed if stamp[2] <= _STORE_PAYLOAD_CACHE_MAX_BYTES or self._store_consumers
                else weakref.ref(committed)
            )
            self._bounded_store_source = tick_source
            self._last_tick_idle_summary = summary
            self._store_payload_cache_epoch += 1
        del discarded
        return generation

    def _shared_pickup_delay(self, since, now):
        window = self.due_index.gateway_pickups() if self.due_index is not None else None
        return window is not None and window.overlaps(since, now)

    def _publish_pickup_lag(self, now):
        # 只有本次提交的迟到事实才在释放 owner 写锁后交给网关；失败的草稿和旧历史均不重放。
        if self.due_index is not None and now and (pressure := self.due_index.gateway_pickups()):
            owner = self.due_owner
            pressure.observe((owner["provider"], owner["kind"], owner["id"]), now)

    def _write_store_unlocked(
        self,
        store: dict[str, Any],
        admission: OwnerQuotaAdmission,
        *,
        history_records: list[dict[str, object]] | None = None,
        start_history: bool = False,
        bounded_control_growth_bytes: int = 65536,
        source_changed_job_ids: tuple[str, ...] = (),
        prepared: _SchedulerStoreEncoding | None = None,
        history_proof: tuple | None = None,
        publish_due: bool = True,
        refresh_clock: bool = True,
        due_deadline: float | None = None,
    ) -> list[dict[str, object]]:
        if prepared is None:
            store["updated_at"] = time.time()
        deadline = _SCHEDULER_TICK_DEADLINE.get()
        if deadline is not None and history_records and history_proof is None:
            history_proof = self._prove_new_history_rows(history_records)
        if history_proof is None:
            history_rows = self._new_history_rows_unlocked(history_records or [])
        else:
            history_source, history_rows = history_proof
            if _history_file_stamp(self.history_path) != history_source:
                raise SchedulerHistoryIndexPending()
        if prepared is None:
            prepared = self._prepare_store_write_unlocked(store, update_timestamp=False)
        store_blob, store_bytes = prepared.text, prepared.data
        history_blob = "".join(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in history_rows
        )
        changes = [OwnerQuotaChange(self.store_path, len(store_bytes))]
        # 本版本首次写 store.json 前留一份升级前字节原像(只写一次，计入配额)。
        preimage = self.root / STORE_PREIMAGE_NAME
        preimage_pending = (not getattr(self, "_store_preimage_ready", False) and not preimage.exists()
                            and self.store_path.exists())
        if preimage_pending:
            changes.append(OwnerQuotaChange(preimage, self.store_path.stat().st_size))
        if history_blob or start_history:
            changes.append(
                OwnerQuotaChange(
                    self.history_path,
                    len(history_blob.encode("utf-8")),
                    append=True,
                )
            )
        admission.check(changes, bounded_control_growth_bytes=bounded_control_growth_bytes)
        if start_history:
            self._start_history_for_new_store()
        # The SQLite row is a wake-up projection, not job authority.  Publish it
        # before the owner ledger so a failed index update cannot return a false
        # "scheduled" success; a stale projection from a later owner-write
        # failure is harmless because execution always revalidates store.json.
        if publish_due and self.due_index is not None:
            self._sync_due_index_unlocked(
                store, refresh_clock=False, prepared_due=prepared.earliest_due,
                due_deadline=due_deadline,
            )
        source_jobs = [store['jobs'].get(job_id) for job_id in source_changed_job_ids]
        source_changed = self.due_index is not None and any(job and job.get('event_source_state') for job in source_jobs)
        if source_changed:
            source_changed = self.due_index.prepare_source_jobs(self.due_owner, source_jobs, job_ids=source_changed_job_ids)
        if history_rows:
            # 历史账本是宿主数据：私有追加（0600 文件、0700 目录），内容逐字节不变（pw2）。
            try:
                if deadline is None:
                    self._history_index.append(history_rows)
                else:
                    self._history_index.append(
                        history_rows, deadline=deadline, source_proof=history_proof,
                    )
            except SchedulerHistorySourceChanged as exc:
                raise SchedulerHistoryIndexPending() from exc
            self._history_source_seen = True
            note_history_change(self.history_path)
        if preimage_pending:
            capture_store_preimage(self.root)
        self._store_preimage_ready = True
        write_text_file_atomic_unlocked(self.store_path, store_blob)
        closed = (len(history_rows) == 1 and history_rows[0]["status"] == "done"
                  and history_rows[0].get("delivery_status") != "pending")
        generation = self._install_committed_generation_unlocked(store, prepared, closed=closed)
        clock_delta = prepared.commit_bundle.clock_delta if prepared.commit_bundle is not None else None
        # 拍内派发可省全局投影，不能让本地续租时钟和监督提示落后一代。
        if refresh_clock or not publish_due:
            try:
                self._refresh_claim_clock(
                    store, admission=admission, components=prepared.components,
                    round_checks=prepared.round_checks,
                    # 同一原账叶锁内只取一次提交后的指纹；不合并续租时钟的读写。
                    wait_for_clock=False, generation=generation, clock_delta=clock_delta,
                )
            except (OSError, sqlite3.Error, SchedulerDueIndexError, OwnerQuotaExceeded, OwnerQuotaUnavailable, ToolCancelled) as exc:
                # 主账已提交。辅助时钟不等待其他 SQLite 写者，下次续租按当前身份修复。
                cause = exc.__cause__ if isinstance(exc, SchedulerDueIndexError) and exc.__cause__ else exc
                contended = _sqlite_lock_contended(cause) or (
                    isinstance(cause, BlockingIOError) and cause.errno in (errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK)
                )
                _LOGGER.log(
                    logging.DEBUG if contended else logging.WARNING,
                    "SCHEDULER_CLAIM_CLOCK_SYNC_DEFERRED reason=%s error_type=%s sqlite_errorcode=%s errno=%s "
                    "effect_outcome=store_committed next_action=recheck_generation_on_renewal",
                    "lock_contended" if contended else "sync_failed", type(cause).__name__,
                    getattr(cause, "sqlite_errorcode", None), getattr(cause, "errno", None), exc_info=not contended,
                )
        if source_changed:
            try:
                self.due_index.settle_source_jobs(self.due_owner, source_changed_job_ids, source_jobs)
            except (OSError, sqlite3.Error):
                # 规范提交已成功；旧路由最多导致额外核验，不能倒称订阅写入失败。
                logging.getLogger(__name__).warning('SCHEDULER_SOURCE_PROJECTION_RETIRE_DEFERRED')
        for row in history_rows:
            if row.get("error_code") in ("SCHEDULER_MISFIRE_GRACE_EXPIRED", "SCHEDULER_QUEUE_EXPIRED"):
                _LOGGER.info("SCHEDULER_SLOT_SKIPPED reason_code=%s scheduled_for=%s ended_at=%s",
                             row["error_code"], row["scheduled_for"], row["ended_at"])
        return history_rows

    def _sync_due_index_unlocked(
        self, store: dict[str, Any], *, refresh_clock: bool = True, prepared_due: float | None = None,
        due_deadline: float | None = None,
    ) -> None:
        if refresh_clock:
            self._refresh_claim_clock(store)
        if self.due_index is not None:
            deadline = _SCHEDULER_TICK_DEADLINE.get()
            if due_deadline is not None:
                deadline = due_deadline if deadline is None else min(deadline, due_deadline)
            _check_scheduler_write_budget(deadline)
            options = {} if deadline is None else {"deadline": deadline}
            try:
                if prepared_due is None:
                    self.due_index.sync_owner(self.due_owner, store, **options)
                else:
                    self.due_index.publish_due(self.due_owner, prepared_due, now=time.time(), **options)
            except SchedulerDueIndexError as exc:
                cause = exc.__cause__
                if isinstance(cause, BlockingIOError):
                    _check_scheduler_write_budget(deadline)
                if (deadline is None and prepared_due is not None and _due_projection_contended(exc)
                        and self._published_due_covers(prepared_due)):
                    return
                if deadline is None or not _sqlite_lock_contended(cause):
                    raise
                raise SchedulerStoreBusyError(
                    "全局调度到期索引写锁繁忙，原 owner 账本尚未写入。",
                    error_code="SCHEDULER_STORE_BUSY",
                    details={"lock_kind": "due_projection_sqlite", "effect_outcome": "not_started",
                             "next_action": "保留原调度续点，待全局到期索引写锁释放后重试。"},
                ) from exc

    # LLM: 索引只负责叫醒，执行前总按主账重新核对（与 _write_queued_claim_unlocked 的覆盖口径相同）：已发表的提示不晚于新的
    #   到期时间就不会漏醒，主账照写；提示到点后，到期车道按主账重算并补上索引。没有提示、提示更晚或读不到时不算覆盖。
    #   只用于正在执行的轮次（没有调度拍期限）：拍内写入仍按原样推迟，下一拍重试，不丢。
    # 函数用途: 索引正忙写不进时，判断留着旧提示是否仍能按时叫醒本户。
    def _published_due_covers(self, next_due: float) -> bool:
        try:
            published = self.due_index.owner_due_projection(
                self.due_owner, deadline=time.monotonic() + STORAGE_LANE_SLICE_MS / 1000.0)
        except SchedulerDueIndexError:  # keep: 读不到旧提示就证明不了覆盖，调用方照原样报告这次写入被拒绝
            return False
        return published is not None and (next_due <= 0 or 0 < published[0] <= next_due)

    # LLM: 只读遍历本代不可变账本，坏行仍隔离披露；不修改来源或提供运行终态证明。
    # 函数用途: 汇总当前owner计划和run的损坏诊断。
    def corruption_report(self) -> dict[str, object]:
        """P1-3(HANDOFF 文档线): 结构化损坏报告——坏 job/run 被隔离后仍可查询。

        坏记录(schema 不符/截断写/手改)由逐条解析跳过并在此汇总, 不再静默
        丢弃; 不覆盖原文件(只读)。健康记录照常调度(隔离不瘫痪)。
        """
        store = self._store_snapshot(readonly=True)
        _jobs, job_errors = self._valid_jobs(store)
        _runs, run_errors = self._valid_runs(store)
        return {
            "schema_version": store.get("schema_version"),
            "owner": dict(store.get("owner") or {}),
            "corrupt_jobs": job_errors,
            "corrupt_runs": run_errors,
            "corrupt": bool(job_errors or run_errors),
        }

    # LLM: 先对账已持久终态，再沿原死亡判定迁移unknown；不重放副作用，不追加已有历史。
    # 函数用途: 启动或周期清理旧备份和明确死亡的领取，显式控制仍沿原job版本校验。
    def recover_interrupted_executions(
        self, *, now: float | None = None, job_id: str = '', expected_version: int | None = None, page=None,
    ) -> list[str]:
        from .recovery import recover_run_page, recover_runs

        if page is not None:
            return recover_run_page(self, current=_now(now), page=page)
        reconciled = []
        if self._history_terminal_runs(self._store_snapshot(readonly=True), job_id=job_id):
            with self._mutation_scope() as (store, admission):
                if job_id:
                    self._require_mutable_job(store, job_id, expected_version)
                reconciled = self._reconcile_history_runs_unlocked(store, job_id=job_id)
                if reconciled:
                    self._write_store_unlocked(store, admission)
                    if job_id:
                        expected_version = int(store['jobs'][job_id]['version'])
        return reconciled + recover_runs(self, current=_now(now), job_id=job_id, expected_version=expected_version)

    def _valid_runs(self, store: dict[str, Any]) -> tuple[list[dict[str, object]], list[str]]:
        """逐条解析 runs: 坏记录跳过并收集错误(与 _valid_jobs 同容错模式)。"""
        runs: list[dict[str, object]] = []
        errors: list[str] = []
        for raw in store["runs"].values():
            run, error = self._parse_run(raw)
            if run is not None:
                runs.append(run)
            if error:
                errors.append(error)
        return runs, sorted(set(errors))

    def _runs_for_jobs(self, store, job_ids):
        runs = []
        runs_map = store["runs"]
        if isinstance(runs_map, _TrackedTable) and runs_map.base_runs_by_job is not None:
            candidates: set[str] = set()
            for jid in job_ids:
                candidates.update(runs_map.candidate_keys_for_job(jid))
            for rkey in candidates:
                raw = runs_map.peek(rkey)
                if isinstance(raw, Mapping) and isinstance(raw.get("job_id"), str) and raw["job_id"] in job_ids:
                    run, _error = self._parse_run(raw)
                    if run is not None:
                        runs.append(run)
            return runs
        for raw in runs_map.values():
            if isinstance(raw, Mapping) and isinstance(raw.get("job_id"), str) and raw["job_id"] in job_ids:
                run, _error = self._parse_run(raw)
                if run is not None:
                    runs.append(run)
        return runs

    def _valid_jobs(self, store: dict[str, Any]) -> tuple[list[dict[str, object]], list[str]]:
        jobs: list[dict[str, object]] = []
        errors: list[str] = []
        for raw in store["jobs"].values():
            job, error = self._parse_job(raw)
            if job is not None:
                jobs.append(job)
            if error:
                errors.append(error)
        return jobs, sorted(set(errors))

    def _require_job(self, store: dict[str, Any], job_id: str) -> dict[str, object]:
        normalized = str(job_id or "").strip()
        job, _error = self._parse_job(store["jobs"].get(normalized))
        if job is None:
            raise SchedulerNotFoundError(f"scheduler job not found: {normalized}")
        return job

    def _require_mutable_job(
        self,
        store: dict[str, Any],
        job_id: str,
        expected_version: int | None,
    ) -> dict[str, object]:
        job = self._checked_mutable_job(store, job_id, expected_version)
        return self._adopt_job_targets(store, job) if 'credential_targets' not in job else job

    def _require_job_for_definition_change(
        self, store: dict[str, Any], job_id: str, expected_version: int | None,
    ) -> dict[str, object]:
        job = self._checked_mutable_job(store, job_id, expected_version)
        if 'credential_targets' in job:
            return job
        job = self._adopt_job_targets(store, job)
        # 只在更改旧定义前固定 12-11 排队轮的绑定。无法核对的旧轮仍允许单独取消。
        for run in self._runs_for_jobs(store, {job_id}):
            if run['status'] == 'queued' and 'credential_targets' not in run:
                store['runs'][run['run_id']] = _legacy_run_targets(job, run)
        return job

    def _checked_mutable_job(
        self, store: dict[str, Any], job_id: str, expected_version: int | None,
    ) -> dict[str, object]:
        job = self._require_job(store, job_id)
        if job["status"] == "deleted":
            raise SchedulerNotFoundError(f"scheduler job not found: {job_id}")
        if expected_version is not None and int(job["version"]) != int(expected_version):
            # 并发保护不放宽；版本也会随每轮运行推进，所以把当前版本和重试方法一并返回。
            error = SchedulerConflictError(
                f"scheduler job version changed: expected {expected_version}, current {job['version']}；"
                "版本号除了定义修改，也会随每轮运行（排程推进、记录上轮结果）自动增加"
            )
            error.current_version = int(job["version"])
            error.next_action = ("监控不用传版本号：去掉 expected_version 原样重试，宿主按当前内容改；"
                                 "不放心时先用 schedule get 看一眼当前定义。")
            raise error
        return job

    def _require_run(self, store: dict[str, Any], run_id: str) -> dict[str, object]:
        run, _error = self._parse_run(store["runs"].get(str(run_id or "")))
        if run is None:
            raise SchedulerNotFoundError(f"scheduler run not found: {run_id}")
        return run

    # LLM: Mutating completion paths must match claim_id and embedded claim_epoch before touching the owner ledger.
    # 函数用途: 为 running、finish 等写操作核对当前领取者身份，旧 epoch 不得改写新 claim。
    def _require_claim(
        self, store: dict[str, Any], run_id: str, claim_id: str
    ) -> dict[str, object]:
        run = self._require_run(store, run_id)
        if not _claim_matches(run, claim_id):
            raise SchedulerConflictError("scheduler run claim changed")
        return run

    # LLM: 复合规则只阻挡自身车道，旧单任务仍按原 job 车道。
    # 函数用途: 复合规则只阻挡自身车道，旧单任务仍按原 job 车道。 修改需同步原控制、恢复或权限测试。
    def _job_has_active_run(self, store: dict[str, Any], job_id: str, rule_id: str = "") -> bool:
        runs_map = store["runs"]
        if isinstance(runs_map, _TrackedTable) and runs_map.base_runs_by_job is not None:
            for rkey in runs_map.candidate_keys_for_job(job_id):
                raw = runs_map.peek(rkey)
                if isinstance(raw, Mapping) and raw.get("job_id") == job_id:
                    run, _error = self._parse_run(raw)
                    if run is not None and run["job_id"] == job_id and (not rule_id or run.get("rule_id") == rule_id):
                        return True
            return False
        for raw in runs_map.values():
            run, _error = self._parse_run(raw)
            if run is not None and run["job_id"] == job_id and (not rule_id or run.get("rule_id") == rule_id):
                return True
        return False

    def _cancel_waiting_runs_unlocked(
        self,
        store: dict[str, Any],
        job_id: str,
        current: float,
        error_code: str,
        *, rule_ids: frozenset[str] | None = None,
    ) -> list[dict[str, object]]:
        cancelled: list[dict[str, object]] = []
        for run_id, raw in list(store["runs"].items()):
            run, _error = self._parse_run(raw)
            if run is None or run["job_id"] != job_id or (rule_ids is not None and run.get('rule_id') not in rule_ids) or run["status"] in {
                "running",
                "waiting",
            }:
                continue
            if run.get("started_at") and error_code in {"job_cancelled", "job_deleted"}:
                # 让行后的 queued/claimed 也可能有活的执行树，不可走未开工的直接归档。
                store["runs"][run_id] = {**run, "status": "waiting", "waiting_since": current,
                                         "claim_id": "", "claim_expires_at": 0.0, "updated_at": current}
                continue
            terminal = {
                **run,
                "status": "cancelled",
                "ended_at": current,
                "updated_at": current,
                "error_code": error_code,
                "error_message": "",
                "claim_expires_at": 0.0,
            }
            cancelled.append(terminal)
            store["runs"].pop(run_id, None)
        return cancelled

    # 只有本拍拿到刚提交的原账并确认执行者仍在运行，才无需查续租。跨拍判空仍现查独立时钟。
    def _local_runs_current(self, generation, runs, now, page):
        from .recovery import _read_recovery_claims

        if len(runs) > page.limit:
            return False
        info = self._tick_history_info()
        if info is not None:
            proof = self._history_maintenance_complete
            absent = self._recovery_history_absent
            if (not proof or not absent or time.monotonic() >= proof[1]
                    or absent[0] != (generation, _history_file_stamp(self.history_path), proof)
                    or not absent[1].issuperset(runs)
                    or self._history_index.planning_stamp(info) != proof[0]):
                return False
        if page.discovery is not None and page.discovery.committed_generation is not None:
            return all(not page.expired() and row["runner_pid"] == os.getpid() and row["runner_start_time"]
                       and _runner_liveness(row) == "alive" for row in runs.values())
        renewed = _read_recovery_claims(
            self, runs, {key: row["claim_id"] for key, row in runs.items()}, deadline=page.deadline,
        )
        return all(type(expiry := row["claim_expires_at"]) in (int, float) and expiry > now
                   for row in renewed.values())

    def _tick_history_is_new(self):
        return self._tick_history_info() is None

    def _start_history_for_new_store(self):
        """沿用私有文件独占创建原语。旧账本缺失不能成为覆盖历史的依据。"""
        try:
            fd = open_private_lock_beneath(self.root, (self.history_path.name,), exclusive=True)
        except FileExistsError:  # keep: 只补空起点，现存历史始终由原读写入口核验。
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _sync_parent_directory(self.history_path)
        if self._history_source_seen:
            _LOGGER.warning("SCHEDULER_HISTORY_SOURCE_MISSING owner=%s path=%s action=new_store",
                            self.owner["id"], self.history_path)

    def _tick_history_info(self):
        try:
            info = self.history_path.lstat()
        except FileNotFoundError as exc:
            if self._history_source_seen:
                raise SchedulerHistoryIndexPending() from exc
            return None
        except OSError as exc:
            raise _history_read_error(exc) from exc
        self._history_source_seen = True
        return info

    def _advance_recovery_prefix(self, batch, *, deadline):
        """按现有尾段预算只核对恢复页的旧编号，完整读过且无命中才发表。命中仍由原索引核实终态。"""
        if time.monotonic() >= deadline:
            return False
        if batch.prefix is None:
            # 已经持有预约边界的行若核验失败，不能拿换代后的文件给它重发证明。
            with self._store_payload_cache_lock:
                if all(key in self._history_prefixes for key in batch.runs):
                    batch.prefix = ()
                    return True
            anchor = history_source_anchor(self.history_path)
            if anchor is None or anchor["stamp"][2] <= _TICK_HISTORY_TAIL_MAX_BYTES:
                return True
            batch.prefix = anchor, 0
        anchor, offset = batch.prefix
        device, inode, size, modified, changed = anchor["stamp"]
        before = _history_file_stamp(self.history_path)
        if before != (modified, size, inode, device, changed) and (
            before is None or before[1] <= size
            or not history_source_extends(self.history_path, anchor, deadline=deadline)
        ):
            batch.prefix = None
            return True
        # 读取在写锁之外。游标只跨完整、可解码的行，原件换代后不拼接两份证据。
        stop = min(size, offset + _TICK_HISTORY_TAIL_MAX_BYTES)
        descriptor = open_readonly_file_beneath(self.history_path.parent, (self.history_path.name,))
        with os.fdopen(descriptor, "rb") as source:
            source.seek(offset)
            while offset < stop and time.monotonic() < deadline:
                line = source.readline(stop - offset)
                if not line.endswith(b"\n"):
                    if offset == batch.prefix[1]:
                        batch.prefix = ()
                        return True
                    break
                try:
                    row = json.loads(line)
                except ValueError as exc:
                    batch.prefix = ()
                    raise SchedulerHistoryIndexPending() from exc
                if not isinstance(row, dict) or str(row.get("run_id")) in batch.runs:
                    batch.prefix = ()
                    return True
                offset += len(line)
            if _history_fd_stamp(os.fstat(source.fileno())) != before:
                return False
        if offset < size:
            batch.prefix = anchor, offset
            return False
        self._remember_history_prefix(batch.runs, anchor)
        batch.prefix = ()
        return True

    def _remember_history_prefix(self, keys, anchor):
        # 只交换本批的无命中前缀，淘汰后仍按原索引证明；不留任务正文，不持锁做文件读取。
        with self._store_payload_cache_lock:
            self._history_source_seen = True
            for key in keys:
                # 同页可能还带着已预留的新行，只给原先缺少证明的旧行补齐。
                self._history_prefixes.setdefault(key, anchor)
                if len(self._history_prefixes) > _STORE_PROJECTION_MAX_ROWS_COUNT:
                    self._history_prefixes.popitem(last=False)

    def _history_after_prefix(self, requested, *, deadline, accept=None):
        with self._store_payload_cache_lock:
            prefixes = [self._history_prefixes.get(key) for key in requested]
        if not prefixes or any(anchor is None for anchor in prefixes):
            return None
        anchor = min(prefixes, key=lambda entry: entry["stamp"][2])
        device, inode, start, modified, changed = anchor["stamp"]
        if any(entry["stamp"][:2] != [device, inode] for entry in prefixes):
            return None
        before = _history_file_stamp(self.history_path)
        if before is None or before[2:4] != (inode, device) or any(entry["stamp"][2] > before[1] for entry in prefixes):
            return None
        if before == (modified, start, inode, device, changed):
            if deadline is not None and time.monotonic() >= deadline:
                raise SchedulerHistoryIndexPending()
            return frozenset()
        if before[1] <= start or not history_source_extends(self.history_path, anchor, deadline=deadline):
            return None
        # 预约写入与领取之间可能已有别的写者提交终态，复用领取时的有界核验。
        if before[1] - start > _TICK_HISTORY_TAIL_MAX_BYTES:
            return None
        return self._claim_history_tail(before, start, requested, accept=accept, deadline=deadline, verify_terminal=self._parse_run)

    def _claim_history_tail(self, before, start, requested, *, accept=None, deadline=None, verify_terminal=None):
        # 拍外原始 JSON 可能有非规范转义：保留逐行解析，不用拍内写者的原文预筛。
        if not 0 <= start <= before[1] or before[1] - start > _TICK_HISTORY_TAIL_MAX_BYTES:
            raise SchedulerHistoryIndexPending()
        found = _history_membership_fallback(
            self.history_path, requested, allow_missing=False, accept=accept,
            start=start, max_bytes=_TICK_HISTORY_TAIL_MAX_BYTES, deadline=deadline, verify_terminal=verify_terminal,
        )
        if _history_file_stamp(self.history_path) != before:
            raise SchedulerHistoryIndexPending()
        return found

    # 同一来源代次内只读本批命中行；落后或不可用时沿用规范去重的后备校验。
    def _history_membership_unlocked(self, requested: frozenset[str]) -> frozenset[str]:
        if not requested:
            return frozenset()
        deadline = _SCHEDULER_TICK_DEADLINE.get()
        recent = self._history_after_prefix(requested, deadline=deadline)
        if recent is not None:
            return recent
        before = _history_file_stamp(self.history_path)
        source_missing = before is None and self._history_source_seen
        if source_missing:
            _LOGGER.warning("SCHEDULER_HISTORY_SOURCE_MISSING owner=%s path=%s",
                self.owner["id"], self.history_path)
        elif before is not None:
            self._history_source_seen = True
            options = {} if deadline is None else {"deadline": deadline}
            found, complete = self._history_index.membership(requested, **options)
            if complete and found <= requested and _history_file_stamp(self.history_path) == before:
                return found
        if deadline is not None:
            if self._tick_history_is_new():
                return frozenset()
            if before is not None and not source_missing:
                # 拍内索引滞后：已覆盖前缀走索引点查，只有界顺扫未覆盖尾段；尾段超上限、到期或来源变化仍报 PENDING。
                covered = self._history_index.prefix_membership(requested, deadline=deadline)
                if covered is not None and before[1] - covered[1] <= _TICK_HISTORY_TAIL_MAX_BYTES:
                    found, start = covered
                    if requested - found:
                        found = found | _history_membership_fallback(
                            self.history_path, requested - found, allow_missing=False, start=start,
                            max_bytes=_TICK_HISTORY_TAIL_MAX_BYTES, deadline=deadline,
                            verify_terminal=self._parse_run if not start else None)
                    if found <= requested and _history_file_stamp(self.history_path) == before:
                        return found
            raise SchedulerHistoryIndexPending()
        claiming = _CLAIM_HISTORY.get() is self
        if claiming and before is not None:
            covered = self._history_index.prefix_membership(requested)
            found, start = covered if covered is not None else (frozenset(), 0)
            return found | self._claim_history_tail(before, start, requested - found)
        index = self._history_read_index
        if index is not None and len(requested) <= 4096:
            try:
                # 领取仅在原件缺失时查删除标记；文件并发出现也不能在写锁内回放通用索引。
                options = {"max_rows": 1, "max_bytes": 1, "max_ms": STORAGE_LANE_SLICE_MS} if claiming else {}
                view = index.advance("scheduler", self._history_source_parts, **options)
                if view.get("reason") == "source_deleted":
                    self._history_source_seen = True
                if (
                    before is not None
                    and view.get("status") == "complete"
                    and view.get("captured_status") == "complete"
                    and view.get("domain") == "scheduler"
                    and view.get("owner_id") == self.owner["id"]
                    and tuple(view.get("source_parts", ())) == self._history_source_parts
                    and view.get("through") == before[1]
                    and view.get("source_size") == before[1]
                ):
                    result = index.membership(view, requested)
                    coverage, found = result.get("coverage", {}), result.get("ids")
                    matching_view = all(coverage.get(key) == view.get(key) for key in (
                        "domain", "owner_id", "source_parts", "source_id", "generation",
                        "through", "source_size", "captured_status",
                    ))
                    if (coverage.get("status") == "complete" and matching_view
                            and isinstance(found, frozenset) and found <= requested
                            and _history_file_stamp(self.history_path) == before):
                        return found
            except (OSError, ValueError, TypeError, KeyError):
                # 派生索引失败只影响性能，不能当成规范身份不存在。
                pass
        if before is not None and not source_missing:
            # 回填未完成：已覆盖前缀走索引点查，只顺扫未覆盖尾段，不再每拍整读history.jsonl。
            covered = self._history_index.prefix_membership(requested)
            if covered is not None:
                found, start = covered
                if requested - found and start:
                    found = found | _history_membership_fallback(
                        self.history_path, requested - found, allow_missing=False, start=start)
                elif requested - found:  # 尚无已覆盖前缀：与原整文件后备扫描是同一次调用
                    found = found | _history_membership_fallback(
                        self.history_path, requested - found, allow_missing=False)
                if found <= requested and _history_file_stamp(self.history_path) == before:
                    return found
        if claiming:
            if self._tick_history_is_new():
                return frozenset()
            raise SchedulerHistoryIndexPending()
        if source_missing:
            self._history_source_seen = False
        found = _history_membership_fallback(self.history_path, requested,
            allow_missing=not self._history_source_seen)
        if _history_file_stamp(self.history_path) is not None:
            self._history_source_seen = True
        return found

    def _locate_history_terminals_unlocked(self, run_ids, matches, *, allow_missing, check_membership=False, since=None):
        deadline = _SCHEDULER_TICK_DEADLINE.get()
        if deadline is not None and self._tick_history_is_new():
            return {}
        terminals = {}

        def accept(raw):
            terminal, _error = self._parse_run(raw, terminal=True)
            if terminal is None or not matches(terminal):
                return False
            terminals[str(terminal["run_id"])] = terminal
            return True

        if since is None and self._history_after_prefix(run_ids, deadline=deadline, accept=accept) is not None:
            return terminals
        # since=(证明时来源代次, 来源锚点) 只由拍内派发复核传入：跳过索引，证明其后纯追加并只顺扫增量区间。
        if since is None:
            options = {} if deadline is None else {"deadline": deadline}
            try:
                located = self._history_index.locate_terminals(run_ids, matches, parser=self._parse_run, **options)
            except BlockingIOError as exc:
                raise _history_read_error(exc) from exc
            if located is not None:
                return located
        elif deadline is None:
            raise SchedulerHistoryIndexPending()
        requested = frozenset(run_ids)
        claiming = deadline is None and _CLAIM_HISTORY.get() is self
        claim_source = _history_file_stamp(self.history_path) if claiming else None
        if claiming and claim_source is None:
            # 仍核对通用索引的已删除标记，不能把历史丢失解释成首次领取。
            if self._history_membership_unlocked(requested):
                raise SchedulerHistoryIndexPending()
            return {}
        if check_membership and since is None and not claiming:
            requested = self._history_membership_unlocked(requested)
        if not requested:
            return {}
        if claiming:
            # 索引滞后时一次验证前缀终态和尾段；不得先整查身份再从头找终态。
            located = self._history_index.prefix_terminals(requested, matches, parser=self._parse_run)
            start = 0
            if located is not None:
                terminals.update(located[0])
                start = located[1]
            self._claim_history_tail(claim_source, start, requested, accept=accept)
            return terminals
        if deadline is None:
            _history_membership_fallback(self.history_path, requested, allow_missing=allow_missing, accept=accept)
            return terminals
        # 拍内：起点之前由已覆盖前缀(或原证明)负责，只有界顺扫[起点,EOF)；按文件顺序后到的尾段终态覆盖前缀终态。
        before = _history_file_stamp(self.history_path)
        if since is not None:
            source, anchor = since
            if (before is None or source is None or anchor is None or before[2:4] != source[2:4]
                    or before[1] < source[1]
                    or not history_source_extends(self.history_path, anchor, deadline=deadline)):
                raise SchedulerHistoryIndexPending()
            start = source[1]
        else:
            located = self._history_index.prefix_terminals(requested, matches, parser=self._parse_run, deadline=deadline)
            if located is None:
                raise SchedulerHistoryIndexPending()
            terminals.update(located[0])
            start = located[1]
        if before is None or before[1] - start > _TICK_HISTORY_TAIL_MAX_BYTES:
            raise SchedulerHistoryIndexPending()
        _history_membership_fallback(self.history_path, requested, allow_missing=False, accept=accept, start=start,
                                     max_bytes=_TICK_HISTORY_TAIL_MAX_BYTES, deadline=deadline,
                                     verify_terminal=self._parse_run if not start else None)
        if _history_file_stamp(self.history_path) != before:
            raise SchedulerHistoryIndexPending()
        return terminals

    # 只采纳同一运行、任务及已验证来源线程的终态回执。
    def _history_terminal_runs(self, store, *, job_id: str = '', run_id: str = '', run_ids=None,
                               since=None) -> dict[str, dict]:
        if run_id or run_ids is not None:
            candidates = (run_id,) if run_id else run_ids
            runs = {}
            for candidate in candidates:
                raw = store["runs"].get(candidate)
                legacy_unknown = run_ids is not None and isinstance(raw, Mapping) and raw.get("status") == "unknown"
                run, _error = self._parse_run(raw, terminal=legacy_unknown)
                if run is not None and run["run_id"] == candidate and (not job_id or run["job_id"] == job_id):
                    runs[candidate] = run
        else:
            runs = {str(run['run_id']): run for run in self._valid_runs(store)[0] if not job_id or run['job_id'] == job_id}
        if not runs:
            return {}
        def matches(terminal):
            original = runs[str(terminal['run_id'])]
            if terminal['job_id'] != original['job_id']:
                return False
            if original["status"] == "unknown" and terminal.get("claim_epoch", 0) != original.get("claim_epoch", 0):
                return False
            return terminal.get('thread_id') == original.get('thread_id') or terminal.get('thread_fallback') == {
                'reason': 'source_thread_unavailable', 'original_thread_id': original.get('origin_thread_id'),
                'fallback_thread_id': terminal.get('thread_id'),
            }

        return self._locate_history_terminals_unlocked(runs, matches, allow_missing=False, check_membership=True,
                                                       since=since)

    # LLM: 调用方持原写锁且已验证控制前提；不追加历史，复用原终态策略但不覆盖更晚的job结果。
    # 函数用途: 结算旧活动副本并返回准确运行编号，落盘仍由调用方原事务负责。
    def _reconcile_history_runs_unlocked(self, store, *, job_id: str = '', run_id: str = '') -> list[str]:
        terminals = self._history_terminal_runs(store, job_id=job_id, run_id=run_id)
        for identifier, terminal in terminals.items():
            self._apply_history_terminal_unlocked(store, identifier, terminal)
        return list(terminals)

    def _apply_history_terminal_unlocked(self, store, identifier, terminal):
        run = store['runs'][identifier]
        job, _error = self._parse_job(store['jobs'].get(str(run['job_id'])))
        ended = float(terminal.get('ended_at') or terminal.get('updated_at') or 0.0)
        if job is not None and float(job.get('last_run_at') or 0.0) <= ended:
            self._record_terminal_unlocked(store, run, terminal, now=ended)
        else:
            store['runs'].pop(identifier, None)

    def _dispatch_history_proof(self, run_id, expected_queued):
        """在本拍的大账本解码前点查历史，事务内再核对来源代次和排队快照。"""
        if expected_queued is None or _SCHEDULER_TICK_DEADLINE.get() is None:
            return None
        source = _history_file_stamp(self.history_path)
        # 同一来源代次的首尾锚点：事务内来源若只是纯追加，据此只复核增量；绑定不上则沿原规则报 PENDING。
        anchor = history_source_anchor(self.history_path) if source is not None else None
        if anchor is not None and anchor["stamp"] != [source[3], source[2], source[1], source[0], source[4]]:
            anchor = None
        terminals = self._history_terminal_runs({"runs": {run_id: expected_queued}}, run_id=run_id)
        return source, terminals.get(run_id), anchor

    def _reconcile_dispatch_history_unlocked(self, store, run_id, proof):
        if proof is None:
            return bool(self._reconcile_history_runs_unlocked(store, run_id=run_id))
        source, terminal, anchor = proof
        if _history_file_stamp(self.history_path) != source:
            # 证明后来源只是纯追加：只复核增量[原长度,新长度)内本运行的终态；改写/替换/截断/超上限仍报 PENDING。
            appended = self._history_terminal_runs(store, run_id=run_id, since=(source, anchor)).get(run_id)
            if appended is not None:
                if terminal is None:
                    # 本事务按"无终态"证明打开(准入未载续租时钟)：交下一拍按含该终态的新证明结算。
                    raise SchedulerHistoryIndexPending()
                terminal = appended
        if terminal is None:
            return False
        self._apply_history_terminal_unlocked(store, run_id, terminal)
        return True

    def _prove_new_history_rows(self, records):
        source = _history_file_stamp(self.history_path)
        rows = self._new_history_rows_unlocked(records)
        if _history_file_stamp(self.history_path) != source:
            raise SchedulerHistoryIndexPending()
        return source, rows

    # LLM: 保留原dict谓词与同批重复语义，不复制lifetime集合，不推断终态或授权。
    # 函数用途: 仅请求本批run_id并剔除规范历史已持久化的记录。
    def _new_history_rows_unlocked(
        self,
        records: list[dict[str, object]],
    ) -> list[dict[str, object]]:
        if not records:
            return []
        requested = frozenset(str(record.get("run_id") or "") for record in records)
        existing = self._history_membership_unlocked(requested)
        return [record for record in records if str(record.get("run_id") or "") not in existing]


# LLM: 纯解析原job/run的schema、owner和冻结来源，不写账、不迁移、不建立新权威；错误仍由原repository报告。
# 类用途: 将原记录校验与store I/O分开，供原所有读取和CAS共用。
class _SchedulerRecordParsing:
    # LLM: schema/owner/计划、执行策略及带版本通知接管共用这里校验；错误只返回结构化码，读路径不迁移或覆盖原文件。
    # 函数用途: 识别可信的当前 owner 计划，将非法记录排除于实际调度之外。
    def _parse_job(self, raw: object) -> tuple[dict[str, object] | None, str]:
        return parse_scheduler_job(raw, self.owner)

    # LLM: 旧run默认epoch 0；读取时校验冻结执行策略、事件来源及通知接管目标，损坏来源不能变成普通任务绕过开始CAS。
    # 函数用途: 解析新旧 scheduler run，拒绝非法 epoch 和配置，确保后续 CAS 有确定基线。
    def _parse_run(
        self,
        raw: object,
        *,
        terminal: bool = False,
    ) -> tuple[dict[str, object] | None, str]:
        if isinstance(raw, MappingProxyType):
            raw = _thaw_store_payload(raw)
        if not isinstance(raw, dict):
            return None, "SCHEDULER_RUN_INVALID"
        try:
            if raw.get("schema_version") != _RUN_SCHEMA:
                raise ValueError("run schema")
            if raw.get("owner") != self.owner:
                return None, "SCHEDULER_OWNER_MISMATCH"
            if not str(raw.get("run_id") or "").startswith("srun_"):
                raise ValueError("run id")
            allowed = _TERMINAL_RUN_STATUSES if terminal else _ACTIVE_RUN_STATUSES
            if str(raw.get("status") or "") not in allowed:
                raise ValueError("run status")
            if not str(raw.get("job_id") or "").startswith("job_"):
                raise ValueError("job id")
            claim_epoch = raw.get("claim_epoch", 0)
            if isinstance(claim_epoch, bool) or not isinstance(claim_epoch, int) or claim_epoch < 0:
                raise ValueError("claim epoch")
            normalize_execution(raw.get("execution"), allow_legacy_cwd=True)
            from .execution_policy import normalize_business_context

            normalize_business_context(raw.get('business_context'), self.owner['id'])
            normalize_precheck(raw.get("precheck"))
            normalize_postcheck(raw.get("postcheck"))
            normalize_delivery(raw.get("delivery"))
            from .event_source_lifecycle import validate_event_run
            validate_event_run(raw)
            normalize_execution_target(raw.get('execution_target'), require_reference=False)
            binding = normalize_notification_binding(raw.get('notification_binding'))
            if binding is not None and binding['owner'] != self.owner:
                raise ValueError('notification owner')
            timeout = raw.get('run_timeout_seconds', 0)
            if type(timeout) is not int or not 0 <= timeout <= 604800:
                raise ValueError('run timeout')
            deadline = raw.get('run_deadline_at')
            if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)
                    or not timeout or not raw.get('started_at') or deadline != raw['started_at'] + timeout):
                raise ValueError('run deadline')
            requested = raw.get('cancel_requested_at', 0)
            if (isinstance(requested, bool) or not isinstance(requested, (int, float))
                    or not math.isfinite(requested) or requested < 0
                    or 'cancel_cleanup_confirmed' in raw and type(raw['cancel_cleanup_confirmed']) is not bool
                    or 'transcript_delivered' in raw and type(raw['transcript_delivered']) is not bool):
                raise ValueError('cancel intent')
            parsed = dict(raw)
            parsed["claim_epoch"] = claim_epoch
            generation = raw.get('definition_generation', (raw.get('event_source') or {}).get('generation', 1))
            if type(generation) is not int or generation < 1:
                raise ValueError('definition generation')
            parsed['definition_generation'] = generation
            if 'pending_rounds' in raw:
                _validate_pending_round(raw['pending_rounds'])
                if raw.get('misfire_policy') != 'coalesce':
                    parsed.pop('pending_rounds')
            return parsed, ""
        except (TypeError, ValueError):
            return None, "SCHEDULER_RUN_INVALID"



# LLM: 此mixin提供统一内容投影；缓存未命中时保留完整字节摘要与无写锁快照。
#   三类切片都不缓存now判断，写方仍使用原owner锁、规范账本与CAS。
# 类用途: store.json 三切片投影缓存（命中判定、全量核验与 due 判据）。
class _SchedulerProjectionSupport:
    """store.json 三切片投影缓存：全量核验、便宜命中与 due 判据。"""

    # LLM: 投影只绑定原子快照字节与现读身份；不可恢复来源旧写锁，异常仍走原读取错误。
    # 函数用途: 复核完整投影或解析本次账本，供三处候选读取共用。
    # LLM: 恢复单任务事务后不再使用恢复前probe；正常只读投影的校验和预算保持。
    # 函数用途: 从一致账本建立调度/等待投影，避免沿用半提交代次。
    def _store_projection_unlocked(self, probe: _StoreBytesProbe | None) -> _StoreProjection:
        """只读复核原子快照内容投影，保留当前主线的错误与无写锁读取语义。"""
        if self._await_committed_asset_batch():
            probe = None
        cache_key = self.waiting_projection_cache_key()
        stat_key = _store_stat_key(self.store_path)
        if stat_key is None:
            # 文件缺失/不可 stat:不能绑定任何投影,冷路径(语义: 空账本或结构化读失败)。
            _drop_store_projection(cache_key)
            return self._parse_store_projection_unlocked(None)
        usable_probe = probe if (probe is not None and probe.stat_key == stat_key) else None
        if usable_probe is not None:
            hit, stale = _lookup_store_projection(
                cache_key, stat_key=stat_key, digest=usable_probe.digest
            )
            if hit is not None:
                _bump_store_projection_stat("hit")
                return hit
            if stale:
                _bump_store_projection_stat("guard")
                _LOGGER.warning(
                    "scheduler waiting projection guard fallback: stat key unchanged but content "
                    "digest differs; re-parsing owner store",
                    extra={
                        "event": "scheduler_waiting_projection_guard",
                        "store_path": str(self.store_path),
                        "stat_key": stat_key,
                    },
                )
                _drop_store_projection(cache_key)
        return self._parse_store_projection_unlocked(usable_probe)

    # LLM: 先恢复pending再用原廉价投影，不能因缓存判断为空而漏掉恢复；其它nofollow/身份/时限不变。
    # 函数用途: 用文件身份和原访问边界复用有界内容投影，命中只记录诊断计数。
    def _cheap_projection_hit(self) -> _StoreProjection | None:
        if self._foreign_asset_batch_visible():
            return None  # 有未提交批量时不给便宜结论；回完整只读投影，由其等待在途写者或报 pending
        try:
            stat_key = _store_stat_key(self.store_path)
            if stat_key is None:
                return None
            if not regular_file_exists_beneath(self.root, (self.store_path.name,)):
                return None
            hit = _lookup_cheap_projection(
                self.waiting_projection_cache_key(), stat_key=stat_key
            )
        except Exception:
            _LOGGER.warning(
                "scheduler cheap projection check failed; falling back to full read",
                exc_info=True,
                extra={
                    "event": "scheduler_cheap_projection_error",
                    "store_path": str(self.store_path),
                },
            )
            return None
        if hit is not None:
            _bump_store_projection_stat("cheap_hit")
        return hit

    # LLM: 有效到期键已排除活动 job/rule 并合并退避；每拍重算 now，缓存缺失仍回完整快照而非判空。
    # 函数用途: 从可信只读投影判断本拍是否可能需要预约，空轮不进写事务。
    def _cheap_due_candidates_exist(self, *, now: float) -> bool:
        hit = self._cheap_projection_hit()
        if hit is None:
            return True
        return any(next_run_at <= now for next_run_at, _job_id in hit.due_job_keys)

    # LLM: 只缓存与时间无关的切片；读取时可信、发布时身份和载荷界限必须同时满足，不决定变更权限。
    # 函数用途: 完整读取原账本并建立有界投影，等待行错误与主线保持一致。
    def _parse_store_projection_unlocked(
        self,
        probe: _StoreBytesProbe | None,
    ) -> _StoreProjection:
        """解析等待行及轻量候选键，只在读取可信、身份未变且载荷有界时缓存。"""
        cache_key = self.waiting_projection_cache_key()
        try:
            if probe is not None:
                store = self._load_store_from_bytes_unlocked(probe.data)
            else:
                store = self._load_store_unlocked(recover=False, include_clock=False)
            runs, errors = self._valid_runs(store)
            jobs, _job_errors = self._valid_jobs(store)
        except Exception:
            _drop_store_projection(cache_key)
            raise
        rows = tuple(_select_waiting_runs(runs))
        queued_keys, queued_ok = _collect_queued_keys(runs)
        due_job_keys, due_ok = _collect_due_job_keys(jobs, runs)
        projection = _StoreProjection(
            stat_key=probe.stat_key if probe is not None else (-1, -1, -1, -1),
            digest=probe.digest if probe is not None else "",
            waiting_rows=rows,
            queued_keys=queued_keys,
            due_job_keys=due_job_keys,
            errors=tuple(errors),
            verified_at=time.time(),
        )
        _bump_store_projection_stat("miss")
        total_rows = len(rows) + len(queued_keys) + len(due_job_keys)
        payload_bytes = _estimate_projection_payload_bytes(rows, queued_keys, due_job_keys)
        if probe is None or total_rows > _STORE_PROJECTION_MAX_ROWS_COUNT:
            # 字节不可用 / 超界行数: 不缓存,退化为逐次全量解析(与改动前同,不会更差)。
            _bump_store_projection_stat("skip")
            return projection
        if not queued_ok or not due_ok or payload_bytes is None:
            # 坏数值键(跳过会与基线的报错行为不一致) / 载荷超字节上限或估算不可靠
            # (MC4-1202: None 表示嵌套体积超门限/无法可靠估算): 本次结论照常返回,但不缓存。
            _bump_store_projection_stat("skip")
            return projection
        if _store_stat_key(self.store_path) != probe.stat_key:
            # 解析期间账本又被改写: 本次结论照常返回,但不写缓存(下次重新解析,不赌)。
            _bump_store_projection_stat("skip")
            return projection
        if not probe.trusted_at_read:
            # MC4-1201: 读取那一刻 mtime 还在 2 秒窗口内 → 不入缓存;用读取前冻结的事实判断,
            # 不能用发布时的文件年龄代替(跨窗口延迟发布时旧结果不得变成可信缓存)。
            _bump_store_projection_stat("skip")
            return projection
        _write_store_projection_cache(cache_key, projection)
        return projection


# LLM: 组合原job/run/store，job级准入沿原quota→owner事务，不建立进程内全owner执行锁或平行权威文件。
#   开启时的有界投影仅服务读取，事件、规则、原子快照及写入准入仍使用主线原实现。
# 类用途: 组合持久调度能力并为同job派发提供可重试的原子准入。
class SchedulerRepository(
    SchedulerEventEffectOperations,
    SchedulerEventSourceOperations,
    SchedulerRunPreparation,
    _SchedulerJobOperations,
    _SchedulerReservationOperations,
    _SchedulerRunOperations,
    _SchedulerWaitingRunOperations,
    _SchedulerProjectionSupport,
    _SchedulerStoreSupport,
    _SchedulerRecordParsing,
):
    """Single owner-local facade over job, run, and store responsibilities."""

    # LLM: 保留原装配和owner边界；新增本owner历史查询投影，不扩展共享OwnerReadIndex的闭域。
    # 函数用途: 初始化原仓库与可重放历史索引，并开始一批启动回填。
    def __init__(
        self,
        root: str | Path,
        *,
        owner_provider: str,
        owner_kind: str,
        owner_id: str,
        due_owner_id: str = "",
        default_timezone: str = "",
        quota_enforcer: OwnerQuotaEnforcer | None = None,
        due_index: SchedulerDueIndex | None = None,
        conversation_store=None,
        initialize_storage: bool = True,
    ) -> None:
        self.root = Path(root).expanduser().resolve(strict=False)
        self.store_path = self.root / "store.json"
        self.history_path = self.root / "history.jsonl"
        self._claim_clock = SchedulerClaimClock(self.root / "claim_clock.sqlite3")
        self.owner = {
            "provider": str(owner_provider or "local"),
            "kind": str(owner_kind or "main"),
            "id": str(owner_id or "local/main"),
        }
        self.due_owner = {
            "provider": str(owner_provider or "local"),
            "kind": str(owner_kind or "main"),
            "id": str(due_owner_id or owner_id or "main"),
        }
        self.default_timezone = str(default_timezone or "")
        self.quota_enforcer = quota_enforcer or OwnerQuotaEnforcer(
            self.root,
            max_bytes=0,
        )
        self.due_index = due_index
        self.conversation_store = conversation_store
        self.interval_overlap_policy_provider: Callable[[], str] | None = None
        self.monitor_jitter_window_provider: Callable[[], int] | None = None
        self._store_payload_cache_lock = threading.Lock()
        self._store_payload_flight_lock = threading.RLock()
        self._cached_store_entry: tuple[tuple, Mapping, float] | None = None
        self._committed_generation: _CommittedStoreGeneration | weakref.ReferenceType[_CommittedStoreGeneration] | None = None
        self._store_consumers = 0
        self._store_payload_cache_epoch = 0
        self._round_check_hint = None
        self._history_maintenance_complete = None
        self._recovery_history_absent = None
        self._history_prefixes = OrderedDict()
        self._bounded_store_source: _SchedulerStoreSource | None = None
        self._inproc_mutation_seq = 0
        self._last_tick_idle_summary: _IdleSummary | None = None
        self._monitor_aliases_deferred = False
        self._history_read_index: OwnerReadIndex | None = None
        self._history_source_parts: tuple[str, ...] = ()
        self._history_source_seen = False
        if quota_enforcer is not None:
            home = quota_enforcer.owner_root
            try:
                relative = self.history_path.relative_to(home)
            except ValueError:
                relative = None
            if relative is not None and self.root != home:
                self._history_source_parts = tuple(relative.parts)
                self._history_read_index = OwnerReadIndex(home, owner_id=self.owner["id"])
        # 目录缺失时逐级按 0700 新建（pbfix 2026-10-04：统一走 nofollow_fs.ensure_private_dir；已存在的目录一律不动）。
        if initialize_storage:
            ensure_private_dir(self.root)
        # 只读状态入口不创建目录或历史投影；执行入口的回填仍由后台调度拍推进。
        self._history_index = (SchedulerHistoryIndex(self.history_path, self.owner, self._parse_run,
                                                    on_indexed=self._advance_indexed_history)
                               if initialize_storage else None)

    def dispose_ephemeral_runtime_references(self) -> None:
        """仅供独占 worker 确认退场后调用；不动持久历史或共享索引。"""
        self._invalidate_store_payload()
        self.interval_overlap_policy_provider = None
        # 仓库经抖动配置闭包回指服务；历史读取器持有本仓库的绑定解析方法。
        self.monitor_jitter_window_provider = None
        self._history_index = None

    # LLM: R2 根因：owner agent 构造（用户请求 claimed→admitted 路径）调用本方法，原实现无界等待调度写锁
    #   （quota→资产根→store.json），调度写方持锁做重 I/O 时用户请求被拖住几十秒、同会话后续消息再排队。
    #   这里先无锁读已提交账本：没有缺别名的有效监控就不取任何锁；确需迁移时沿调度拍有界预算取锁（合计不超过
    #   _ALIAS_MIGRATION_LOCK_WAIT_SECONDS），忙则抛 SchedulerStoreBusyError（effect_outcome=not_started），调用方记延后，
    #   调度拍 asset 阶段经 converge_deferred_monitor_aliases 收敛。迁移内容与 CAS 仍由原 mixin 实现。
    # 函数用途: 让旧监控别名迁移不再无界阻塞 owner agent 构造。
    def migrate_monitor_aliases(self) -> None:
        from ..assets import AssetLockBusy

        if not self._monitor_aliases_pending():
            self._monitor_aliases_deferred = False
            return
        outer = _SCHEDULER_TICK_DEADLINE.get()
        deadline = time.monotonic() + _ALIAS_MIGRATION_LOCK_WAIT_SECONDS
        if outer is not None:
            deadline = min(deadline, outer)
        try:
            with scheduler_tick_deadline(deadline):
                super().migrate_monitor_aliases()
        except AssetLockBusy as exc:
            self._monitor_aliases_deferred = True
            raise SchedulerStoreBusyError(
                "调度资产根锁繁忙，旧监控别名迁移尚未开始。",
                error_code="SCHEDULER_STORE_BUSY",
                details={"lock_kind": "asset_root", "effect_outcome": "not_started",
                         "next_action": "调度拍 asset 阶段重试别名迁移。"},
            ) from exc
        except (SchedulerStoreBusyError, SchedulerTickBudgetExhausted, OwnerQuotaUnavailable):
            self._monitor_aliases_deferred = True
            raise
        finally:
            if outer is None:
                self._release_tick_store_source()
        self._monitor_aliases_deferred = False

    # 函数用途: 调度拍 asset 阶段收敛 owner 构造时因写锁繁忙而延后的旧监控别名迁移；无延后时不读账本。
    def converge_deferred_monitor_aliases(self) -> None:
        if getattr(self, "_monitor_aliases_deferred", False):
            self.migrate_monitor_aliases()

    # LLM: 只读原子发布的账本字节（不取锁，读到的是某一代完整已提交内容）；只判断是否存在缺别名的有效监控，
    #   不写账、不授权。读失败按"需要迁移"处理，交给有界加锁路径给出原结构化错误。
    # 函数用途: 无锁预检是否需要迁移旧监控别名。
    def _monitor_aliases_pending(self) -> bool:
        try:
            content = _read_store_bytes(self.store_path)
        except SchedulerStateError:
            return True
        if content is None:
            return False
        try:
            store = self._load_store_from_bytes_unlocked(content)
            jobs, _errors = self._valid_jobs(store)
        except SchedulerStateError:
            return True
        return any(not job.get("alias") for job in jobs)

    # LLM: 已冻结 dict 且无迁移时只读深复制；忙碌或首次冻结和显式来源迁移始终委托原 mixin 的锁/CAS/证明校验。
    # 函数用途: 避免 queued 运行每拍重复准备来源时取得原 owner 变更锁，并发写繁忙时退回加锁路径。
    def prepare_run_context(
        self, run_id: str, context: dict, *, origin_migration: dict | None = None, own_thread: dict | None = None,
        expected_queued=None, expected_job=None,
    ) -> dict | None:
        if origin_migration is None and expected_queued is None:
            try:
                run, _error = self._parse_run(self._store_snapshot(readonly=True)["runs"].get(run_id))
            except SchedulerStateError as exc:
                if exc.error_code != "SCHEDULER_STORE_BUSY":
                    raise
                run = None
            if run is not None and isinstance(run.get("execution_context"), dict):
                return deepcopy(run)
        return super().prepare_run_context(
            run_id, context, origin_migration=origin_migration, own_thread=own_thread,
            expected_queued=expected_queued, expected_job=expected_job,
        )

    # LLM: 只在未领取queued且原来源确已缺失时记录兜底；不改job/source/creator，终态和已经开工的运行不能迁移。
    # 函数用途: 原子冻结独立执行线程及缺失来源标记。
    def prepare_thread_fallback(self, run_id, context, marker, *, expected_queued=None, expected_job=None):
        with self._mutation_scope() as (store, admission):
            if expected_queued is None:
                run = self._require_run(store, run_id)
            else:
                run = self._queued_preparation_run(store, run_id, expected_queued, expected_job)
                if run is None:
                    return None
            if run.get('thread_fallback') == marker:
                return deepcopy(run)
            if (run['status'] != 'queued' or run.get('claim_id') or run.get('claim_epoch')
                    or run.get('started_at') or run.get('execution_context') is not None
                    or run['origin_thread_id'] != marker['original_thread_id']):
                raise SchedulerConflictError('定时运行已冻结，不能兜底')
            from .delivery_policy import (
                _repository_delivery_agent,
                validate_delivery_targets,
            )

            agent = _repository_delivery_agent(self)
            fallback = agent.conversation_store.threads.require(marker['fallback_thread_id'])
            if (set(marker) != {'reason', 'original_thread_id', 'fallback_thread_id'}
                    or marker['reason'] != 'source_thread_unavailable'
                    or context.get('origin_thread_id') != fallback.thread_id
                    or agent.conversation_store.threads.load(marker['original_thread_id']) is not None
                    or fallback.owner_id != self.owner['id']
                    or fallback.owner_home != str(self.quota_enforcer.owner_root)):
                raise SchedulerConflictError('定时兜底证明与owner不一致')
            validate_delivery_targets(agent, run.get('delivery'))
            updated = {**run, 'thread_id': marker['fallback_thread_id'],
                'origin_thread_id': marker['fallback_thread_id'], 'thread_fallback': deepcopy(marker),
                'execution_context': deepcopy(context)}
            store['runs'][run_id] = updated
            self._write_store_unlocked(store, admission)
        return deepcopy(updated)

    # LLM: 相同或空 wake 输入只返回原快照深副本；真正换绑仍委托原 owner/quota 锁重新验证并写入。
    # 函数用途: 为活跃运行挂接唤醒信号，幂等重放不取变更锁也不清空已有信号。
    def attach_wake_signal(self, run_id: str, wake_signal_id: str) -> dict[str, object] | None:
        normalized_wake_id = str(wake_signal_id or "")
        if _SCHEDULER_TICK_DEADLINE.get() is None:
            unchanged = _attached_wake_snapshot(self, run_id, normalized_wake_id)
            if unchanged is not None:
                return unchanged
        elif not normalized_wake_id:
            return None
        return super().attach_wake_signal(run_id, normalized_wake_id)

    # LLM: 必须在物化线程/发wake之前持久占job额度；崩溃后同run幂等重试，其它run延后且不杀当前执行。
    # 函数用途: 原子准入一条排队运行，拒绝同job已在途的第二条。
    def admit_run_dispatch(
        self, run_id: str, *, now: float | None = None,
        expected_queued: Mapping[str, object] | None = None,
        progress: _DispatchRunSweep | None = None,
    ) -> dict | _DispatchAdmission | None:
        history = progress.history if progress is not None else None
        if history is None or history[0] != _history_file_stamp(self.history_path):
            history = self._dispatch_history_proof(run_id, expected_queued)
            if progress is not None:
                # 仅绑定本键，来源变化重取。锁内仍以排队 CAS 及历史锚点复核终态。
                progress.history = history
        # 正常排队准入只看车道与原排队记录；若有历史终态需结算，仍读取续租时钟。
        with self._mutation_scope(asset_lock=False, include_clock=history is None or history[1] is not None) as (store, admission):
            if expected_queued is None:
                run = self._require_run(store, run_id)
            else:
                run, _error = self._parse_run(store["runs"].get(run_id))
                if run != expected_queued:
                    return None
            if run["status"] != "queued" or _job_run_blocker(self, store, run) is not None:
                return None
            if _SCHEDULER_TICK_DEADLINE.get() is not None and self._reconcile_dispatch_history_unlocked(store, run_id, history):
                self._write_store_unlocked(store, admission)
                return None
            job = self._require_job(store, str(run["job_id"])) if expected_queued is not None else None
            if not (run.get("dispatch_reserved") or run.get("wake_signal_id")):
                run = {
                    **{key: value for key, value in run.items() if key != "dispatch_admitted"},
                    "dispatch_reserved": True,
                    "updated_at": _now(now),
                }
                store["runs"][run_id] = run
                # 预留派发只改准入标记，排队运行原有的到期时间仍然有效。
                publish_due = _SCHEDULER_TICK_DEADLINE.get() is None
                self._write_store_unlocked(store, admission, publish_due=publish_due, refresh_clock=publish_due)
            frozen = deepcopy(run)
            return frozen if job is None else _DispatchAdmission(frozen, deepcopy(job))


def _round_checks_local_to_job(store, job_id):
    # 冷读只需本作业：单作业的通知有既有上限；跨作业通知与聚合批次仍保留完整索引。
    due = store.get("health_due")
    return not store.get("stall_batch") and (not due or len(due) == 1 and job_id in due)


# LLM: queued带原wake或派发准入标记代表dispatched；claimed/running/waiting均未终结，不能靠时间猜完成。
# 函数用途: 判断一条原运行是否已经占用job执行额度。
def _run_holds_job(run):
    return run["status"] != "queued" or _has_dispatch(run)


def _has_dispatch(run):
    return bool(run.get("wake_signal_id") or run.get("dispatch_reserved") or run.get("dispatch_admitted"))


# LLM: 复合规则按(job_id, rule_id)分车道，单规则job按(job_id, "")互斥；与_job_has_active_run粒度完全一致。
# 函数用途: 返回一条调度运行的单飞互斥车道键。
def _run_lane_key(run):
    return str(run.get("job_id") or ""), str(run.get("rule_id") or "")


# LLM: 只比较同车道，绝不以owner串行化或跨独立rule误拦；旧多wake按原时间/ID选唯一候选，正在执行的记录始终优先。
# 函数用途: 返回阻挡本次派发或领取的准确活动run；无阻挡返回None。
def _job_run_blocker(repository, store, run):
    lane = _run_lane_key(run)
    runs_map = store["runs"]
    if isinstance(runs_map, _TrackedTable) and runs_map.base_runs_by_job is not None:
        raw_candidates = (runs_map.peek(rkey) for rkey in runs_map.candidate_keys_for_job(lane[0]))
    else:
        raw_candidates = runs_map.values()
    peers = [parsed for raw in raw_candidates
             if isinstance(raw, Mapping) and _run_lane_key(raw) == lane
             and (parsed := repository._parse_run(raw)[0]) is not None
             and parsed["run_id"] != run["run_id"]]
    active = [peer for peer in peers if peer["status"] != "queued"]
    if active:
        return min(active, key=_run_order)
    if run["status"] != "queued":
        return None
    dispatched = [peer for peer in peers if _run_holds_job(peer)]
    if _run_holds_job(run):
        dispatched = [peer for peer in dispatched if _run_order(peer) < _run_order(run)]
    return min(dispatched, key=_run_order) if dispatched else None


# LLM: 仅用原冻结时间与run_id做稳定排序，不依赖字典遍历或进程本地先后。
# 函数用途: 在升级遗留多份派发记录中选择确定的先行者。
def _run_order(run):
    return float(run["scheduled_for"]), str(run["run_id"])


@dataclass(frozen=True)
class _DispatchAdmission:
    run: dict
    job: dict


@dataclass
class _DispatchRunSweep:
    """同一原账本快照的续扫位置和轻量有序候选，跨拍写入留到下一轮发现。"""

    cutoff: float
    rows: Iterator[tuple[str, object]] | None
    queued: list[tuple[tuple[float, str], tuple[str, str], float, Mapping]] = field(default_factory=list)
    busy: set[tuple[str, str]] = field(default_factory=set)
    admitted: dict[tuple[str, str], tuple[float, str]] = field(default_factory=dict)
    prepared: dict | None = None
    phase: str = "check"
    failure: tuple[str, str] | None = None
    skill_refs: list[dict[str, str]] = field(default_factory=list)
    job: dict | None = None
    history: tuple | None = None
    preparation: object = None
    wake_id: str = ""

    def advance(self):
        heappop(self.queued)
        self.prepared = None
        self.phase = "check"
        self.failure = None
        self.skill_refs = []
        self.job = None
        self.history = None
        self.preparation = None
        self.wake_id = ""

    def record(self, repository, run_id, raw):
        if not isinstance(raw, Mapping) or raw.get("run_id") != run_id:
            return
        status = str(raw.get("status") or "")
        if status not in _ACTIVE_RUN_STATUSES:
            return
        lane = _run_lane_key(raw)
        holds_lane = _run_holds_job(raw)
        # 占用事实须先验证，坏行不得阻塞同车道。普通排队行到实际消费时再解冻校验。
        if holds_lane and repository._parse_run(raw)[0] is None:
            return
        if status != "queued":
            self.busy.add(lane)
            return
        try:
            key = _run_order(raw)
            dispatch_after = float(raw.get("dispatch_after") or 0.0)
        except (KeyError, TypeError, ValueError):
            return
        if not math.isfinite(key[0]) or not math.isfinite(dispatch_after):
            return
        if holds_lane:
            self.admitted[lane] = min(key, self.admitted.get(lane, key))
        if dispatch_after <= self.cutoff:
            heappush(self.queued, (key, lane, dispatch_after, raw))


# LLM: 只读单快照按车道线性建阻挡集合，排序沿原时间/ID；已准入queued优先于同车道未准入旧行，不授执行权。
# 函数用途: 限量前剔除同车道重复候选，让不同job/规则在一个轮询内都能入选。
def _ready_job_runs(runs, current):
    ordered = sorted((run for run in runs if run["status"] == "queued"), key=_run_order)
    busy = {_run_lane_key(run) for run in runs if run["status"] != "queued"}
    dispatched = {}
    for run in ordered:
        if run["status"] == "queued" and _run_holds_job(run):
            dispatched.setdefault(_run_lane_key(run), run["run_id"])
    selected, seen = [], set()
    for run in ordered:
        lane = _run_lane_key(run)
        if (run["status"] != "queued" or lane in busy or lane in seen
                or float(run.get("dispatch_after") or 0) > current
                or dispatched.get(lane, run["run_id"]) != run["run_id"]):
            continue
        selected.append(run)
        seen.add(lane)
    return selected


# LLM: One parsed ``waiting_runs`` result bound to the exact store.json bytes it was parsed from.
# ``stat_key``/``digest`` are the invalidation evidence; ``rows``/``errors`` are the projection.
# A projection is never authority: every mutation still writes store.json and every hit still
# re-verifies the file's stat key and content digest before it is served.
# 类用途: 让每轮对账不再重复解析没变过的 store.json,同时保证外部改写立刻可见。
@dataclass(frozen=True)
class _WaitingRunsProjection:
    stat_key: tuple[int, int, int, int]
    digest: str
    rows: tuple[dict[str, object], ...]
    errors: tuple[str, ...]


# LLM: 只保存已完整读取的时间无关切片；stat/digest绑定字节，verified_at限制60秒重读，命中不延长核验时刻。
#   2秒窗口内的读取不能入缓存；便宜命中仍核原文件边界，变更和执行权限从不来自投影。
# 类用途: 在开启优化时共享等待行、排队轻量键与到期键，不保存本拍是否有事的判断。
@dataclass(frozen=True)
class _StoreProjection:
    stat_key: tuple[int, int, int, int]
    digest: str
    waiting_rows: tuple[dict[str, object], ...]
    queued_keys: tuple[tuple[float, float, str], ...]
    due_job_keys: tuple[tuple[float, str], ...]
    errors: tuple[str, ...]
    verified_at: float


# LLM: 完整只读快照的 stat 与字节来源绑定，摘要供跨调用投影复核；不取写锁、不授权任何变更。
#   trusted_at_read只记录读取前是否已离开保护窗口，不允许发布时重新推断该事实。
# 类用途: 保存一代原账本字节与指纹，让查询和 waiting 缓存复用完整内容。
@dataclass(frozen=True)
class _StoreBytesProbe:
    stat_key: tuple[int, int, int, int]
    digest: str
    data: bytes
    trusted_at_read: bool = False


@dataclass
class _SchedulerStoreSource:
    """单代规范 JSON 的私有解析结果，只向调度拍内的只读选择器借用。"""

    generation: str | None
    store: Mapping[str, Any]
    content: bytes | None
    _runs_by_job: dict | None = None
    trusted_at_read: bool = False
    write_witness: tuple[int, bytes] | None = None
    committed_generation: _CommittedStoreGeneration | None = None

    def note_verified_write_source(self):
        # 从本代原文定位版本字段，保留实际空白；不能假定旧账本以固定的换行符结尾。
        witness = _store_write_witness(self.content, self.store)
        if witness is not None:
            self.write_witness = witness

    def editable_rows(self):
        return _editable_store(self.store, self.committed_generation)

    def patch(self, edited, job_ids):
        original_runs, edited_runs = self.store["runs"], edited["runs"]
        if isinstance(edited_runs, _TrackedTable) and edited_runs._base_source is original_runs:
            dirty_runs = edited_runs.changed_keys()
            changed = {key: edited_runs.peek(key) for key in dirty_runs if key in edited_runs}
            removed = dirty_runs - edited_runs.keys()
        else:
            changed = {key: row for key, row in edited_runs.items() if original_runs.get(key) is not row}
            removed = original_runs.keys() - edited_runs.keys()
        edited_jobs = edited["jobs"]
        patched_jobs = {
            job_id: (edited_jobs.peek(job_id) if isinstance(edited_jobs, _TrackedTable) else edited_jobs.get(job_id))
            for job_id in job_ids
        }
        return _SchedulerStorePatch(patched_jobs, changed, removed)

    def job_run_ids(self, job_id):
        # 冷读和提交快照按同一组账本键核对，空集合和遍历顺序都不代表运行发生了变化。
        index = self._runs_by_job
        if self.committed_generation is not None:
            index = self.committed_generation.due_state.runs_by_job
        elif index is None:
            index = {}
            for run_id, row in self.store["runs"].items():
                if isinstance(row, Mapping) and isinstance(key := row.get("job_id"), str):
                    index.setdefault(key, set()).add(run_id)
            self._runs_by_job = index
        return index.get(job_id, frozenset())


@dataclass(frozen=True)
class _SchedulerStorePatch:
    """只携带原候选页造成的变更；并发插入仍由当前规范账本保留。"""

    jobs: dict
    runs: dict
    removed_runs: set

    def rebase(self, original, current):
        old, new = original.store, current.store
        for job_id in self.jobs:
            if old["jobs"].get(job_id) != new["jobs"].get(job_id):
                raise _scheduler_store_changed()
            run_ids = original.job_run_ids(job_id)
            if run_ids != current.job_run_ids(job_id) or any(
                old["runs"][key] != new["runs"][key] for key in run_ids
            ):
                raise _scheduler_store_changed()
        if any(key in new["runs"] and key not in old["runs"] for key in self.runs):
            raise _scheduler_store_changed()
        store = current.editable_rows()
        for job_id, job in self.jobs.items():
            if job is not None:
                store["jobs"][job_id] = job
                if job.get('attention') != (old['jobs'].get(job_id) or {}).get('attention'):
                    update_attention_due(store, job, job['updated_at'])
        for key in self.removed_runs:
            store["runs"].pop(key, None)
        store["runs"].update(self.runs)
        return store


@dataclass(frozen=True)
class _SchedulerStoreEncoding:
    text: str
    data: bytes
    components: tuple
    round_checks: Any
    claim_due: float | None = None
    commit_bundle: _PreparedLedgerCommit | None = None

    @property
    def earliest_due(self) -> float:
        static_due, claims = self.components
        claim_due = (
            min((row[1] for row in claims.values()), default=0.0)
            if self.claim_due is None
            else self.claim_due
        )
        return min((value for value in (static_due, claim_due) if value), default=0.0)


def _store_write_witness(content: bytes | None, store: Mapping[str, Any]) -> tuple[int, bytes] | None:
    if content is None or "updated_at" not in store:
        return None
    key = b'"updated_at"'
    start = content.rfind(key)
    if start >= 0:
        revision = _store_text_bytes(_compact_json(store["updated_at"]))
        pos = content.find(revision, start + len(key))
        if pos >= 0 and content[start + len(key):pos].strip() == b":":
            return start, content[start:pos + len(revision)]
    return None


def _verify_committed_witness(
    root: Path, name: str, expected_generation: str, witness: tuple[int, bytes] | None
) -> bool:
    if witness is None:
        return False
    offset, revision = witness
    try:
        fd = open_readonly_file_beneath(root, (name,))
    except FileNotFoundError:  # absent: 账本已经不在原处，手里这一代不再是现行的，由后面的正常读法判断怎么重建
        return False
    except NoFollowPathError as exc:
        if not exc.transient_open_race:
            raise
        return False  # 打开的瞬间正好换上了更新的一次提交，手里这一代已经不是现行账本
    try:
        stamp = cache_stat_signature(os.fstat(fd))
        if json.dumps(stamp) != expected_generation:
            return False
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, len(revision)) == revision
    finally:
        os.close(fd)


def _same_store_value(value, frozen):
    """仅比较事务解冻过的行。Python 的数值相等不能证明 JSON 字面量相同。"""
    if value is frozen:
        return True
    if isinstance(frozen, MappingProxyType):
        return (isinstance(value, Mapping) and value.keys() == frozen.keys()
                and all(_same_store_value(item, frozen[key]) for key, item in value.items()))
    if isinstance(frozen, tuple):
        return (isinstance(value, (tuple, list)) and len(value) == len(frozen)
                and all(map(_same_store_value, value, frozen)))
    if isinstance(frozen, float) and isinstance(value, float):
        return value.hex() == frozen.hex()
    return type(value) is type(frozen) and value == frozen


_NO_TRACKED_DEFAULT = object()


class _TrackedTable(dict):
    """未访问的行共享冻结图。所有可变读取按行解冻，peek 只借用冻结行或事务自己的副本。"""

    def __init__(
        self,
        source: Mapping[str, Any],
        *,
        base_state: object,
        base_runs_by_job: dict[str, frozenset[str]] | None = None,
    ) -> None:
        super().__init__(source)
        self._base_source = source
        self.base_state = base_state
        self.base_runs_by_job = base_runs_by_job
        self.dirty: set[str] = set()
        self._copied: set[str] = set()

    def peek(self, key: str, default: Any = None) -> Any:
        return super().get(key, default)

    def items(self):
        return ItemsView(self)

    def values(self):
        return ValuesView(self)

    def __deepcopy__(self, memo):
        return {key: deepcopy(row, memo) for key, row in self.items()}

    def __getitem__(self, key: str) -> Any:
        value = super().__getitem__(key)
        if key not in self._copied:
            value = _thaw_store_payload(value)
            super().__setitem__(key, value)
            self._copied.add(key)
        return value

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self:
            return default
        return self[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.dirty.add(key)
        self._copied.add(key)
        super().__setitem__(key, _thaw_store_payload(value))

    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        self.dirty.add(key)
        self._copied.discard(key)

    def pop(self, key: str, default: Any = _NO_TRACKED_DEFAULT, /) -> Any:
        present = key in self
        value = super().pop(key) if default is _NO_TRACKED_DEFAULT else super().pop(key, default)
        if present:
            self.dirty.add(key)
            self._copied.discard(key)
        return _thaw_store_payload(value)

    def popitem(self) -> tuple[str, Any]:
        key, value = super().popitem()
        self.dirty.add(key)
        self._copied.discard(key)
        return key, _thaw_store_payload(value)

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key in self:
            return self[key]
        self[key] = default
        return default

    def update(self, other: Mapping[str, Any] | Iterable[tuple[str, Any]] = (), /) -> None:
        items = other.items() if isinstance(other, Mapping) else other
        for key, value in items:
            self[key] = value

    def __ior__(self, other: Any):
        self.update(other)
        return self

    def clear(self) -> None:
        if self:
            self.dirty.update(self.keys())
            self._copied.clear()
            super().clear()

    def changed_keys(self) -> set[str]:
        changed = set(self.dirty)
        base = self._base_source
        for key in self._copied - changed:
            if not _same_store_value(super().get(key), base[key]):
                changed.add(key)
        return changed

    def candidate_keys_for_job(self, job_id: str) -> set[str]:
        if self.base_runs_by_job is None:
            return set(self.keys())
        return set(self.base_runs_by_job.get(job_id, ())) | self.dirty

    def mark_committed(
        self,
        new_base: Mapping[str, Any],
        new_state: object,
        new_runs_by_job: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self._base_source = new_base
        self.base_state = new_state
        if self.base_runs_by_job is not None or new_runs_by_job is not None:
            self.base_runs_by_job = new_runs_by_job
        # 同一事务可能有第二次提交，先前交出的可变引用仍需参与比较。
        self.dirty.clear()


_STANDARD_TOP_PREFIXES = {
    "jobs": '"jobs":',
    "owner": '"owner":',
    "runs": '"runs":',
    "schema_version": '"schema_version":',
    "updated_at": '"updated_at":',
}


@dataclass(frozen=True)
class _MapEncoding:
    keys: list[str]
    entries: dict[str, str]
    json_text: str

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any], *, transform: Callable[[Any], Any] | None = None) -> _MapEncoding:
        keys = sorted(str.__str__(key) for key in mapping)
        entries: dict[str, str] = {}
        for key in keys:
            item = mapping[key]
            if transform is not None:
                item = transform(item)
            entries[key] = _compact_json(key) + ":" + _compact_json(item)
        return cls(keys, entries, "{" + ",".join(entries[key] for key in keys) + "}")

    def apply_changes(
        self,
        mapping: Mapping[str, Any],
        changed_keys: set[str],
        *,
        transform: Callable[[Any], Any] | None = None,
    ) -> _MapEncoding:
        if not changed_keys:
            return self
        keys = list(self.keys)
        entries = dict(self.entries)
        for changed in changed_keys:
            key = str.__str__(changed)
            if key in mapping:
                item = mapping[key]
                if transform is not None:
                    item = transform(item)
                fragment = _compact_json(key) + ":" + _compact_json(item)
                if key not in entries:
                    insort(keys, key)
                entries[key] = fragment
            elif key in entries:
                del entries[key]
                index = bisect_left(keys, key)
                del keys[index]
        return _MapEncoding(keys, entries, "{" + ",".join(entries[key] for key in keys) + "}")


def _persisted_health_due(store: Mapping[str, Any], due: Any) -> Any:
    jobs = store.get("jobs")
    owner = store.get("owner")
    if isinstance(due, dict) and due and isinstance(jobs, dict) and isinstance(owner, Mapping):
        raw_get = jobs.peek if isinstance(jobs, _TrackedTable) else jobs.get
        return {
            key: at
            for key, at in due.items()
            if not (
                isinstance(job := raw_get(key), Mapping)
                and job.get("status") == "deleted"
                and job.get("job_id") == key
                and job.get("owner") == owner
            )
        }
    return due


@dataclass(frozen=True)
class _LedgerEncodingState:
    jobs: _MapEncoding
    runs: _MapEncoding

    @classmethod
    def encode_full(cls, store: Mapping[str, Any]) -> tuple[str, _LedgerEncodingState]:
        state = cls(
            _MapEncoding.from_mapping(store["jobs"], transform=_persisted_job),
            _MapEncoding.from_mapping(store["runs"]),
        )
        return state._assemble_document(store), state

    def encode_incremental(
        self,
        store: Mapping[str, Any],
        *,
        changed_jobs: set[str],
        changed_runs: set[str],
    ) -> tuple[str, _LedgerEncodingState]:
        jobs_enc = self.jobs.apply_changes(store["jobs"], changed_jobs, transform=_persisted_job)
        runs_enc = self.runs.apply_changes(store["runs"], changed_runs)
        next_state = _LedgerEncodingState(jobs_enc, runs_enc)
        return next_state._assemble_document(store), next_state

    def _assemble_document(self, store: Mapping[str, Any]) -> str:
        parts: list[str] = []
        for key in sorted(store.keys()):
            prefix = _STANDARD_TOP_PREFIXES.get(key)
            if prefix is None:
                prefix = _compact_json(key) + ":"
            if key == "jobs":
                parts.append(prefix + self.jobs.json_text)
            elif key == "runs":
                parts.append(prefix + self.runs.json_text)
            elif key == "health_due":
                parts.append(prefix + _compact_json(_persisted_health_due(store, store[key])))
            else:
                # 顶层小字段直接按原 JSON 编码，避免 Python 相等的 1、1.0、True 复用错误字面量。
                parts.append(prefix + _compact_json(store[key]))
        return "{" + ",".join(parts) + "}\n"


@dataclass(frozen=True)
class _PreparedLedgerCommit:
    base_generation: _CommittedStoreGeneration | None
    changed_jobs: set[str]
    changed_runs: set[str]
    encoding_state: _LedgerEncodingState
    due_state: _IncrementalDueState | None
    clock_delta: _ClaimClockDelta | None


@dataclass(frozen=True)
class _CommittedStoreGeneration:
    stamp: tuple[int, int, int, int, int]
    generation: str
    frozen_store: Mapping[str, Any]
    content: bytes
    encoding_state: _LedgerEncodingState
    due_state: _IncrementalDueState
    write_witness: tuple[int, bytes] | None
    verified_at: float

    @property
    def owner(self):
        return self.frozen_store["owner"]

    def expired(self):
        return time.monotonic() - self.verified_at >= _STORE_PAYLOAD_CACHE_RECHECK_SECONDS

    def tick_source(self) -> _SchedulerStoreSource:
        return _SchedulerStoreSource(
            self.generation, self.frozen_store, self.content,
            trusted_at_read=cache_entry_trustworthy(max(self.stamp[3:])),
            write_witness=self.write_witness, committed_generation=self,
        )

    def open_mutable_store(self) -> dict[str, Any]:
        return _editable_store(self.frozen_store, self)


def _editable_store(store, committed):
    top = {key: _thaw_store_payload(val) for key, val in store.items() if key not in ("jobs", "runs")}
    top["jobs"] = _TrackedTable(store["jobs"], base_state=committed)
    top["runs"] = _TrackedTable(
        store["runs"], base_state=committed,
        base_runs_by_job=committed.due_state.runs_by_job if committed is not None else None,
    )
    return top


@dataclass(frozen=True)
class _SchedulerReservationWrite:
    source: _SchedulerStoreSource
    store: dict
    reserved: list
    skipped: list
    examined: int
    patch: _SchedulerStorePatch
    encoding: _SchedulerStoreEncoding | None = None
    history: tuple | None = None
    rebased: bool = False
    rebase_pending: bool = False


_CANCEL_CLEANUP_IDENTITY = (
    "owner", "run_id", "job_id", "thread_id", "status", "claim_id", "claim_epoch",
    "cancel_requested_at", "cancel_reason",
)

# 归档后有限复核仍未确认，转聊天内管理员结清；执行结果与清理证据继续保留。
ARCHIVED_CANCEL_RETRY_LIMIT_COUNT = 16


def cancel_cleanup_check(job, run_id):
    checks = job.get("cancel_cleanup_checks")
    check = checks.get(run_id) if isinstance(checks, dict) else None
    return check if isinstance(check, dict) else {}


def _merge_cancel_runner_trees(previous, observed):
    trees = dict(previous)
    for run_id, tree in observed.items():
        old = trees.get(run_id)
        if old is None:
            trees[run_id] = tree
            continue
        if old["identity"] != tree["identity"]:
            trees[run_id] = {**old, "complete": False}
            continue
        descendants = list(dict.fromkeys(tuple(row) for row in (*old["descendants"], *tree["descendants"])))
        trees[run_id] = {**tree, "descendants": [list(row) for row in descendants[:STORAGE_LANE_SLICE_ENTRIES]],
                         "complete": (old["complete"] is True and tree["complete"] is True
                                      and len(descendants) <= STORAGE_LANE_SLICE_ENTRIES)}
    return trees


def _clear_cancel_cleanup(job, run_id):
    updated = {**job, "cancel_pending_run_ids": [key for key in job["cancel_pending_run_ids"] if key != run_id]}
    checks = {key: value for key, value in job.get("cancel_cleanup_checks", {}).items() if key != run_id}
    if checks:
        updated["cancel_cleanup_checks"] = checks
    else:
        updated.pop("cancel_cleanup_checks", None)
    return updated


@dataclass(frozen=True)
class SchedulerCancelCleanupProof:
    """同一取消事实的宿主清理回执，须在仓库内复核后才确认。"""

    run: dict
    active: bool


def _notice_batches(store):
    dispatch = store.get('health_dispatch') or {}
    return {'': dispatch} if 'members' in dispatch else dict(dispatch.get('routes') or {})


def _prune_notice_batches(store, batches, checked_routes):
    from .monitor_attention import route_notice_pending

    # 已迁移的目的地不再拥有此成员。未核对或并发换版的其它成员仍保留原批次。
    for route, batch in list(batches.items()):
        if not any(r['status'] == 'pending' and r['notice_id'] in ids and route_notice_pending(r, route)
                   for key, ids in batch['members'].items() if key not in checked_routes or route in checked_routes[key]
                   for r in ((store['jobs'].get(key) or {}).get('attention') or {}).get('notices', ())):
            del batches[route]
    if batches:
        store['health_dispatch'] = {'routes': batches}
    else:
        store.pop('health_dispatch', None)


def owner_stopped_round(run):
    return (run.get('status') in ('waiting', 'running') and bool(run.get('cancel_requested_at'))
            and (run.get('cancel_reason') == 'job_cancelled' or
                 run.get('cancel_initiated_by') == 'system' and bool((run.get('watchdog') or {}).get('manual_cancelled_at'))))


def _cancellation_keys(job_id, key, row, runs):
    if not isinstance(row, Mapping):
        return
    if not job_id:
        if row.get("cancel_requested_at") and row.get("cancel_cleanup_confirmed") is not True:
            yield key, ""
    else:
        pending = row.get("cancel_pending_run_ids")
        if isinstance(pending, (list, tuple)):
            for run_id in dict.fromkeys(item for item in pending if isinstance(item, str)):
                run = runs.get(run_id)
                if (cancel_cleanup_check(row, run_id).get("outcome") != "unknown"
                        and (not isinstance(run, Mapping) or not run.get("cancel_requested_at"))):
                    yield run_id, job_id


def _scheduler_store_changed():
    return SchedulerStoreBusyError(
        "调度账本已换代，本次预约尚未开始。",
        error_code="SCHEDULER_STORE_CHANGED",
        details={"effect_outcome": "not_started", "next_action": "保留候选页，从当前账本复核后重试。"},
    )


# LLM: 旧投递可能以原 ID 重装，接收回执也核对安装前的定义，删除行不能因请求号为空就整行移走。
# 函数用途: 原 v1 落盘映射只去缩进和分隔空格；配额、发表和调度拍缓存共用同一次 JSON 编码。
def _store_text(store):
    return _compact_json(persisted_store(store)) + "\n"


def _compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _store_text_bytes(text):
    return text.replace("\n", os.linesep).encode("utf-8")


# LLM: 读取前即冻结可信窗口；ctime检测恢复mtime的同尺寸写，lstat不跟随文件链接，异常沿原读口保留。
# 函数用途: 获取账本解析缓存使用的完整文件代次。
def _store_payload_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        status = path.stat(follow_symlinks=False)
        return cache_stat_signature(status) if cache_entry_trustworthy(status.st_mtime_ns) else None
    except OSError:
        return None


def _store_stat_key(path: Path) -> tuple[int, int, int, int] | None:
    """store.json 的 (mtime_ns, size, inode, device) 指纹;不可读返回 None。"""
    try:
        status = path.stat()
    except OSError:
        return None
    return (status.st_mtime_ns, status.st_size, status.st_ino, status.st_dev)


# LLM: no-follow 完整读取保留 OSError；权限故障不能变成不存在或空账本。
# 函数用途: 读取 store.json 一代字节，供摘要和解析共用。
def _read_store_bytes(path: Path) -> bytes | None:
    try:
        return read_atomic_store_bytes(path)
    except OSError as exc:
        if isinstance(exc, BlockingIOError):
            raise SchedulerStoreBusyError(
                "owner scheduler snapshot could not be read",
                error_code="SCHEDULER_STORE_BUSY",
                details={
                    "source": "atomic_store_snapshot",
                    "error_type": type(exc).__name__,
                    "errno": exc.errno,
                    "effect_outcome": "not_started",
                    "next_action": "等待当前调度账本写入结束后重试读取",
                },
            ) from exc
        raise SchedulerStateError(
            "owner scheduler snapshot could not be read",
            error_code="SCHEDULER_STORE_UNREADABLE",
            details={"error_type": type(exc).__name__, "errno": exc.errno},
        ) from exc


def _store_bytes_digest(data: bytes) -> str:
    """内容摘要(blake2b-128): 覆盖时间戳粒度粗的文件系统上的同尺寸原地改写。"""
    return hashlib.blake2b(data, digest_size=16).hexdigest()


# LLM: 原子快照与现读stat共同绑定字节；读取前冻结可信窗口，保留主线no-follow完整快照与错误事实，不恢复来源旧写锁。
# 函数用途: 读取一代完整账本并选择性生成摘要，供查询或跨调用 waiting 缓存校验。
def _probe_store_bytes(path: Path, *, digest: bool = True) -> _StoreBytesProbe | None:
    stat_key = _store_stat_key(path)
    if stat_key is None:
        return None
    trusted_at_read = cache_entry_trustworthy(stat_key[0])
    data = _read_store_bytes(path)
    if data is None:
        return None
    return _StoreBytesProbe(
        stat_key=stat_key,
        digest=_store_bytes_digest(data) if digest else "",
        data=data,
        trusted_at_read=trusted_at_read,
    )


# LLM: 解析失败只报告异常类型与行列，不向外暴露正文；schema/owner 校验继续由原仓库裁决。
# 函数用途: 解析同一代字节，并为坏 JSON、UTF-8 或根类型提供结构化诊断。
def _parse_json_object_bytes(
    path: Path,
    data: bytes,
) -> tuple[dict[str, Any], dict[str, object] | None]:
    """把原始字节解析成 JSON 对象,错误语义与 common.json_io.read_json_object_report 一致。

    返回 (payload, load_error): 坏 JSON/非法 UTF-8/根不是对象 → payload={} + 结构化错误;
    合法对象 → (payload, None)。调用方据此抛 SchedulerStateError,行为与权威读取路径相同。
    """
    context = "scheduler.store.read"
    try:
        payload = json.loads(data.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        report = runtime_error_report(exc, context=context)
        report["path"] = str(path)
        if isinstance(exc, json.JSONDecodeError):
            report.update(line_no=exc.lineno, column=exc.colno)
        return {}, report
    if isinstance(payload, dict):
        return payload, None
    report = runtime_error_report(
        ValueError(f"JSON root is {type(payload).__name__}, expected object"),
        context=context,
    )
    report["path"] = str(path)
    return {}, report


def _bump_projection_stat(name: str) -> None:
    """投影缓存结构化计数(命中/回退/守卫/跳过);缺键容忍,计数永不影响主链路。"""
    with _WAITING_PROJECTION_LOCK:
        _WAITING_PROJECTION_STATS[name] = int(_WAITING_PROJECTION_STATS.get(name, 0)) + 1


# LLM: 命中判定与 LRU 更新必须**同锁原子**完成。投影缓存是多 owner 共享的(每个 owner 的
# store.json 文件锁互不互斥),旧实现"先 lookup 释放锁、再单独 move_to_end"中间会被其它 owner
# 的写入淘汰掉这条 key(上限只有 _WAITING_PROJECTION_MAX_ENTRIES_COUNT 条),随后 move_to_end 直接
# KeyError 冒到等待任务对账路径。这里把"读条目 + 核对 stat 键 + 核对内容摘要 + 提到最新"放进
# 同一把锁:条目要么整条命中(并原子提级),要么整条不命中,不存在"确认过却又消失"的中间态。
# 函数用途: 原子判定投影是否命中;第二个返回值表示"有条目但内容摘要已变"(调用方据此走守卫回退)。
def _lookup_waiting_projection(
    cache_key: tuple[str, str, str, str],
    *,
    stat_key: tuple[int, int, int, int],
    digest: str,
) -> tuple[_WaitingRunsProjection | None, bool]:
    with _WAITING_PROJECTION_LOCK:
        entry = _WAITING_PROJECTION_CACHE.get(cache_key)
        if entry is None or entry.stat_key != stat_key:
            return None, False
        if entry.digest != digest:
            return None, True
        _WAITING_PROJECTION_CACHE.move_to_end(cache_key)
        return entry, False


def _drop_waiting_projection(cache_key: tuple[str, str, str, str]) -> None:
    """主动丢弃缓存条目(解析失败/内容摘要守卫/文件消失时的保守回退)。"""
    with _WAITING_PROJECTION_LOCK:
        _WAITING_PROJECTION_CACHE.pop(cache_key, None)


# 只读调度投影大小估算最多递归的层数，超限即不用廉价缓存。
_PROJECTION_ESTIMATE_MAX_DEPTH_COUNT = 8
# 只读调度投影单容器最多估算的项数，超限即走原账本读取。
_PROJECTION_ESTIMATE_MAX_ITEM_COUNT = 1024

# LLM: 计数仅供诊断，不决定调度状态或是否读取；与投影缓存共用短锁。
# 函数用途: 累计命中、完整读取和放弃缓存的观察次数。
def _bump_store_projection_stat(name: str) -> None:
    """投影缓存结构化计数(命中/回退/守卫/跳过);缺键容忍,计数永不影响主链路。"""
    with _STORE_PROJECTION_LOCK:
        _STORE_PROJECTION_STATS[name] = int(_STORE_PROJECTION_STATS.get(name, 0)) + 1


# LLM: 命中判定与 LRU 更新必须**同锁原子**完成。投影缓存是多 owner 共享的(每个 owner 的
# store.json 文件锁互不互斥),旧实现"先 lookup 释放锁、再单独 move_to_end"中间会被其它 owner
# 的写入淘汰掉这条 key(上限只有 _STORE_PROJECTION_MAX_ENTRIES_COUNT 条),随后 move_to_end 直接
# KeyError 冒到等待任务对账路径。这里把"读条目 + 核对 stat 键 + 核对内容摘要 + 提到最新"放进
# 同一把锁:条目要么整条命中(并原子提级),要么整条不命中,不存在"确认过却又消失"的中间态。
# digest 命中说明字节刚被完整读过并核对过,顺带刷新 verified_at(60 秒全量核验基准);
# 便宜命中(_lookup_cheap_projection)不刷新它,到点强制重核。
# 函数用途: 原子判定投影是否命中;第二个返回值表示"有条目但内容摘要已变"(调用方据此走守卫回退)。
def _lookup_store_projection(
    cache_key: tuple[str, str, str, str],
    *,
    stat_key: tuple[int, int, int, int],
    digest: str,
) -> tuple[_StoreProjection | None, bool]:
    now = time.time()
    with _STORE_PROJECTION_LOCK:
        entry = _STORE_PROJECTION_CACHE.get(cache_key)
        if entry is None or entry.stat_key != stat_key:
            return None, False
        if entry.digest != digest:
            return None, True
        entry = replace(entry, verified_at=now)
        _STORE_PROJECTION_CACHE[cache_key] = entry
        _STORE_PROJECTION_CACHE.move_to_end(cache_key)
        return entry, False


# LLM: 便宜命中(一期候选②): 只做一次 stat,不读字节、不算摘要。条件与设计逐字对应:
#   ① stat 键(mtime_ns/size/inode/device)与缓存一致(原子替换必然换 inode → 失效);
#   ② 文件 mtime 已离开 2 秒粗粒度保护窗口(cache_freshness 的唯一实现,防低精度时间片里
#      "先读后写"把旧内容留在缓存里);
#   ③ 距最近一次全量核验(读字节+摘要)不足 60 秒(到点强制重核一次,防时间戳精度与极端竞态)。
#   命中不刷新 verified_at;未命中返回 None,调用方走原路径(宁多查不漏查)。
# 函数用途: 判断缓存投影能否仅凭文件身份复用;命中时原子提级 LRU。
def _lookup_cheap_projection(
    cache_key: tuple[str, str, str, str],
    *,
    stat_key: tuple[int, int, int, int],
) -> _StoreProjection | None:
    now = time.time()
    with _STORE_PROJECTION_LOCK:
        entry = _STORE_PROJECTION_CACHE.get(cache_key)
        if entry is None or entry.stat_key != stat_key:
            return None
        if not cache_entry_trustworthy(stat_key[0]):
            return None
        if now - entry.verified_at >= _STORE_PROJECTION_FULL_READ_INTERVAL_SECONDS:
            return None
        _STORE_PROJECTION_CACHE.move_to_end(cache_key)
        return entry


# LLM: 移除进程内优化状态，不写用户账本；下一读取必须重建，不允许返回旧内容。
# 函数用途: 在读取失败或身份失配后丢弃缓存。
def _drop_store_projection(cache_key: tuple[str, str, str, str]) -> None:
    """主动丢弃缓存条目(解析失败/内容摘要守卫/文件消失时的保守回退)。"""
    with _STORE_PROJECTION_LOCK:
        _STORE_PROJECTION_CACHE.pop(cache_key, None)


# LLM: 仅保留排队候选轻量键，坏数值标记不缓存，不能吞掉原读取错误或缓存now判断。
# 函数用途: 提取排队时刻与运行编号，实际消费仍重新读取完整运行。
def _collect_queued_keys(
    runs: list[dict[str, object]],
) -> tuple[tuple[tuple[float, float, str], ...], bool]:
    """收集排队候选轻量键；无法转换的数值只令投影不可缓存，原读取仍可报告错误。"""
    keys: list[tuple[float, float, str]] = []
    ok = True
    for run in runs:
        if str(run.get("status") or "") != "queued":
            continue
        try:
            keys.append(
                (
                    float(run.get("dispatch_after") or 0.0),
                    float(run.get("scheduled_for") or 0.0),
                    str(run["run_id"]),
                )
            )
        except (TypeError, ValueError):
            ok = False
    return tuple(keys), ok


# LLM: 冷读和关闭优化都只在无候选时免锁；坏数值仍回原事务保留原错误语义，快照不授权预约。
# 函数用途: 现读同一代合法 job/run，判断是否值得进入预约事务。
def _snapshot_due_candidates_exist(repository, *, now: float, asset_lock: bool = True) -> bool:
    store = repository._store_snapshot(readonly=True, asset_lock=asset_lock, include_clock=False)
    jobs, _job_errors = repository._valid_jobs(store)
    runs, _run_errors = repository._valid_runs(store)
    keys, ok = _collect_due_job_keys(jobs, runs)
    return not ok or any(due_at <= now for due_at, _job_id in keys)


# LLM: 只接受主线解析的本 owner 活跃 run；不变的 wake 深复制返回，忙碌或其他情况仍交原写事务验证。
# 函数用途: 在取锁前识别相同或空唤醒信号的幂等挂接，并发写繁忙时退回加锁路径。
def _attached_wake_snapshot(repository, run_id: str, wake_signal_id: str) -> dict[str, object] | None:
    try:
        run, _error = repository._parse_run(repository._store_snapshot(readonly=True)["runs"].get(str(run_id or "")))
    except SchedulerStateError as exc:
        if exc.error_code == "SCHEDULER_STORE_BUSY":
            return None
        raise
    if run is not None and (not wake_signal_id or str(run.get("wake_signal_id") or "") == wake_signal_id):
        return deepcopy(run)
    return None


# LLM: 输入须为原解析器的合法 job/run；普通 job 按 job 阻挡、监控按 rule 阻挡，坏时间拒缓存并保守回退。
# 函数用途: 收集合并退避后的可预约时间键，排除已有活动运行但不阻挡其他独立规则。
def _collect_due_job_keys(
    jobs: list[dict[str, object]],
    runs: list[dict[str, object]],
) -> tuple[tuple[tuple[float, str], ...], bool]:
    keys: list[tuple[float, str]] = []
    ok = True
    active_jobs = {str(run["job_id"]) for run in runs}
    active_rules = {(str(run["job_id"]), str(run.get("rule_id") or "")) for run in runs}
    for job in jobs:
        if job["status"] != "active" or retired_workflow(job):
            continue
        job_id = str(job["job_id"])
        rules = job.get("rules")
        if rules is None and job_id in active_jobs:
            continue
        try:
            job_next = float(job.get("next_run_at") or 0.0)
            job_backoff = float(job.get("backoff_until") or 0.0)
        except (TypeError, ValueError):
            ok = False
            continue
        if job_next <= 0:
            continue
        for rule in rules if rules is not None else [job]:
            if rules is not None and (not rule["enabled"] or (job_id, str(rule["id"])) in active_rules):
                continue
            try:
                next_run_at = float(rule.get("next_run_at") or 0.0)
                backoff_until = float(rule.get("backoff_until") or 0.0)
            except (TypeError, ValueError):
                ok = False
                continue
            if next_run_at > 0:
                keys.append((max(job_next, job_backoff, next_run_at, backoff_until), job_id))
    return tuple(sorted(keys)), ok


# 函数用途: 有界估算一个 JSON 值在缓存里的近似字节数; 超深/超宽/未知类型返回 None(不可靠,不缓存)。
# LLM: 只估算JSON投影载荷；超深、超宽或未知类型返回None拒绝缓存，不阻塞业务读取。
# 函数用途: 递归有界估算一个值的驻留载荷。
def _estimate_value_bytes(value: object, depth: int) -> int | None:
    if depth > _PROJECTION_ESTIMATE_MAX_DEPTH_COUNT:
        return None
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (bool, int, float)) or value is None:
        return 8
    if isinstance(value, dict):
        return _estimate_mapping_bytes(value, depth)
    if isinstance(value, (list, tuple)):
        return _estimate_sequence_bytes(value, depth)
    return None


# 函数用途: 有界估算字典(键+值)的字节数; 元素超预算或子值不可靠返回 None。
# LLM: 字典估算包含嵌套键和值，预算失效则禁止缓存，不截断原业务数据。
# 函数用途: 估算对象载荷并拒绝无法可靠估算的结构。
def _estimate_mapping_bytes(mapping: dict[object, object], depth: int) -> int | None:
    if len(mapping) > _PROJECTION_ESTIMATE_MAX_ITEM_COUNT:
        return None
    total = 8
    for key, item in mapping.items():
        item_bytes = _estimate_value_bytes(item, depth + 1)
        if item_bytes is None:
            return None
        total += len(str(key).encode("utf-8")) + item_bytes
    return total


# 函数用途: 有界估算列表/元组的字节数; 元素超预算或子值不可靠返回 None。
# LLM: 列表估算受元素数量与递归预算限制；不改变原返回记录。
# 函数用途: 累加序列载荷，超预算时仅放弃优化。
def _estimate_sequence_bytes(items: list[object] | tuple[object, ...], depth: int) -> int | None:
    if len(items) > _PROJECTION_ESTIMATE_MAX_ITEM_COUNT:
        return None
    total = 8
    for item in items:
        item_bytes = _estimate_value_bytes(item, depth + 1)
        if item_bytes is None:
            return None
        total += item_bytes
    return total


# 函数用途: 有界估算单条 waiting 行的驻留字节(含嵌套字段); 不可靠返回 None → 不缓存。
# LLM: waiting完整行必须计入嵌套载荷；未知估算结果不能当成零字节。
# 函数用途: 估算一条等待运行的缓存载荷。
def _estimate_row_bytes(row: dict[str, object]) -> int | None:
    return _estimate_value_bytes(row, 0)


# 函数用途: 近似估算单条投影的载荷字节; 任一行不可靠或累计超门限返回 None(不缓存)。
# LLM: 三种切片总载荷必须有界；超额返回None，只禁止缓存，不丢弃业务事实。
# 函数用途: 计算一条投影能否放入缓存的载荷界限。
def _estimate_projection_payload_bytes(
    waiting_rows: tuple[dict[str, object], ...],
    queued_keys: tuple[tuple[float, float, str], ...],
    due_job_keys: tuple[tuple[float, str], ...],
) -> int | None:
    """有界估算等待完整行与两类轻量键的载荷，超额或未知返回None，业务结果仍完整。"""
    total = len(queued_keys) * 96 + len(due_job_keys) * 64
    for row in waiting_rows:
        row_bytes = _estimate_row_bytes(row)
        if row_bytes is None:
            return None
        total += row_bytes
        if total > _STORE_PROJECTION_MAX_BYTES_COUNT:
            return None
    return total


# LLM: 仅所有计划角色都已登记且完成的运行可压缩；尚未登记完、未发或待补档的债务不删除，当前完成运行优先保留。
# 函数用途: 去除已完成信封正文并只保留最近128条完成运行的轻量回执。
def _compact_delivery_outbox(outbox, current_run_id):
    complete = []
    for run_id, targets in outbox.items():
        if not targets or not all(row.get('state') in {'committed', 'superseded'} and row.get('run_delivery_complete') is True for row in targets.values()):
            continue
        for row in targets.values():
            row.pop('frozen', None)
            row.pop('business_result', None)
        complete.append((max(float(row.get('updated_at', 0)) for row in targets.values()), run_id))
    complete.sort(reverse=True)
    keep = {current_run_id} if any(run_id == current_run_id for _stamp, run_id in complete) else set()
    for _stamp, run_id in complete:
        if len(keep) < 128:
            keep.add(run_id)
    for _stamp, run_id in complete:
        if run_id not in keep:
            outbox.pop(run_id)


# LLM: 同锁登记与LRU逐出，不延长验证时钟、不写主账；key包含规范路径和owner。
# 函数用途: 发布一个已校验投影并回收最旧owner缓存。
def _write_store_projection_cache(cache_key: tuple[str, str, str, str], projection: _StoreProjection) -> None:
    """原子写入投影缓存并按上限逐出最旧条目(锁内只做赋值与 LRU 维护)。"""
    with _STORE_PROJECTION_LOCK:
        _STORE_PROJECTION_CACHE[cache_key] = projection
        _STORE_PROJECTION_CACHE.move_to_end(cache_key)
        while len(_STORE_PROJECTION_CACHE) > cache_capacity.resident_owners(_STORE_PROJECTION_MAX_ENTRIES_COUNT):
            _STORE_PROJECTION_CACHE.popitem(last=False)


# 函数用途: 列表排序只读数值型 next_run_at；坏值排到最后，不让单条坏记录拖垮整个计划服务。
def _job_sort_time(job) -> float:
    try:
        value = float(job.get("next_run_at") or 1e30)
    except (TypeError, ValueError):
        return 1e30
    return value if math.isfinite(value) else 1e30


def require_current_monitor(job):
    if retired_workflow(job):
        raise SchedulerStateError(RETIRED_WORKFLOW_MESSAGE, error_code=RETIRED_WORKFLOW_CODE,
                                  details={"effect_outcome": "not_started"})


def _raw_job_due(row, now):
    if not isinstance(row, Mapping) or row.get("status") != "active" or retired_workflow(row):
        return False
    try:
        return 0 < float(row.get("next_run_at") or 0) <= now and float(row.get("backoff_until") or 0) <= now
    except (TypeError, ValueError):
        return False


def _raw_due_rule_keys(job_id, job, now):
    if not _raw_job_due(job, now):
        return
    next_run = float(job["next_run_at"])
    rules = job.get("rules")
    if rules is None:
        yield next_run, job_id, ""
    elif isinstance(rules, (list, tuple)):
        for rule in rules:
            if isinstance(rule, Mapping) and isinstance(rule.get("id"), str):
                yield next_run, job_id, rule["id"]


def _select_waiting_runs(runs: list[dict[str, object]]) -> list[dict[str, object]]:
    """从逐条解析结果中筛出 waiting 行并按 (waiting_since, run_id) 排序(逐字保留原语义)。"""
    selected = [run for run in runs if str(run.get("status") or "") == "waiting"]
    selected.sort(
        key=lambda item: (
            float(item.get("waiting_since") or item.get("started_at") or 0.0),
            str(item["run_id"]),
        )
    )
    return selected


def _process_state(pid: int) -> str:
    """进程状态三态(os.kill 信号 0, P0-4 崩溃恢复的死亡证明, seq1562 收口)。

    alive: 进程存在(含 PermissionError=有进程但无权)。
    dead: ProcessLookupError=明确查无此进程，或 Linux 内核确证进程已退出。
    unverifiable: 其它 OSError 或 pid<=0——调用方必须 fail-closed 保持
    原态, 不得据此归 unknown。
    """
    if pid <= 0:
        return "unverifiable"
    if os.name == "nt":
        from ..common.heartbeat import windows_process_alive

        observed = windows_process_alive(pid)
        return "dead" if observed is False else "alive" if observed is True else "unverifiable"
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "dead"
        except PermissionError:
            return "alive"
        except OSError:
            return "unverifiable"
        return "dead" if linux_process_exited(pid) else "alive"


# LLM: Lease expiry is not proof of death; require a missing PID, confirmed exit or verified PID/starttime mismatch.
#   启动指纹统一用 common.heartbeat.process_start_time 的跨平台字符串；比较走 heartbeat.start_time_relation
#   （唯一三态实现）：只有 different 判死，格式不可比（数字 vs 旧 macOS lstart 文本）、空串、坏值一律 unverifiable。
# 函数用途: 普通 claim 和恢复器共用 runner 三态判断，身份读不出时返回 unverifiable 并阻止接管。
def _runner_liveness(run: dict[str, object]) -> str:
    raw_pid = run.get("runner_pid")
    if isinstance(raw_pid, bool):
        return "unverifiable"
    try:
        pid = int(raw_pid or 0)
    except (TypeError, ValueError):
        return "unverifiable"
    state = _process_state(pid)
    if state == "dead":
        return "dead"
    if state != "alive":
        return "unverifiable"
    recorded_start = run.get("runner_start_time")
    if recorded_start is None:
        return "alive"
    current_start = process_start_time(pid)
    if current_start is None:
        return "unverifiable"
    relation = start_time_relation(recorded_start, current_start)
    return {"same": "alive", "different": "dead"}.get(relation, "unverifiable")


# LLM: Both ordinary claims and crash recovery must use this single expiry/death-proof decision; None means hold the old claim.
#   死亡证明成立后按结构化状态分流：claimed（还没 mark running，动作未开始）转 queued 可重领；running（动作可能已产生
#   副作用）转 unknown 终态、不自动重跑——定时动作的 operation_id 重放（SLP-2B）接好之前，不能把“可能做过”当“没做过”。
# 函数用途: 只在 claim 到期且旧 runner 被证实死亡时生成 queued 或 unknown 过渡，其余情况保留或阻止接管。
def _resolve_expired_claim(
    run: dict[str, object], current: float
) -> dict[str, object] | None:
    if run["status"] not in {"claimed", "running"}:
        return run
    # 租约没到期时只认本机另一个进程的死亡证明：它已确证不在，就不必再等；本进程自己的领取和别处写下的仍等租约。
    if float(run.get("claim_expires_at") or 0.0) > current and (
            run.get("runner_host") != tool_operation_host_id() or run["runner_pid"] == os.getpid()):
        return None
    if _runner_liveness(run) != "dead":
        return None
    if run.get("cancel_requested_at") and run.get("cancel_initiated_by") != "system":
        # 旧调度宿主死亡不代表已启动的孩子和工具退出，原取消重试仍要持有车道。
        return {**_queued_after_dead_runner(run, now=current), "status": "waiting", "waiting_since": current}
    if run["status"] == "running":
        return _unknown_after_dead_runner(run, now=current)
    return _queued_after_dead_runner(run, now=current)


# LLM: 已开跑 run 的执行者死亡后只能落 unknown 终态（与 SLP-2A 之前的崩溃恢复同形）；不清 claim 字段，留作核对证据。
# 函数用途: 生成“执行者已死、动作结果未知”的终态记录，之后不会再被领取。
def _unknown_after_dead_runner(run: dict[str, object], *, now: float) -> dict[str, object]:
    return {**run, "status": "unknown", "ended_at": now, "updated_at": now}


# LLM: This transition is allowed only after _runner_liveness proves the old owner dead; the next claim increments the preserved epoch.
# 函数用途: 清掉死亡 runner 的租约并落成 queued，保留 run 内容供下一位唯一领取者继续。
def _queued_after_dead_runner(run: dict[str, object], *, now: float) -> dict[str, object]:
    return {
        **run,
        "status": "queued",
        "claim_id": "",
        "claimed_at": 0.0,
        "claim_expires_at": 0.0,
        "runner_pid": 0,
        "runner_start_time": None,
        "updated_at": now,
    }


# LLM: New claim_<epoch>_<nonce> tokens fence writes without changing SchedulerService's claim_id-only API; legacy claim_<nonce> means epoch 0.
# 函数用途: 从不透明 claim_id 中提取旧版 epoch 0 或新格式中的正整数 epoch。
def _claim_epoch_from_id(claim_id: str) -> int | None:
    parts = str(claim_id or "").split("_", 2)
    if len(parts) == 2 and parts[0] == "claim":
        return 0
    if len(parts) != 3 or parts[0] != "claim" or not parts[2]:
        return None
    try:
        epoch = int(parts[1])
    except ValueError:
        return None
    return epoch if epoch > 0 else None


# LLM: Every mutation validates both the current opaque claim and its monotonic epoch, fencing stale scheduler workers.
# 函数用途: 同时核对 claim_id 和 epoch，供心跳、释放、运行态变更及终态提交共用。
def _claim_matches(run: dict[str, object], claim_id: str) -> bool:
    expected_id = str(claim_id or "")
    if not expected_id or str(run.get("claim_id") or "") != expected_id:
        return False
    token_epoch = _claim_epoch_from_id(expected_id)
    if token_epoch is None:
        return False
    try:
        current_epoch = int(run.get("claim_epoch") or 0)
    except (TypeError, ValueError):
        return False
    return current_epoch == token_epoch


# LLM: 纯规范化创建输入，幂等摘要包含 execution/precheck/policy/delivery；不同明确策略不能被判成同一登记。
# 函数用途: 构造新的计划记录，落盘及配额由上层原事务负责。
def _new_job_payload(
    *,
    owner: dict[str, str],
    request: SchedulerJobCreateRequest,
    now: float,
) -> dict[str, object]:
    from .execution_policy import normalize_business_context

    business = normalize_business_context(request.business_context, owner['id'])
    if request.rules is not None:
        from .monitor_state import new_monitor
        return new_monitor(owner, request, now)
    normalized_name, normalized_prompt = _validate_name_prompt(request.name,
        request.prompt or (request.name if request.execution_target is not None else ''))
    normalized_schedule = validate_schedule(request.schedule)
    normalized_refs = _normalize_skill_refs(request.skill_refs)
    policy = normalize_policy(request.policy)
    execution = normalize_execution(request.execution)
    target = normalize_execution_target(request.execution_target)
    if normalized_schedule['kind'] == 'event_source':
        execution = {**execution, 'mode': 'isolated'}
    precheck = normalize_precheck(request.precheck)
    postcheck = normalize_postcheck(request.postcheck)
    delivery = normalize_delivery(request.delivery)
    extras = {'delivery_extras': deepcopy(request.delivery_extras)} if request.delivery_extras else {}
    notices = {} if request.notice_policy is None else {'notice_policy': normalize_notice_policy(request.notice_policy)}
    pre = normalize_pre_script(request.pre_script, request.pre_script_inputs)
    if request.credential_targets is not None:
        pre["credential_targets"] = normalize_credential_targets(request.credential_targets)
    else:
        pre["credential_targets"] = []
    _bind_monitor_cards(pre, request.asset_change, owner, request.creator)
    thread = request.thread_id
    if not thread:
        raise ScheduleValidationError("thread_id is required")
    grace = _grace_seconds(request.misfire_grace_seconds, normalized_schedule)
    next_run = _initial_next_run(normalized_schedule, now)
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "name": normalized_name,
                "prompt": normalized_prompt,
                "thread_id": thread,
                "schedule": normalized_schedule,
                "skill_refs": normalized_refs,
                "policy": policy,
                **notices,
                "execution": execution,
                "execution_target": target,
                **({'business_context': business} if business is not None else {}),
                "precheck": precheck,
                **({"postcheck": postcheck} if postcheck is not None else {}),
                **pre,
                "delivery": delivery,
                **extras,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": _JOB_SCHEMA,
        "job_id": f"job_{uuid.uuid4().hex}",
        "owner": dict(owner),
        "name": normalized_name,
        "prompt": normalized_prompt,
        "thread_id": thread,
        "source_thread_id": request.source_thread_id,
        "source_task_id": request.source_task_id,
        **({'business_context': business} if business is not None else {}),
        "creator": deepcopy(request.creator),
        "definition_generation": 1,
        "run_count": 0,
        "schedule": normalized_schedule,
        "status": "active",
        "next_run_at": next_run,
        "misfire_grace_seconds": grace,
        "delivery": delivery,
        **extras,
        "skill_refs": normalized_refs,
        "policy": policy,
        **notices,
        "execution": execution,
        "precheck": precheck,
        "postcheck": postcheck,
        "execution_target": target,
        **pre,
        "consecutive_failures": 0,
        "backoff_until": 0.0,
        "source_request_id": request.source_request_id,
        "create_fingerprint": fingerprint,
        "version": 1,
        "created_at": now,
        "updated_at": now,
        "paused_at": 0.0,
        "paused_reason": "",
        "deleted_at": 0.0,
        "last_run_at": 0.0,
        "last_run_status": "",
        "last_error_code": "",
    }


# LLM: 只改显式 patch，保留未给出的对象和已确认 checkpoint；已预留 run 的快照不在这里改写。
# 函数用途: 校验计划和通知更新并增加版本，让新周期读取新的完整策略；不改来源或已预留运行。
def _updated_job(
    job: dict[str, object], patch: dict[str, object], *, now: float
) -> dict[str, object]:
    if job.get("rules") is not None or "rules" in patch:
        from .monitor_state import update_monitor
        return update_monitor(job, patch, now)
    name = str(patch.get("name") if "name" in patch else job["name"])
    prompt = str(patch.get("prompt") if "prompt" in patch else job["prompt"])
    normalized_name, normalized_prompt = _validate_name_prompt(name, prompt)
    schedule = validate_schedule(patch.get("schedule") if "schedule" in patch else job["schedule"])
    skill_refs = _normalize_skill_refs(
        patch.get("skill_refs") if "skill_refs" in patch else job.get("skill_refs")
    )
    grace = patch.get("misfire_grace_seconds", job.get("misfire_grace_seconds"))
    if ("schedule" in patch and "misfire_grace_seconds" not in patch and job["schedule"]
            and grace == default_misfire_grace_seconds(job["schedule"])):
        # 没另外定过的，改了时间以后按新时间的默认来，否则会被当成用户自己定的，错过了不补跑。
        grace = None
    grace = _grace_seconds(grace, schedule)
    next_run = float(job.get("next_run_at") or 0.0)
    if schedule != job["schedule"]:
        next_run = _initial_next_run(schedule, now)
    return {
        **with_delivery_extras(job, patch),
        "name": normalized_name,
        "prompt": normalized_prompt,
        "schedule": schedule,
        "skill_refs": skill_refs,
        "misfire_grace_seconds": grace,
        "next_run_at": next_run,
        "policy": normalize_policy(patch.get("policy") if "policy" in patch else job.get("policy")),
        "execution": {**normalize_execution(patch.get("execution") if "execution" in patch else job.get("execution")),
            **({'mode': 'isolated'} if schedule['kind'] == 'event_source' else {})},
        "precheck": normalize_precheck(patch.get("precheck") if "precheck" in patch else job.get("precheck")),
        "postcheck": normalize_postcheck(patch.get("postcheck") if "postcheck" in patch else job.get("postcheck")),
        # 无关编辑保留旧目标原貌，避免抹掉回退版本所需的字段。
        "execution_target": (normalize_execution_target(patch["execution_target"]) if "execution_target" in patch
                             else deepcopy(job.get("execution_target"))),
        "delivery": normalize_delivery(patch.get("delivery") if "delivery" in patch else job.get("delivery")),
        **_updated_pre_script_fields(job, patch),
        "updated_at": now,
        "version": int(job["version"]) + 1,
    }


# 函数用途: 更新时保留或替换先跑脚本；取消时显式清空为 None，旧版本读到 None 也等于没有先跑脚本。
# 先跑脚本名：一个固定脚本的名字（不含空白和斜杠）。
_PRE_SCRIPT_ID = re.compile(r"[^\s/\\]{1,128}")
# 先跑脚本的输入参数 JSON 上限（字节）；超了在创建或修改监控时就拒绝并说明原因。
_PRE_SCRIPT_INPUTS_MAX_BYTES = 8192


def _bind_monitor_cards(fields, change, owner, creator):
    """沿用已授权的监控归属；撤销只能恢复原前像，不能把旧引用改签给其他人。"""
    bindings = getattr(change, 'credential_bindings', None)
    # 显式空字典表示前台没有选到卡，不能把之后提交的卡当作旧版授权。
    if bindings is None or not fields.get('pre_script') or not fields.get('credential_targets'):
        return
    if change.reverted_revision is not None:
        fields['credential_bindings'] = deepcopy(bindings)
    else:
        fields['credential_bindings'] = {
            target: {**bindings[target], 'owner': dict(owner), 'creator': deepcopy(creator)}
            for target in fields['credential_targets'] if target in bindings
        }


# LLM: 只做形态校验与规范化（origin或系统别名），不读凭据、不改调度账；非法项明确拒绝不猜。
# 函数用途: 规范化监控声明的凭据目标列表。
def normalize_credential_targets(raw) -> list[str]:
    from ..user_space.task_credential_groups import parse_credential_target
    from ..user_space.task_credential_storage import CredentialInputError
    from ..user_space.task_credential_verification import SPACE_CREDENTIAL_JOB_TARGETS_COUNT
    from .monitor_state import MonitorAssetInputError

    if not isinstance(raw, list) or len(raw) > SPACE_CREDENTIAL_JOB_TARGETS_COUNT:
        raise MonitorAssetInputError("TOOL_INVALID_ARGUMENTS",
                                     f"credential_targets 必须是最多 {SPACE_CREDENTIAL_JOB_TARGETS_COUNT} 项的字符串数组")
    normalized: list[str] = []
    for item in raw:
        try:
            _kind, value = parse_credential_target(item)
        except CredentialInputError as exc:
            raise MonitorAssetInputError("TOOL_INVALID_ARGUMENTS", str(exc)) from exc
        if value not in normalized:
            normalized.append(value)
    return normalized


# 函数用途: 规范监控保存的先跑脚本名与输入；空名表示不先跑脚本。
def normalize_pre_script(script_id: object, inputs: object = None) -> dict[str, object]:
    name = str(script_id or "").strip()
    if not name:
        return {}
    if not _PRE_SCRIPT_ID.fullmatch(name):
        raise ScheduleValidationError("pre_script 必须是一个固定脚本的名字（不含空白和斜杠，最多 128 字符）")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise ScheduleValidationError("pre_script_inputs 必须是 JSON 对象")
    try:
        encoded = json.dumps(inputs, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ScheduleValidationError("pre_script_inputs 必须是可序列化的 JSON 对象") from exc
    if len(encoded.encode("utf-8")) > _PRE_SCRIPT_INPUTS_MAX_BYTES:
        raise ScheduleValidationError(f"pre_script_inputs 过大（上限 {_PRE_SCRIPT_INPUTS_MAX_BYTES} 字节）")
    return {"pre_script": name, "pre_script_inputs": json.loads(encoded)}


# 函数用途: 按更新补丁得到新的先跑脚本字段；补丁未提及时沿用原值，传空名表示取消。
def _updated_pre_script(job: dict, patch: dict) -> dict[str, object]:
    if "pre_script" not in patch and "pre_script_inputs" not in patch:
        return normalize_pre_script(job.get("pre_script"), job.get("pre_script_inputs"))
    name = patch["pre_script"] if "pre_script" in patch else job.get("pre_script")
    inputs = patch["pre_script_inputs"] if "pre_script_inputs" in patch else job.get("pre_script_inputs")
    return normalize_pre_script(name, inputs)


def _updated_pre_script_fields(job, patch):
    fields = _updated_pre_script(job, patch)
    if fields:
        return fields
    return {"pre_script": None, "pre_script_inputs": None} if ("pre_script" in job or "pre_script" in patch) else {}


def _direct_script(view):
    target = view.get('execution_target') or {}
    if target.get('kind') == 'script':
        return target['asset_id']
    tool = view.get('tool') or {}
    if tool.get('name') == 'scripts':
        return tool['arguments'].get('script_id')
    return None


def _monitor_scripts(job):
    """只比较脚本引用，包括旧监控的直接执行目标和工具规则。"""
    return job.get('pre_script'), {view.get('id', ''): script for view in job.get('rules') or [job]
                                   if (script := _direct_script(view))}


def _run_script_matches(scripts, run):
    pre_script, direct = scripts
    return pre_script == run.get('pre_script') and direct.get(run.get('rule_id', '')) == _direct_script(run)


def _legacy_run_targets(job, run):
    """旧排队轮不能借用不同脚本或不同代次的授权。"""
    from .monitor_state import _view

    rule = next((r for r in job.get('rules') or () if r['id'] == run.get('rule_id')), None)
    view = _view(job, rule) if rule else job
    if job['credential_targets'] and (
        bool(job.get('rules')) != bool(rule) or run.get('owner') != job.get('owner')
        or not run_matches_definition(view, run) or not _run_script_matches(_monitor_scripts(job), run)
    ):
        raise SchedulerStateError(
            "旧排队轮与当前监控的脚本或定义代次不一致，无法确认原凭据绑定，未启动。",
            error_code="SCHEDULER_CONFLICT",
            details={"effect_outcome": "not_started", "next_action": "请先取消旧轮，再核对监控脚本和 credential_targets 后重新运行。"},
        )
    return {**run, 'credential_targets': job['credential_targets'].copy()}


# LLM: New durable runs start at epoch 0; every executable claim advances it and embeds it in claim_id for CAS validation.
# 函数用途: 构造初始 queued run，冻结通知策略、带版本通知绑定及 scheduler 持久字段，供普通领取与恢复流程沿同一 epoch 递增。
def _reserved_run(
    job: dict[str, object],
    *,
    trigger: str,
    scheduled_for: float,
    dispatch_after: float,
    now: float,
) -> dict[str, object]:
    if job.get('script_repair') and trigger == 'manual':
        raise SchedulerConflictError('脚本出错，监控正在等用户决定，未重跑。请先确认修改或暂停。')
    run_id = f"srun_{uuid.uuid4().hex}"
    execution = normalize_execution(job.get("execution"))
    policy = normalize_policy(job.get("policy"))
    payload = {
        "schema_version": _RUN_SCHEMA,
        "run_id": run_id,
        "job_id": str(job["job_id"]),
        "rule_id": str(job.get("rule_id") or ""),
        "use_llm": False if job.get('execution_target') is not None else job.get("use_llm", True),
        "tool": deepcopy(job.get("tool")),
        "creator": deepcopy(job.get("creator")),
        "job_version": int(job["version"]),
        "definition_generation": definition_generation(job),
        "definition_status": str(job.get("status") or "active"),
        "owner": deepcopy(job["owner"]),
        "thread_id": f"thread-{run_id}" if execution["mode"] == "isolated" else str(job["thread_id"]),
        "origin_thread_id": str(job.get("source_thread_id") or job["thread_id"]),
        "source_thread_id": str(job.get("source_thread_id") or job["thread_id"]),
        "execution": execution,
        "precheck": deepcopy(job.get("precheck")),
        "postcheck": deepcopy(job.get("postcheck")),
        "execution_target": deepcopy(job.get('execution_target')),
        "execution_definition_ref": deepcopy((job.get('execution_target') or {}).get('execution_definition_ref')),
        "delivery": normalize_delivery(job.get("delivery")),
        **({'delivery_extras': deepcopy(job['delivery_extras'])} if job.get('delivery_extras') else {}),
        "notification_binding": deepcopy(normalize_notification_binding(job.get('notification_binding'))),
        "precheck_checkpoint": deepcopy(job.get("precheck_checkpoint")),
        "source_task_id": str(job.get("source_task_id") or ""),
        **({'business_context': deepcopy(job['business_context'])} if job.get('business_context') is not None else {}),
        "name": str(job["name"]),
        "prompt": str(job.get("prompt") or job["name"]),
        "skill_refs": deepcopy(job.get("skill_refs") or []),
        "trigger": trigger,
        "scheduled_for": float(scheduled_for),
        "dispatch_after": float(dispatch_after),
        "queue_deadline_at": now + policy["queue_timeout_seconds"] if policy["queue_timeout_seconds"] else 0.0,
        **({"run_timeout_seconds": policy["run_timeout_seconds"]} if policy.get("run_timeout_seconds") else {}),
        "misfire_policy": policy["misfire"],
        "lateness_seconds": max(0.0, now - scheduled_for),
        "status": "queued",
        "wake_signal_id": "",
        "claim_id": "",
        "claim_epoch": 0,
        "claimed_at": 0.0,
        "claim_expires_at": 0.0,
        "created_at": now,
        "updated_at": now,
        "started_at": 0.0,
        "ended_at": 0.0,
        "delivery_status": "",
        "delivery_reason": "",
        "response": "",
        "error_code": "",
        "error_message": "",
    }
    pending = (job.get('pending_rounds') or {}).get(payload['rule_id'])
    if (trigger == 'due' and policy['misfire'] == 'coalesce' and pending
            and pending['definition_generation'] == payload['definition_generation']):
        payload['pending_rounds'] = deepcopy(pending)
    # 旧定义在锁内提交时接管，锁外草稿须保留缺字段与显式空列表的区别。
    if "credential_targets" in job:
        payload["credential_targets"] = job["credential_targets"].copy()
        if "credential_bindings" in job:
            payload["credential_bindings"] = deepcopy(job["credential_bindings"])
    if job.get("pre_script"):
        payload.update(pre_script=str(job["pre_script"]), pre_script_inputs=deepcopy(job.get("pre_script_inputs") or {}))
    if (job.get('schedule') or {}).get('kind') == 'event_source':
        state = job['event_source_state'][str(job.get('rule_id') or '')]
        payload.update(event_source={'generation': state['generation'], 'source': deepcopy(job['schedule']['source'])}, event_batch=[])
    return payload


def _terminal_misfire_run(
    job: dict[str, object],
    *,
    scheduled_for: float,
    now: float,
) -> dict[str, object]:
    return {
        **_reserved_run(
            job,
            trigger="due",
            scheduled_for=scheduled_for,
            dispatch_after=now,
            now=now,
        ),
        "status": "skipped",
        "ended_at": now,
        "error_code": "SCHEDULER_MISFIRE_GRACE_EXPIRED",
        "error_message": "scheduled occurrence exceeded its configured misfire grace",
    }


def _due_pickup_slot(job, current, scheduled_for, grace_start, *, overlap):
    """返回唯一可预留时点。过期旧时点单独留痕，不替下一正常时点作跳过决定。"""
    grace = int(job["misfire_grace_seconds"])
    schedule = job["schedule"]
    if not overlap and uses_interval_window(job):
        interval = int(schedule["every_seconds"])
        # 首个时点沿用原值，跨期才按锚点定位。两个分支都要核对本轮宽限。
        if current >= scheduled_for + interval:
            scheduled_for = grace_start = compute_next_run(schedule, after=current) - interval
    return scheduled_for if current - grace_start <= grace else None


def _advance_after_reservation(job: dict[str, object], now: float, *, after: float) -> dict[str, object]:
    schedule = validate_schedule(job["schedule"])
    next_run = (
        0.0 if schedule["kind"] == "at" else float(compute_next_run(schedule, after=after) or 0.0)
    )
    return {
        **job,
        "next_run_at": next_run,
        "updated_at": now,
        "version": int(job["version"]) + 1,
    }


def _advance_after_misfire(job: dict[str, object], now: float, *, after: float) -> dict[str, object]:
    schedule = validate_schedule(job["schedule"])
    if schedule["kind"] == "at":
        return {
            **job,
            "status": "paused",
            "next_run_at": 0.0,
            "paused_at": now,
            "paused_reason": "misfire_grace_expired",
            "updated_at": now,
            "version": int(job["version"]) + 1,
            "last_run_at": now,
            "last_run_status": "skipped",
            "last_error_code": "SCHEDULER_MISFIRE_GRACE_EXPIRED",
        }
    return {
        **job,
        "next_run_at": float(compute_next_run(schedule, after=after) or 0.0),
        "updated_at": now,
        "version": int(job["version"]) + 1,
        "last_run_at": now,
        "last_run_status": "skipped",
        "last_error_code": "SCHEDULER_MISFIRE_GRACE_EXPIRED",
    }


def _pending_rounds_after(job, run):
    # 每条规则一段待核实的时间范围，不展开积压，也不自动重放可能有副作用的旧轮。
    # 原轮过期被系统撤权，不能用 run_matches_definition 把它算成已完成。
    if run.get('trigger') != 'due':
        return job
    key = run.get('rule_id') or ''
    pending = dict(job.get('pending_rounds') or {})
    if run.get('status') == 'done' and run.get('pending_rounds') and pending.get(key) == run['pending_rounds']:
        pending.pop(key)
    elif run.get('cancel_reason') == watchdog.RUN_BUDGET_CODE and run.get('misfire_policy') == 'coalesce':
        view = next((r for r in job.get('rules') or () if r['id'] == key), None) if key else job
        if (not view or definition_generation(view) != run.get('definition_generation')
                or normalize_policy(view.get('policy'))['misfire'] != 'coalesce'):
            return job
        schedule = view.get('schedule') or {}
        if schedule.get('kind') not in ('every', 'cron'):
            return job
        start = run['scheduled_for']
        previous = run.get('pending_rounds') or {}
        if not previous and compute_next_run(schedule, after=start) > run['started_at']:
            return job
        pending[key] = {'from_at': min(start, previous.get('from_at', start)), 'through_at': run['started_at'],
                        'run_id': run['run_id'], 'definition_generation': run['definition_generation']}
    else:
        return job
    updated = dict(job)
    if pending:
        updated['pending_rounds'] = pending
    else:
        updated.pop('pending_rounds', None)
    return updated


def _current_monitor_definition(job, run):
    from .monitor_state import _view

    if job.get('rules') is None:
        return run_matches_definition(job, run)
    rule = next((row for row in job['rules'] if row['id'] == run.get('rule_id')), None)
    return rule is not None and run_matches_definition(_view(job, rule), run)


# LLM: 原终态事务同时提交失败策略与 checkpoint；只有 done 且预检定义未变可确认摘要，不以模型正文判断成功。
# 函数用途: 将一次运行的结果投回 job，保留暂停/删除及自然周期语义。
def _job_after_run(
    job: dict[str, object],
    run: dict[str, object],
    *,
    now: float,
    overlap_policy: str = "backlog",
) -> dict[str, object]:
    if job.get("rules") is not None:
        from .monitor_state import finish_rule
        return finish_rule(job, run, now, overlap_policy=overlap_policy)
    updated = {
        **job,
        "last_run_at": now,
        "last_run_status": str(run["status"]),
        "last_error_code": str(run.get("error_code") or ""),
        "updated_at": now,
        "version": int(job["version"]) + 1,
    }
    if not run_matches_definition(job, run):
        return updated
    updated = apply_run_policy(updated, run, now=now)
    schedule = updated["schedule"]
    next_run = float(updated.get("next_run_at") or 0.0)
    started = float(run.get("started_at") or 0.0)
    # 只处理执行期间占住同一车道的到期周期。在原终态事务提交新时刻，重启无需另扫欠账。
    if (updated["status"] == "active" and schedule["kind"] == "every"
            and 0 < next_run <= now and 0 < started <= now):
        next_slot = float(compute_next_run(schedule, after=now))
        slot = next_slot - int(schedule["every_seconds"])
        # 开工前已到期且未被开工事务合并的时点仍待派发。只折叠开工后跨过的执行重叠。
        if covers_queued_intervals(job, run, started):
            if started < next_run:
                updated["next_run_at"] = next_slot
        elif overlap_policy == "skip" and started <= next_run:
            updated["next_run_at"] = next_slot
        elif overlap_policy == "coalesce" and slot >= max(started, next_run):
            updated["next_run_at"] = slot
            # 周期身份沿原时刻保留，派发宽限从单飞车道实际释放后开始。
            updated["coalesced_occurrences"] = {**(job.get("coalesced_occurrences") or {}),
                str(job.get("rule_id") or ""): {"scheduled_for": slot, "released_at": now,
                                                "definition_generation": definition_generation(job)}}
    observation = run.get("precheck_observation") or {}
    # P1-1 先收口、投递仍 pending 的轮次不在这里提交观察：送达后由 record_terminal_delivery 补提交，
    #   保持"预检观察在结果送达前一直保留"，投递始终失败时下一轮仍能看到变化。
    if (run.get("status") == "done" and observation.get("status") == "changed"
            and run.get("precheck") == job.get("precheck") and run.get("delivery_status") != "pending"):
        updated["precheck_checkpoint"] = {
            "fingerprint": observation["fingerprint"], "run_id": run["run_id"], "confirmed_at": now,
        }
    if (
        job["status"] != "deleted"
        and run.get("trigger") in ("due", "stall_makeup")
        and validate_schedule(job["schedule"])["kind"] == "at"
    ):
        updated.update(
            {
                "status": "paused",
                "paused_at": now,
                "paused_reason": "one_shot_finished",
                "next_run_at": 0.0,
            }
        )
    return updated


# LLM: P1-1 让投递未完成的轮次先收口，_job_after_run 不提交此时的预检观察；同一唤醒重投送达后在原写事务里补提交。
#   预检定义已改、运行已不匹配当前定义（含规则）或已有更晚的检查点时不提交，宁可下一轮再看一次变化。
# 函数用途: 送达后把本轮预检观察提交为检查点，返回更新后的 job（不满足条件时原样返回）。
def _commit_delivered_precheck(job, run, *, now: float):
    observation = run.get("precheck_observation") or {}
    if run.get("status") != "done" or observation.get("status") != "changed":
        return job
    view = job
    if job.get("rules") is not None:
        from .monitor_state import _view, merge_rule_view

        rules = [rule for rule in job["rules"] if rule["id"] == run.get("rule_id")]
        if not rules:
            return job
        view = _view(job, rules[0])
        view.pop("rules", None)
    current = view.get("precheck_checkpoint") or {}
    if (not run_matches_definition(view, run) or run.get("precheck") != view.get("precheck")
            or float(current.get("confirmed_at") or 0.0) > float(run.get("ended_at") or 0.0)):
        return job
    view = {**view, "precheck_checkpoint": {
        "fingerprint": observation["fingerprint"], "run_id": run["run_id"], "confirmed_at": now,
    }}
    return merge_rule_view(job, view) if job.get("rules") is not None else view


# LLM: Claimed and waiting completion paths share this bounded terminal payload. Lifecycle
# authority remains at their callers; this helper only normalizes persisted result fields.
# 函数用途: 生成一条定时执行的统一终态记录，避免不同收口入口写出不同字段。
def _terminal_run_payload(
    run: dict[str, object],
    result: SchedulerRunFinish,
    *,
    now: float,
) -> dict[str, object]:
    if run.get("cancel_requested_at") and run.get("pending_effects"):
        from .monitor_attention import CANCEL_UNCONFIRMED_CODE

        # 停止回执只确认资源退出，不证明已准入的操作没有发生。直结与 waiting 走同一终态合同。
        run = {**run, "cancel_cleanup_confirmed": False}
        result = replace(result, status="unknown", error_code=CANCEL_UNCONFIRMED_CODE, reexecutable=False,
                         error_message="本轮已停止，但仍有操作结果未确认，不会自动重做。")
    if result.status == 'done' and (run.get('pre_script_observation') or run.get('target_outcome')):
        from .script_repair import script_failure
        if failure := script_failure(run):
            details = failure[1]
            result = replace(result, status='failed', error_code=details.get('error_code') or 'SCHEDULER_PRE_SCRIPT_FAILED',
                             error_message=details.get('error_message') or '监控脚本运行失败，本轮没有完成。')
    terminal = {
        **run,
        "status": result.status,
        "ended_at": now,
        "updated_at": now,
        "claim_id": "",
        "claim_expires_at": 0.0,
        "response": result.response[:4000],
        "delivery_status": result.delivery_status[:80],
        "delivery_reason": result.delivery_reason[:160],
        "error_code": result.error_code[:120],
        "error_message": result.error_message[:500],
        **({'model_call_count': result.model_call_count} if result.model_call_count is not None else {}),
        **({'failure_kind': result.failure_kind} if result.failure_kind else {}),
        **({'postcheck_observation': bounded_obs}
           if (bounded_obs := _bounded_postcheck_observation(result.postcheck_observation)) is not None
           else {}),
    }
    if result.error_code == "SCHEDULER_HEARTBEAT_START_FAILED":
        terminal["heartbeat_start_failures"] = 2
    if result.transcript_delivered:
        terminal["transcript_delivered"] = True
    else:
        terminal.pop("transcript_delivered", None)
    effects = dict(run.get("effect_receipts") or {})
    keys = list(run.get("idempotency_keys") or ())
    target = None
    if isinstance(run.get("target_outcome"), dict):
        from .execution import target_outcome_for_run

        target = target_outcome_for_run(run)
    if target is not None and target["status"] == "succeeded":
        # 目标结果已经在原 claim 下持久化。重试只引用它，保留原执行目录和结果账。
        effects["target:execution"] = {"run_id": target["run_id"], "status": "succeeded"}
        if "target:execution" not in keys:
            keys.append("target:execution")
    if (result.failure_stage or result.reexecutable is not None or 'effect_receipts' in run
            or 'reexecutable' in run or effects):
        can_retry = (run.get('reexecutable') is not False and not _is_effect_unknown(terminal)
                     and result.reexecutable is not False)
        terminal.update({
            "effect_receipts": effects,
            "idempotency_keys": keys,
            "failure_stage": result.failure_stage or (
                "postcheck" if result.postcheck_observation is not None else "execution"
            ) if result.status in {"failed", "unknown"} else "",
            "reexecutable": can_retry,
        })
    return terminal


def _bounded_postcheck_observation(observation: object) -> dict[str, object] | None:
    """裁切 postcheck_observation，确保检查结果列表不超过 8 条。"""
    if not isinstance(observation, dict):
        return None
    bounded = dict(observation)
    checks = bounded.get("checks")
    if isinstance(checks, (list, tuple)):
        bounded["checks"] = list(checks)[:8]
    return bounded


def _hold_for_repair(job, run, now, *, previous):
    from .monitor_attention import is_partial_result, run_is_uncertain
    from .script_repair import needs_decision, repair_question, script_failure

    # 同一终态事务的失败策略可能已经暂停监控，资格和代次以策略执行前的定义为准。
    eligible = previous['status'] == 'active' and (
        job['status'] == 'active' or job.get('paused_reason') == 'consecutive_failures')
    if (not eligible or run['status'] != 'failed' or run_is_uncertain(run) or is_partial_result(run)
            or not needs_decision(run) or not run_matches_definition(previous, run)):
        return job, ''
    script_id, _ = script_failure(run)
    held = sync_definition_generations({**job, 'status': 'paused', 'paused_reason': 'script_repair',
                                        'paused_at': now}, previous, retire=True)
    held['script_repair'] = {**(run.get('script_repair') or {}), 'script_id': script_id, 'run_id': run['run_id'],
                             'generation': definition_generation(held)}
    return held, repair_question(job, run)


def _is_effect_unknown(terminal: dict[str, object]) -> bool:
    """结构化判定本次终态是否属于副作用结果未知（保留只读调查，但禁止自动重跑业务副作用）。"""
    from .active_run_closeout import (
        _TOOL_OUTCOME_UNKNOWN_REASON,
        SCHEDULED_TASK_FOLLOW_UP_UNREADABLE,
        SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN,
    )
    from .monitor_attention import CANCEL_UNCONFIRMED_CODE, STOP_INTERRUPTED_CODE

    if str(terminal.get("status") or "") == "unknown" or terminal.get("pending_effects"):
        return True
    error_code = str(terminal.get("error_code") or "")
    if error_code in {
        SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN,
        _TOOL_OUTCOME_UNKNOWN_REASON,
        SCHEDULED_TASK_FOLLOW_UP_UNREADABLE,
        STOP_INTERRUPTED_CODE,
        CANCEL_UNCONFIRMED_CODE,
        "OUTCOME_UNKNOWN",
        "RUN_OUTCOME_UNKNOWN",
        "SCHEDULER_RUN_OUTCOME_UNKNOWN",
        "SCHEDULER_RUNNER_DIED",
        "SCHEDULER_POSTCHECK_UNAVAILABLE",
        "POSTCHECK_ROOT_UNAVAILABLE",
    }:
        return True
    target_outcome = terminal.get("target_outcome")
    return isinstance(target_outcome, dict) and target_outcome.get("effect_outcome") == "unknown"


def _bounded_failure_context(terminal: dict[str, object], streak_count: int) -> dict[str, object]:
    """构造单次 failure_investigation 所需的有界（<= 4096 字节）失败上下文。"""
    observation = terminal.get("postcheck_observation")
    if isinstance(observation, dict):
        postcheck_summary: dict[str, object] = {
            "status": str(observation.get("status") or ""),
            "failure_kind": str(observation.get("failure_kind") or ""),
            "checks": list(observation.get("checks") or [])[:4],
        }
    else:
        postcheck_summary = {}
    context: dict[str, object] = {
        "failed_run_id": str(terminal.get("run_id") or ""),
        "error_code": str(terminal.get("error_code") or "")[:128],
        "failure_kind": str(terminal.get("failure_kind") or "")[:64],
        "status": str(terminal.get("status") or ""),
        "effect_unknown": _is_effect_unknown(terminal),
        "streak_count": int(streak_count),
        "postcheck_summary": postcheck_summary,
    }
    raw = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > 4096 and postcheck_summary:
        context["postcheck_summary"] = {
            "status": postcheck_summary.get("status", ""),
            "failure_kind": postcheck_summary.get("failure_kind", ""),
            "checks": [],
        }
    return context


def _apply_failure_streak_and_followups(
    store: dict[str, object],
    job: dict[str, object],
    terminal: dict[str, object],
    *,
    now: float,
    matched_definition: bool = True,
) -> dict[str, object]:
    """在终态事务内维护连续失败计数，并按配置原子预约最多一次调查与单次重试。"""
    updated = dict(job)
    trigger = str(terminal.get("trigger") or "")
    status = str(terminal.get("status") or "")
    run_id = str(terminal.get("run_id") or "")
    existing_streak = updated.get("failure_streak")
    if terminal.get('cancel_initiated_by') == 'system':
        return updated
    if trigger == ADOPTION_TRIGGER:
        return updated  # 整理轮不是业务轮：不清零、不累加连续失败，也不预约调查或重试。
    if trigger == "failure_investigation":
        if isinstance(existing_streak, dict) and existing_streak.get("investigation_run_id") == run_id:
            updated["failure_streak"] = {**existing_streak, "investigation_status": status}
        return updated
    if not matched_definition:
        return updated
    if status == "done":
        if "failure_streak" in updated:
            updated["failure_streak"] = None
        return updated
    if status not in ("failed", "unknown"):
        return updated

    if isinstance(existing_streak, dict) and int(existing_streak.get("count") or 0) > 0:
        streak: dict[str, object] = {
            "started_run_id": str(existing_streak.get("started_run_id") or run_id),
            "first_failed_at": float(existing_streak.get("first_failed_at") or now),
            "last_failed_at": float(now),
            "count": int(existing_streak.get("count") or 0) + 1,
            "investigation_run_id": str(existing_streak.get("investigation_run_id") or ""),
            "investigation_status": str(existing_streak.get("investigation_status") or ""),
            "retry_run_id": str(existing_streak.get("retry_run_id") or ""),
        }
    else:
        streak = {
            "started_run_id": run_id,
            "first_failed_at": float(now),
            "last_failed_at": float(now),
            "count": 1,
            "investigation_run_id": "",
            "investigation_status": "",
            "retry_run_id": "",
        }

    from .script_repair import needs_decision

    if needs_decision(terminal):
        # 该轮已经交给模型排查，不再按 on_failure 另约调查或重试。
        updated["failure_streak"] = streak
        return updated
    effect_unknown = _is_effect_unknown(terminal)
    policy = updated.get("policy") if isinstance(updated.get("policy"), dict) else {}
    on_failure = policy.get("on_failure") if isinstance(policy, dict) else None
    runs_map = store.setdefault("runs", {})
    if isinstance(on_failure, dict) and str(updated.get("status") or "") != "deleted":
        if (
            on_failure.get("investigate")
            and int(streak["count"]) >= int(on_failure.get("after_failures") or 1)
            and not streak["investigation_run_id"]
        ):
            inv_run = _reserved_run(
                updated,
                trigger="failure_investigation",
                scheduled_for=float(now),
                dispatch_after=float(now),
                now=float(now),
            )
            inv_prompt = str(on_failure.get("prompt") or "").strip() or (
                "调查定时任务连续失败原因并给出只读核查结论与修复建议，不主动重跑原业务副作用。"
            )
            inv_run.update(
                {
                    "use_llm": True,
                    "tool": None,
                    "execution_target": None,
                    "execution_definition_ref": None,
                    "precheck": None,
                    "postcheck": None,
                    "prompt": inv_prompt,
                    "effect_policy": "read_only",
                    "failure_context": _bounded_failure_context(terminal, int(streak["count"])),
                }
            )
            inv_run.pop("event_source", None)
            inv_run.pop("event_batch", None)
            runs_map[str(inv_run["run_id"])] = inv_run
            streak["investigation_run_id"] = str(inv_run["run_id"])
            streak["investigation_status"] = "queued"

        # 仅当连续失败第 1 次、终态为明确业务失败（排除 unknown 及未知副作用码）且任务仍激活时预约单次重试。
        if (
            on_failure.get("retry_once")
            and int(streak["count"]) == 1
            and not streak["retry_run_id"]
            and status == "failed"
            and not effect_unknown
            and terminal.get("reexecutable") is not False
            and str(updated.get("status") or "") == "active"
            and bool(updated.get("enabled", True))
        ):
            backoff_seconds = int(policy.get("failure_backoff_seconds") or 0)
            retry_at = float(now) + float(max(backoff_seconds, 60))
            retry_run = _reserved_run(
                updated,
                trigger="failure_retry",
                scheduled_for=retry_at,
                dispatch_after=retry_at,
                now=float(now),
            )
            if terminal.get("reexecutable") is True:
                retry_run.update({
                    "effect_receipts": deepcopy(terminal.get("effect_receipts", {})),
                    "idempotency_keys": list(terminal.get("idempotency_keys") or ()),
                    "failure_stage": terminal.get("failure_stage", ""),
                    "reexecutable": True,
                    "retry_source_run_id": run_id,
                })
                if "target:execution" in retry_run["effect_receipts"]:
                    for field_name in ("target_outcome", "structured_result", "execution_root_ref"):
                        if field_name in terminal:
                            retry_run[field_name] = deepcopy(terminal[field_name])
            if isinstance(terminal.get("event_source"), dict):
                frozen_source = deepcopy(terminal["event_source"])
                batch = deepcopy(list(terminal.get("event_batch") or []))
                rendered_prompt = str(terminal.get("prompt") or "")
                if batch and '"event_batch":' not in rendered_prompt:
                    from .event_sources import event_model_prompt

                    rendered_prompt = event_model_prompt(str(retry_run.get("prompt") or ""), batch)
                retry_run["event_source"] = frozen_source
                retry_run["event_batch"] = batch
                if type(frozen_source.get("generation")) is int and frozen_source["generation"] >= 1:
                    retry_run["definition_generation"] = frozen_source["generation"]
                if rendered_prompt:
                    retry_run["prompt"] = rendered_prompt
            queue_timeout = int(policy.get("queue_timeout_seconds") or 0)
            if queue_timeout > 0:
                retry_run["queue_deadline_at"] = retry_at + float(queue_timeout)
            runs_map[str(retry_run["run_id"])] = retry_run
            streak["retry_run_id"] = str(retry_run["run_id"])

    updated["failure_streak"] = streak
    return updated


# LLM: 一次性计划过了补跑宽限就不能直接恢复；拒绝原因写清目标时刻、当前时刻、宽限秒数和下一步，供模型与用户直接照做。
# 函数用途: 计算恢复后的下一次执行时刻；一次性计划已过宽限时拒绝恢复。
def _resume_next_run(job: dict[str, object], current: float) -> float:
    schedule = validate_schedule(job["schedule"])
    if schedule["kind"] == "at":
        target = schedule_timestamp(schedule)
        grace = int(job["misfire_grace_seconds"])
        if current - target > grace:
            target_iso = datetime.fromtimestamp(target, timezone.utc).isoformat().replace("+00:00", "Z")
            current_iso = datetime.fromtimestamp(current, timezone.utc).isoformat().replace("+00:00", "Z")
            raise ScheduleValidationError(
                f"一次性计划的执行时间 {target_iso} 已超过补跑宽限 {grace} 秒（当前时间 {current_iso}），不能直接恢复。"
                "下一步：用 schedule 的 update 把 at 改成未来的绝对时间（ISO-8601）后再恢复，或删除这条计划。"
            )
        return max(target, current + _MANUAL_DISPATCH_DELAY_SECONDS)
    return float(compute_next_run(schedule, after=current) or 0.0)


def _regular_plan(plan, now):
    """周期计划最晚排在下一个时点。比再下一个时点还晚，说明它是按被拨回之前的墙钟排的。"""
    if plan.get("rules"):
        from .monitor_state import _project

        rules = [_regular_plan(rule, now) for rule in plan["rules"]]
        changed = any(new is not old for new, old in zip(rules, plan["rules"], strict=True))
        return _project({**plan, "rules": rules}) if changed else plan
    schedule = validate_schedule(plan["schedule"])
    if schedule["kind"] not in ("every", "cron") or not plan.get("next_run_at"):
        return plan
    if schedule["kind"] == "every" and now < schedule["anchor_at"] < plan["next_run_at"]:
        # 起点已经过了一次，也是旧时钟定的。保持间隔的相位，挪到现在之前。用户指定的将来起点不动。
        interval = schedule["every_seconds"]
        passed = (schedule["anchor_at"] - now) // interval + 1
        schedule = {**schedule, "anchor_at": schedule["anchor_at"] - passed * interval}
    slot = compute_next_run(schedule, after=now)
    if plan["next_run_at"] <= slot or plan["next_run_at"] <= compute_next_run(schedule, after=slot):
        return plan
    return {**plan, "schedule": schedule, "next_run_at": slot, "backoff_until": min(plan.get("backoff_until") or 0, slot)}


def _initial_next_run(schedule: dict[str, object], current: float) -> float:
    if schedule['kind'] == 'event_source':
        return 0.0
    if schedule["kind"] == "at":
        target = schedule_timestamp(schedule)
        if target <= current:
            # 通道运行时's one-shot timestamp validator reports both the parsed
            # value and the current clock.  That makes a failed model call
            # self-correcting without accepting ambiguous relative numbers or
            # relying on prompt wording as runtime authority.
            target_iso = datetime.fromtimestamp(target, timezone.utc).isoformat().replace(
                "+00:00", "Z"
            )
            current_iso = datetime.fromtimestamp(current, timezone.utc).isoformat().replace(
                "+00:00", "Z"
            )
            raise ScheduleValidationError(
                "one-shot time is in the past: "
                f"{target_iso}. Current time: {current_iso}. "
                "Use a future absolute ISO-8601 timestamp."
            )
        return target
    next_run = compute_next_run(schedule, after=current)
    if next_run is None:
        raise ScheduleValidationError("schedule has no future occurrence")
    return float(next_run)


def _grace_seconds(value: object, schedule: dict[str, object]) -> int:
    if value in (None, ""):
        return default_misfire_grace_seconds(schedule)
    if isinstance(value, bool):
        raise ScheduleValidationError("misfire_grace_seconds must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ScheduleValidationError("misfire_grace_seconds must be an integer") from exc
    if not 0 <= parsed <= 7 * 24 * 60 * 60:
        raise ScheduleValidationError("misfire_grace_seconds must be between 0 and 604800")
    return parsed


def _validate_name_prompt(name: str, prompt: str) -> tuple[str, str]:
    normalized_name = " ".join(str(name or "").split())
    normalized_prompt = str(prompt or "").strip()
    if not normalized_name:
        raise ScheduleValidationError("name is required")
    if len(normalized_name) > _MAX_NAME_CHARS:
        raise ScheduleValidationError(f"name exceeds {_MAX_NAME_CHARS} characters")
    if not normalized_prompt:
        raise ScheduleValidationError("prompt is required")
    if len(normalized_prompt) > _MAX_PROMPT_CHARS:
        raise ScheduleValidationError(f"prompt exceeds {_MAX_PROMPT_CHARS} characters")
    if "\x00" in normalized_prompt:
        raise ScheduleValidationError("prompt contains a NUL byte")
    return normalized_name, normalized_prompt


# LLM: 调度持久化沿原字段保存完整版本引用；公开 Skill 的旧两字段保持，包的类型和激活字段不可被投影丢弃。
# 函数用途: 验证并去重选定能力，拒绝同 ID 的矛盾版本而不替换既有定时任务。
def _normalize_skill_refs(raw: object) -> list[dict[str, str]]:
    from ..capability.task_references import normalize_skill_reference

    rows = raw if isinstance(raw, list) else []
    if len(rows) > _MAX_SKILL_REFS_COUNT:
        raise ScheduleValidationError(f"skill_refs exceeds {_MAX_SKILL_REFS_COUNT} entries")
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        try:
            reference = normalize_skill_reference(row)
        except ValueError as exc:
            raise ScheduleValidationError(str(exc)) from exc
        stable_id = reference["stable_id"]
        if stable_id not in seen:
            normalized.append(reference)
            seen.add(stable_id)
        elif reference not in normalized:
            raise ScheduleValidationError("skill_refs contains conflicting versions")
    return normalized


def _now(value: float | None) -> float:
    return float(time.time() if value is None else value)


__all__ = [
    "SchedulerConflictError",
    "SchedulerJobCreateRequest",
    "SchedulerNotFoundError",
    "SchedulerRepository",
    "SchedulerRepositoryError",
    "SchedulerRunFinish",
    "SchedulerStateError",
    "SchedulerStoreBusyError",
]


# 同一规范解析器供原Repository和只读投影恢复复用，不创建执行宿主。
def validate_scheduler_store(payload, load_error, owner):
    """校验已解析的 store 负载并返回权威字典(空负载 → 空账本默认值)。"""
    if load_error is not None:
        raise SchedulerStateError("owner scheduler store is unreadable", error_code="SCHEDULER_STORE_INVALID_CONTENT",
            details={key: load_error[key] for key in ("error_type", "line_no", "column") if key in load_error})
    if not payload:
        return {
            "schema_version": _STORE_SCHEMA,
            "owner": dict(owner),
            "jobs": {},
            "runs": {},
            "updated_at": 0.0,
        }
    store = payload
    if store.get("schema_version") != _STORE_SCHEMA:
        raise SchedulerStateError("unsupported owner scheduler store schema", error_code="SCHEDULER_STORE_SCHEMA_MISMATCH")
    if store.get("owner") != owner:
        raise SchedulerStateError("owner scheduler store identity mismatch", error_code="SCHEDULER_STORE_OWNER_MISMATCH")
    if not isinstance(store.get("jobs"), dict) or not isinstance(store.get("runs"), dict):
        raise SchedulerStateError("owner scheduler store jobs/runs must be objects", error_code="SCHEDULER_STORE_INVALID_CONTENT")
    return restore_persisted_store(store)


# 同一规范解析器供原Repository和只读投影恢复复用，不创建执行宿主。
def _validate_pending_round(item):
    # 对齐唤醒展示的时钟范围；异常统一留给 job/run 原有的坏行隔离。
    if not isinstance(item, dict):
        raise ValueError('pending round')
    start, end = item.get('from_at'), item.get('through_at')
    generation, origin = item.get('definition_generation'), item.get('run_id')
    if (type(generation) is not int or generation < 1 or not isinstance(origin, str)
            or not re.fullmatch(r'srun_[0-9A-Za-z_]+', origin)):
        raise ValueError('pending round identity')
    for stamp in (start, end):
        if type(stamp) not in (int, float) or stamp < 0 or (type(stamp) is float and not math.isfinite(stamp)):
            raise ValueError('pending round timestamp')
        try:
            time.localtime(stamp)
        except (OSError, OverflowError, ValueError) as exc:
            raise ValueError('pending round timestamp') from exc
    if start > end:
        raise ValueError('pending round interval')


def _parse_job_pending_rounds(job):
    pending = job['pending_rounds']
    views = {rule['id']: rule for rule in job.get('rules') or ()} or {'': job}
    if not isinstance(pending, dict) or not pending.keys() <= views.keys():
        raise ValueError('pending round rules')
    kept = {}
    for key, item in pending.items():
        _validate_pending_round(item)
        # 老版本曾给 skip 轮写出合法形状的假窗口；读适配只保留仍适用的合并义务。
        view = views[key]
        if (normalize_policy(view.get('policy'))['misfire'] == 'coalesce'
                and definition_generation(view) == item['definition_generation']):
            kept[key] = item
    if kept:
        job['pending_rounds'] = kept
    else:
        job.pop('pending_rounds')


def parse_scheduler_job(raw, owner):
    if isinstance(raw, MappingProxyType):
        raw = _thaw_store_payload(raw)
    if not isinstance(raw, dict):
        return None, "SCHEDULER_JOB_INVALID"
    try:
        if raw.get("schema_version") != _JOB_SCHEMA:
            raise ValueError("job schema")
        if raw.get("owner") != owner:
            return None, "SCHEDULER_OWNER_MISMATCH"
        if not str(raw.get("job_id") or "").startswith("job_"):
            raise ValueError("job id")
        if str(raw.get("status") or "") not in _JOB_STATUSES:
            raise ValueError("job status")
        if not str(raw.get("thread_id") or ""):
            raise ValueError("thread")
        if raw.get("rules") is not None:
            from .monitor_state import validate_monitor
            validate_monitor(raw)
        else:
            validate_schedule(raw.get("schedule"))
            _validate_name_prompt(str(raw.get("name") or ""), str(raw.get("prompt") or ""))
        _normalize_skill_refs(raw.get("skill_refs"))
        normalize_policy(raw.get("policy"))
        normalize_execution(raw.get("execution"))
        from .execution_policy import normalize_business_context

        normalize_business_context(raw.get('business_context'), owner['id'])
        normalize_precheck(raw.get("precheck"))
        normalize_postcheck(raw.get("postcheck"))
        normalize_delivery(raw.get("delivery"))
        binding = normalize_notification_binding(raw.get('notification_binding'))
        normalize_execution_target(raw.get('execution_target'), require_reference=False)
        for rule in raw.get('rules', []):
            normalize_execution_target(rule.get('execution_target'), require_reference=False)
        if binding is not None and binding['owner'] != owner:
            raise ValueError('notification owner')
        pending = raw.get('cancel_pending_run_ids', [])
        if (not isinstance(pending, list) or any(not isinstance(key, str) or not key.startswith('srun_') for key in pending)
                or len(pending) != len(set(pending))):
            raise ValueError('cancel pending IDs')
        checks = raw.get("cancel_cleanup_checks", {})
        if not isinstance(checks, dict) or set(checks) - set(pending):
            raise ValueError("cancel cleanup checks")
        for check in checks.values():
            if not isinstance(check, dict) or not isinstance(check.get("runner_trees", {}), dict):
                raise ValueError("cancel cleanup check")
            attempts, outcome = check.get("attempts", 0), check.get("outcome")
            if type(attempts) is not int or not 0 <= attempts <= ARCHIVED_CANCEL_RETRY_LIMIT_COUNT:
                raise ValueError("cancel cleanup attempts")
            if outcome is not None and (outcome != "unknown" or attempts != ARCHIVED_CANCEL_RETRY_LIMIT_COUNT
                    or type(check.get("outcome_at")) not in (int, float) or not math.isfinite(check["outcome_at"])):
                raise ValueError("cancel cleanup outcome")
        if int(raw.get("version") or 0) < 1:
            raise ValueError("job version")
        from .event_source_lifecycle import validate_event_job
        validate_event_job(raw)
        job = adapt_definition_generations(raw)
        attention = job.get('attention')
        notices = attention.get('notices') if isinstance(attention, Mapping) else None
        if isinstance(notices, list) and notices:
            kept = [item for item in notices if not isinstance(item, Mapping) or watchdog.current_pickup_notice(job, item)]
            if len(kept) != len(notices):
                job['attention'] = {**attention, 'notices': kept}
        if 'pending_rounds' in job:
            _parse_job_pending_rounds(job)
        return job, ""
    except (TypeError, ValueError, ScheduleValidationError):
        return None, "SCHEDULER_JOB_INVALID"
