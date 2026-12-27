# LLM: Reconcile exact request leases and canonical terminal receipts; dispatch generations
# never imply task failure. Startup resume preserves effects/history, expired processing leases
# consume their own persisted budget, and unplanned-restart resumes stop at MAX_UNPLANNED_RESUME_COUNT
# (TURN_RESUME_LIMIT_EXCEEDED). Terminal commit releases exact request-affine claims; failed
# cleanup stays retryable without re-execution. Check heartbeat/terminal/owner tests on changes.
# 中断展示事件直接使用 paths/stream_writer，不通过请求执行器反向导入，也不改变终态写账顺序。
# 模块用途: 恢复 Gateway 中断的请求，分清服务重启和真正卡死，并保证同一回合只有一个终态和执行者。
from __future__ import annotations

"""detects, requeues, fails, and archives stale gateway processing requests.

gateway 如果崩在半路，请求会留在 processing 目录。
服务重启按原身份退回 pending；真实 processing 租约失效才累计失败，上限用尽写失败响应并归档。
非计划重启（崩溃、直接停止再启动）的自动续跑另计次数，同一回合最多续 MAX_UNPLANNED_RESUME_COUNT 次，
再被打断就按 TURN_RESUME_LIMIT_EXCEEDED 收成失败；安全重启接班不计。
processing liveness 直接读取 lease_service，不再经过 runtime 聚合层。
"""

import heapq
import json
import math
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.json_io import check_io_deadline, locked_json_path
from ..common.nofollow_fs import file_descriptor_change_ns, file_identity_snapshot
from ..conversation.turn_resume_notice import TURN_RESUME_LIMIT_NOTICE, turn_resume_limit_notice
from ..io.bounded_directory import DirectoryCursor
from ..io.readonly_sqlite import ProjectionReadUnavailableError
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space import kept_files
from .inbox_fairness import note_inbox_terminal, release_gateway_inbox
from .io import (
    GATEWAY_REQUEST_FINGERPRINT_SCHEMA,
    _transient_read_failure,
    append_gateway_history_once,
    gateway_cleanup_deadline,
    gateway_record_exists,
    gateway_record_mtime,
    gateway_request_deadline_scope,
    gateway_response_path,
    gateway_terminal_cleanup_scope,
    gateway_turn_transition,
    list_gateway_json_files,
    locked_file_transition,
    lookup_gateway_receipt_bytes,
    read_json_file_report,
    read_json_snapshot,
    release_moved_lock_sidecar,
    repair_incomplete_terminal_projection,
    retire_gateway_turn_transition,
    try_gateway_turn_transition,
    update_json_file_atomic,
    validated_gateway_request_fingerprint,
    write_json_file_atomic,
)
from .logging import _report_gateway_side_effect_error, log_gateway_payload
from .loop_health import segment_stage, terminal_cursor_steps
from .owner_retention import gateway_terminal_exists, lookup_sealed_terminal_stamp
from .paths import GatewayPaths, gateway_chunk_path, gateway_paths_from_root
from .recovery_pending_index import (
    KEPT_CLOSEOUT_PARKED_STATUS,
    RecoveryPendingIndex,
    projection_file_stamp,
)
from .request_owner_binding import (
    MANAGED_BUSINESS_INGRESS_KEY,
    REQUEST_OWNER_KEY,
    frozen_request_owner,
)
from .request_ready_index import coalesce_ready_notifications, move_pending_request
from .standalone_sources import StandaloneSourceUnproven, require_standalone_request

if TYPE_CHECKING:
    from ..core import SimpleAgent


# 规范终态封口之后，派生记录（历史、流文件、答复投影、完成标记、输入结算）写失败的已知形态；
# 只报副作用错误并由后台补齐，不改已经发表的结果。损坏与延后读取的错误类型都属 RuntimeError。
DERIVED_RECORD_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, LookupError, RuntimeError)
_TERMINAL_PROJECTION_MARKER_SCHEMA = "gateway_terminal_projection_complete.v1"
# 只节流可重建投影；启动和每小时完整复核兜住原位改写，规范终态与结算仍逐条核验。
_TERMINAL_PROJECTION_FULL_RESCAN_SECONDS = 3600.0
# 终态原件和已知完成时间均超过一周仍无完整凭据时，仅停放当前版本。
_TERMINAL_UNPROVEN_AGE_SECONDS = 7 * 86400
# 无实质进展时，终态游标仅记录遍历位置的最短间隔。
_TERMINAL_VISIT_CHECKPOINT_SECONDS = 60.0
# 候选仅是可重建的名称快照，不缓存终态正文或授予结算权限；按目录数有界保留。
_TERMINAL_CANDIDATES_CACHE: dict[
    Path, tuple[tuple[int, int], tuple[Path, ...], tuple[str, ...]]
] = {}
# 网关终态请求目录候选列表缓存的最大目录数。
_TERMINAL_CANDIDATES_CACHE_MAX_COUNT = 32
# 只缓存比较过的字节边界；进程更换或淘汰后由原待核索引重新取证。
_CHUNK_COMPARE_BLOCK_BYTES = 64 * 1024
# 进程内最多保留这么多对文件的分块比较进度。
_CHUNK_COMPARE_CACHE_MAX_COUNT = 128
_CHUNK_COMPARE_GATE = threading.Lock()
_CHUNK_COMPARE_PROGRESS: OrderedDict[tuple[Path, Path], tuple] = OrderedDict()
# 终态片最后一次有界 IO 只允许发表游标或探查旧索引的一个主键。
_TERMINAL_RECOVERY_FINAL_IO_SECONDS = 0.010
# 退避仅为调度提示；精确版本仍由原待核索引持久保存。
_TERMINAL_RETRY_CACHE_MAX_COUNT = 1024
_TERMINAL_RETRY_GATE = threading.Lock()
_TERMINAL_RETRY: OrderedDict[Path, tuple[int, int, float]] = OrderedDict()
# 本进程成功同步的文件版本。令牌或文件版本一变，就须重新核实介质。
_TERMINAL_SYNCED: OrderedDict[Path, tuple[object, str]] = OrderedDict()
# 预结算完成后仍须重核输入；缓存只省去同一规范版本的重复预结算。
_TERMINAL_GUIDANCE_PROGRESS: OrderedDict[Path, tuple[int, str]] = OrderedDict()
# 游标写门忙或合并位置写入时，同一进程可从刚访问的位置继续；磁盘版本变化后重新对齐。
_TERMINAL_VISIT_PROGRESS: OrderedDict[Path, tuple[tuple, str]] = OrderedDict()
_ACTIVE_TURN_RECOVERY_SCHEMA = "gateway_active_turn_recovery.v1"
GATEWAY_SAFE_RESTART_CAUSE = "gateway_safe_restart"
# 续跑次数用完时请求收口的错误码（登记在 contracts.error_taxonomy，恢复动作 request_user_input）。
TURN_RESUME_LIMIT_ERROR_CODE = "TURN_RESUME_LIMIT_EXCEEDED"
# 为什么设上限（3a 10-02 定）：本身会把进程弄崩的回合，每次非计划重启都会再续一次，形成崩溃循环。3 次够扛过偶发崩溃
#   和手动停启，再多就交给用户（发“继续”是新回合，不受此限）。安全重启接班不计：旧进程已排空并确认退出，不是崩溃，
#   重启工具另有冷却和防循环；本模块原有约定是部署多次也不能把健康的长任务停掉。
# 同一个 Gateway 用户回合因非计划重启自动续跑的次数上限；用完后再被打断就收成 failed，不再续跑。
MAX_UNPLANNED_RESUME_COUNT = 3


# 扫描只使用这一轮冻结的时间、预算及租约观察。
@dataclass(frozen=True)
class _RecoveryContext:
    now: float
    max_attempts: int
    timeout_seconds: int
    startup: bool
    agent: SimpleAgent | None
    lease_stale_seconds: int | None
    # 安全重启排空后的接班启动：旧进程已确认退出，续跑不需要防崩溃循环的等待延迟。
    planned_restart: bool = False
    process_lease_observations: dict | None = None
    wait_for_terminal_turn: bool = True
    projection_version: int | None = None
    sealed_receipt_probe_seconds: float | None = None
    # Update-only, scoped to one initial scan including retry pages. Not execution authority.
    update_notices: dict[tuple, str] | None = None


@dataclass(frozen=True)
class GatewayProcessingRecoveryReport:
    summary: dict[str, int]
    load_errors: list[dict]


@dataclass
class _ProcessingConfirmationRetry:
    identity: tuple
    attempt: int
    scheduled: bool = True


def _kept_processing_paths(directory: Path, limit: int | None = None) -> Iterator[Path]:
    after = ""
    size = {} if limit is None else {"limit": limit}
    while True:
        names, after, eof = kept_files.listing_page(directory, "*.json", after=after, **size)
        yield from (directory / name for name in names)
        if eof:
            return


class ProcessingRecoveryScan:
    """运行时只扫活跃目录的一小片，每次复用同一目录流。"""

    def __init__(self) -> None:
        self._cursor = DirectoryCursor()
        self._kept_iter: Iterator[Path] | None = None
        self._gate = threading.Lock()
        self._closed = False
        self._initial = True
        self._retry: OrderedDict[Path, None] = OrderedDict()
        self._startup_eof = False
        self._retry_turn = False
        self._startup_planned_restart: bool | None = None
        self._update_notices: dict[tuple, str] | None = None
        self._confirmations: dict[Path, _ProcessingConfirmationRetry] = {}
        self._confirmation_due: list[tuple[float, Path]] = []

    def close(self) -> None:
        with self._gate:
            self._closed = True
            self._retry.clear()
            self._confirmations.clear()
            self._confirmation_due.clear()
            self._kept_iter = None
            self._cursor.close()

    def retry(self, path: Path, *, confirmation: _TerminalConfirmationError | None = None) -> bool:
        with self._gate:
            previous = self._confirmations.get(path)
            if self._closed or (previous is not None and previous.scheduled):
                return False
            if confirmation is None:
                self._retry[path] = None
                return False
            identity = confirmation.identity
            same = previous is not None and previous.identity == identity
            attempt = min(previous.attempt + 1, 5) if same else 1
            self._confirmations[path] = _ProcessingConfirmationRetry(identity, attempt)
            heapq.heappush(self._confirmation_due, (time.monotonic() + _recovery_retry_delay(attempt), path))
            return not same

    def recovery_context(self, context: _RecoveryContext) -> _RecoveryContext:
        with self._gate:
            if context.startup:
                if self._startup_planned_restart is None:
                    self._startup_planned_restart = context.planned_restart
                    self._update_notices = context.update_notices
                return replace(context, planned_restart=self._startup_planned_restart, update_notices=self._update_notices)
            if self._startup_planned_restart is None:
                return context
            if self._startup_eof and not self._retry and not self._confirmation_due:
                self._startup_planned_restart = None
                self._update_notices = None
                return context
            # 首轮目录和它的忙项共享原启动裁决；接手调用仍用它自己的时间和操作预算。
            return replace(context, startup=True, planned_restart=self._startup_planned_restart,
                           update_notices=self._update_notices)

    def page(self, directory: Path, *, limit: int, deadline: float, startup: bool = False) -> Iterator[Path]:
        with self._gate:
            retries = len(self._retry) + len(self._confirmation_due)
        for _ in range(limit):
            if time.monotonic() >= deadline:
                return
            with self._gate:
                if self._closed:
                    return
                if self._confirmation_due and self._confirmation_due[0][0] <= time.monotonic():
                    _, ready = heapq.heappop(self._confirmation_due)
                    self._confirmations[ready].scheduled = False
                    self._retry[ready] = None
                path = None
                # 页间也轮转，单条和耗尽预算的页都必须给目录发现一次机会。
                if retries and self._retry and (self._startup_eof or self._retry_turn):
                    path, _ = self._retry.popitem(last=False)
                    retries -= 1
                    self._retry_turn = False
                elif not startup or not self._startup_eof:
                    self._initial = False
                    self._retry_turn = True
                    if kept_files.active_dir(directory) is not None:
                        if self._kept_iter is None:
                            self._kept_iter = _kept_processing_paths(directory, limit)
                        candidate = next(self._kept_iter, None)
                        if candidate is None:
                            self._kept_iter = None
                            self._startup_eof = startup
                            if not retries:
                                return
                        elif candidate not in self._confirmations:
                            path = candidate
                    else:
                        entry = self._cursor.next_entry(directory)
                        if entry is None:
                            self._startup_eof = startup
                            if not retries:
                                return
                        elif entry.name.endswith(".json"):
                            candidate = directory / entry.name
                            if candidate not in self._confirmations:
                                path = candidate
                else:
                    return
            if path is not None:
                try:
                    yield path
                finally:
                    with self._gate:
                        confirmation = self._confirmations.get(path)
                        if confirmation is not None and not confirmation.scheduled and path not in self._retry:
                            del self._confirmations[path]

    def confirmation_delay(self) -> float | None:
        with self._gate:
            if self._startup_eof and not self._retry and self._confirmation_due:
                return max(0.0, self._confirmation_due[0][0] - time.monotonic())
            return None

    @property
    def more(self) -> bool:
        with self._gate:
            return not self._closed and (
                self._initial or bool(self._retry) or bool(self._confirmation_due)
                or self._kept_iter is not None or self._cursor.entries is not None
            )


def gateway_stale_processing(paths: GatewayPaths, timeout_seconds: int) -> list[dict]:
    items: list[dict] = []
    now = time.time()
    timeout_seconds = max(1, int(timeout_seconds or 1))
    context = _RecoveryContext(now, 0, timeout_seconds, False, None, None, process_lease_observations={})
    for path in list_gateway_json_files(paths.processing):
        payload_report = read_json_file_report(path, context="gateway.stale_processing.read")
        payload = payload_report.payload
        lease_at = gateway_processing_lease_at(payload, path)
        age = now - lease_at if lease_at else 0
        if "lease_process" in payload:
            if not _processing_request_stale(payload, path, context):
                continue
        elif lease_at and age < timeout_seconds:
            continue
        items.append(_stale_processing_item(path, payload, age, payload_report.load_error))
    return items


def _stale_processing_item(path: Path, payload: dict, age: float, load_error: dict | None) -> dict:
    item = {
        "request_id": path.stem,
        "path": str(path),
        "age_seconds": round(age, 1) if age else 0,
        "attempts": gateway_request_attempts(payload),
        "lease_owner": str(payload.get("lease_owner") or ""),
        "lease_heartbeat_at": payload.get("lease_heartbeat_at", 0),
        "lease_started_at": payload.get("lease_started_at", 0),
    }
    if load_error is not None:
        item["request_load_error"] = load_error
    return item


def gateway_request_attempts(payload: dict) -> int:
    try:
        return int(payload.get("attempts", 0) or 0)
    except (TypeError, ValueError):
        return 0


def gateway_processing_started_at(payload: dict, request_path: Path) -> float:
    return gateway_processing_timestamp(
        payload,
        request_path,
        ("lease_started_at", "started_at", "updated_at", "created_at"),
    )


def gateway_processing_lease_at(payload: dict, request_path: Path) -> float:
    return gateway_processing_timestamp(
        payload,
        request_path,
        ("lease_heartbeat_at", "lease_started_at", "started_at", "updated_at", "created_at"),
    )


def gateway_processing_timestamp(payload: dict, request_path: Path, keys: tuple[str, ...]) -> float:
    for key in keys:
        try:
            value = float(payload.get(key, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    try:
        return gateway_record_mtime(request_path)
    except OSError:
        return 0


def recover_gateway_processing_requests(
    paths: GatewayPaths,
    *,
    params: _RecoveryContext | None = None,
    max_attempts: int = 2,
    timeout_seconds: int = 900,
    startup: bool = False,
    agent: SimpleAgent | None = None,
    lease_stale_seconds: int | None = None,
    planned_restart: bool = False,
) -> dict[str, int]:
    return recover_gateway_processing_requests_report(
        paths,
        params=params,
        max_attempts=max_attempts,
        timeout_seconds=timeout_seconds,
        startup=startup,
        agent=agent,
        lease_stale_seconds=lease_stale_seconds,
        planned_restart=planned_restart,
    ).summary


# 函数用途: 扫描原processing并报告实际动作与补交故障，计数不代替终态权威。
def recover_gateway_processing_requests_report(
    paths: GatewayPaths,
    *,
    params: _RecoveryContext | None = None,
    max_attempts: int = 2,
    timeout_seconds: int = 900,
    startup: bool = False,
    agent: SimpleAgent | None = None,
    lease_stale_seconds: int | None = None,
    planned_restart: bool = False,
) -> GatewayProcessingRecoveryReport:

    _ensure_recovery_dirs(paths)
    now = time.time()
    max_attempts = _non_negative_int(max_attempts, default=1)
    timeout_seconds = max(1, int(timeout_seconds or 1))
    context = params or _RecoveryContext(
        now,
        max_attempts,
        timeout_seconds,
        startup,
        agent,
        lease_stale_seconds,
        planned_restart=bool(startup and planned_restart),
    )
    context = replace(context, process_lease_observations={})
    if kept_files.active_dir(paths.processing) is not None:
        return _recover_processing_paths(paths, _kept_processing_paths(paths.processing), context)
    return _recover_processing_paths(paths, list_gateway_json_files(paths.processing), context)


def recover_gateway_processing_slice(
    paths: GatewayPaths, scan: ProcessingRecoveryScan, context: _RecoveryContext, *, limit: int, slice_ms: int,
) -> GatewayProcessingRecoveryReport:
    """启动接班与周期维护复用原游标，忙项留在活跃目录等待下轮。"""
    deadline = time.monotonic() + slice_ms / 1000
    if context.startup:
        from .runtime_file_retention import start_gateway_terminal_packing

        try:
            from ..settings.config import AgentConfig

            config = getattr(context.agent, "config", None)
            start_gateway_terminal_packing(
                paths, deadline=deadline, loose_grace_seconds=getattr(
                    config, "gateway_terminal_loose_grace_seconds", AgentConfig.gateway_terminal_loose_grace_seconds,
                ),
            )
        except (OSError, ValueError, sqlite3.Error, DataCorruptionError) as exc:
            _report_gateway_side_effect_error("start_gateway_terminal_packing", "", exc)
    context = replace(
        scan.recovery_context(context), process_lease_observations={}, wait_for_terminal_turn=False,
        sealed_receipt_probe_seconds=min(slice_ms / 1000, _TERMINAL_RECOVERY_FINAL_IO_SECONDS),
    )
    entries = scan.page(paths.processing, limit=limit, deadline=deadline, startup=context.startup)
    return _recover_processing_paths(paths, entries, context, deadline=deadline,
                                     retry=scan.retry if context.startup else None)


def _recover_processing_paths(paths, entries, context, *, deadline=None, retry=None) -> GatewayProcessingRecoveryReport:
    summary = {"requeued": 0, "failed": 0, "checked": 0, "archived": 0, "projected": 0}
    load_errors: list[dict] = []
    with coalesce_ready_notifications(paths.inbox):
        for request_path in entries:
            if deadline is not None and time.monotonic() >= deadline:
                if retry is not None:
                    retry(request_path)
                break
            summary["checked"] += 1
            try:
                payload_report = read_json_file_report(
                    request_path, context="gateway.recovery.processing.read",
                    blocking=deadline is None, deadline=deadline,
                )
            except BlockingIOError as exc:
                if deadline is None:
                    raise
                if retry is not None:
                    retry(request_path)
                    if time.monotonic() >= deadline:
                        break
                    continue
                if time.monotonic() >= deadline:
                    break
                load_errors.append(runtime_error_report(exc, context="gateway.recovery.processing.read"))
                continue
            if (payload_report.lock_busy or payload_report.transient) and retry is not None:
                retry(request_path)
                continue
            if deadline is not None and not payload_report.payload and not gateway_record_exists(request_path):
                continue
            if payload_report.load_error is not None:
                load_errors.append(payload_report.load_error)
            try:
                budget = (nullcontext() if deadline is None else
                          gateway_request_deadline_scope(0, enqueued_at=deadline, cleanup=True))
                with budget:
                    action = _recover_one_processing_request(paths, request_path, context, payload_report)
            except _ModelWaitRecoveryUnconfirmed as exc:
                report = runtime_error_report(exc, context="gateway.recovery.model_wait")
                report.update(path=str(request_path), error_code="GATEWAY_MODEL_WAIT_RECOVERY_UNCONFIRMED",
                              reason=exc.reason, effect_outcome="unknown",
                              next_action="核对原请求的领取代次、执行进程身份和退出凭据。请勿重放原模型调用。")
                load_errors.append(report)
                continue
            except _TerminalConfirmationError as exc:
                if retry is None or (retry(request_path, confirmation=exc) and not isinstance(exc, BlockingIOError)):
                    load_errors.append(exc.diagnostic())
                continue
            except Exception as exc:
                if deadline is not None and _retryable_recovery_io(exc):
                    if retry is not None:
                        retry(request_path)
                    if time.monotonic() >= deadline:
                        break
                    if retry is None:
                        load_errors.append(runtime_error_report(exc, context="gateway.recovery.processing"))
                    continue
                committed, report = _recovery_failure_observation(
                    paths, request_path, payload_report.payload, exc
                )
                if committed:
                    summary[committed] += 1
                load_errors.append(report)
                continue
            if action == "deferred_terminal_closeout":
                from .terminal_closeout_due import note_deferred_terminal_closeout

                # 已观察到终态依据，按原执行代次交给持久化车道。登记不占用已过期扫描片。
                outcome = note_deferred_terminal_closeout(paths, payload_report.payload)
                if outcome not in ("noted", "present", "held") and retry is not None:
                    retry(request_path)
                if deadline is not None and time.monotonic() >= deadline:
                    break
                continue
            if action in summary:
                summary[action] += 1
    return GatewayProcessingRecoveryReport(summary, load_errors)


# LLM: S1-3 定向收尾：只取 due 账已到期的有界一页，逐条复用 _recover_one_processing_request（意图分支持有
#   terminal_closeout_attempt，同代不会重复发布）。已归档/回队/收口、processing 已不存在、已换代或已无可结清的意图，
#   都视为结清并删 due；返回空串（另一方正在收尾）与抛错都只推迟本条（持久化下次重试时间，连续未结清转毒记录长退避），
#   异常不抛给车道，免得一条坏记录拖住全量扫描与其他 owner。瞬时争用（预算耗尽、锁或投影读忙）推迟本条后本页即停，
#   其余条目保持到期留给下一步。全量恢复扫描（900/3 s）不变，仍兜底跨进程与重启。
# 函数用途: 结清已到期的延期终态收尾，返回距下一条到期记录的秒数（账空时 None）。
def recover_deferred_terminal_closeouts(paths: GatewayPaths, params: _RecoveryContext) -> float | None:
    from .terminal_closeout_due import (
        due_terminal_closeouts,
        next_due_closeout_seconds,
        retry_due_closeout,
        settle_due_closeout,
    )

    page, wait = due_terminal_closeouts(paths)
    if not page:
        return wait
    context = replace(params, process_lease_observations={})
    for entry in page:
        try:
            settled = _recover_deferred_terminal_closeout(paths, entry, context)
        except Exception as error:
            retry_due_closeout(paths, entry, error=error)
            _report_gateway_side_effect_error("drain_deferred_terminal_closeout", entry.request_id, error)
            if _retryable_recovery_io(error):
                # R5-D：收尾预算耗尽、锁或投影读忙是整进程的争用，本页其余条目照样会耗尽各自预算；
                #   它们保持原到期时刻，下一步再取，一步至多等完一条失败的收尾预算。
                break
            continue
        if settled:
            settle_due_closeout(paths, entry)
        else:
            retry_due_closeout(paths, entry, error=None)
    return next_due_closeout_seconds(paths)


_PRECOMPUTED_RECOVERY_EVIDENCE: ContextVar[tuple[Path, str, tuple[bool, bool, bool | None]] | None] = ContextVar(
    "gateway_precomputed_recovery_evidence", default=None,
)


# 函数用途: 对一条到期的延期收尾做一次定向结清，返回本条是否已不再需要 due 记录。
def _recover_deferred_terminal_closeout(paths: GatewayPaths, entry, context: _RecoveryContext) -> bool:
    request_path = paths.processing / f"{entry.request_id}.json"
    if not gateway_record_exists(request_path):
        return True
    report = read_json_file_report(request_path, context="gateway.recovery.deferred_closeout.read", blocking=False)
    if report.load_error is not None:
        # 读不出就核不了 attempt：锁忙、瞬时 IO 错只推迟本条（退避，连续未结清转毒记录）；读的同时已被归档则已结清。
        # 真损坏的记录留给全量恢复扫描按原合同收口，定向收尾不走无 attempt 围栏的失败收口。
        return not gateway_record_exists(request_path)
    payload = report.payload or {}
    require_standalone_request(payload)
    if payload.get("execution_attempt_id") != entry.attempt_id:
        return True
    evidence = _processing_recovery_evidence(paths, request_path, payload, context)
    if not evidence[0] and not evidence[1]:
        return True
    # R5-D：冷 owner（如首次收尾的飞书用户）建立作用域 agent 与会话存储约 1–2 s，不能占收尾的 2 s 清理预算：
    #   先在预算外取一次（失败只返回 None，收尾照原路径处理），预算内的收尾复用已驻留的 owner，就绪终态本轮即交付。
    with ExitStack() as warm:
        _recovery_conversation_store(context.agent, payload, paths, warm)
    token = _PRECOMPUTED_RECOVERY_EVIDENCE.set((request_path, entry.attempt_id, evidence))
    try:
        action = _recover_one_processing_request(paths, request_path, context, report)
    finally:
        _PRECOMPUTED_RECOVERY_EVIDENCE.reset(token)
    return bool(action) or not gateway_record_exists(request_path)


# LLM: 与 _recover_one_processing_request 的分支条件同口径：没有已提交终态、也没有可结清的留存意图时，本条 due 只是旧提示。
# 函数用途: 判断 processing 记录是否已没有可由定向收尾结清的内容。
def _deferred_closeout_moot(paths: GatewayPaths, request_path: Path, payload: dict, context: _RecoveryContext) -> bool:
    terminal, intent, _ = _processing_recovery_evidence(paths, request_path, payload, context)
    return not terminal and not intent


def _ensure_recovery_dirs(paths: GatewayPaths) -> None:
    from ..user_space import kept_files

    for folder in (
        paths.inbox,
        paths.processing,
        paths.done,
        paths.failed,
        paths.terminal,
        paths.responses,
    ):
        if kept_files.active_dir(folder) is None:
            folder.mkdir(parents=True, exist_ok=True)


def _recover_and_release_actor(paths, request_path, payload, context, operation, *, operation_scope=nullcontext):
    from .request_worker import _release_claimed_gateway_actor

    with operation_scope():
        outcome = operation(paths, request_path, payload, context)
        if outcome in ("archived", "failed", "requeued"):
            _release_claimed_gateway_actor(
                paths, paths.processing / request_path.name, payload,
                str(payload.get("execution_attempt_id") or ""), terminal=outcome != "requeued",
            )
        return outcome


# 识别已落盘的运输半态时，仍需核对请求指纹与终态。
# 函数用途: 区分服务重启续接和真正卡死，避免一个健康长任务因部署多次就被错误终止。
def _recover_one_processing_request(
    paths: GatewayPaths,
    request_path: Path,
    context: _RecoveryContext,
    payload_report,
) -> str:
    if payload_report.load_error is not None:
        # 锁忙（另一方正持有这份记录）或读的同时已被归档都不是损坏：本轮不动，下一轮按当时状态再判。
        if payload_report.lock_busy or not gateway_record_exists(request_path):
            return ""
        return _fail_unreadable_processing(paths, request_path, payload_report.load_error, context)
    payload = payload_report.payload or {"id": request_path.stem, "kind": "unknown", "created_at": 0}
    require_standalone_request(payload)
    request_id = request_path.stem
    declared_id = str(payload.get("id") or "").strip()
    if declared_id != request_id:
        raise DataCorruptionError(
            f"gateway processing filename and payload id conflict: {request_id}"
        )
    validated_gateway_request_fingerprint(payload, request_id)
    cached_ev = _PRECOMPUTED_RECOVERY_EVIDENCE.get()
    if (cached_ev is not None and cached_ev[0] == request_path
            and cached_ev[1] == payload.get("execution_attempt_id")):
        terminal, intent, lease_live = cached_ev[2]
    else:
        terminal, intent, lease_live = _processing_recovery_evidence(paths, request_path, payload, context)
    deadline = gateway_cleanup_deadline()
    if terminal or intent:
        try:
            check_io_deadline(deadline)
            action = _recover_processing_terminal(paths, request_path, payload, context, intent=intent)
            if not action:
                check_io_deadline(deadline)
        except Exception as exc:
            if deadline is not None and time.monotonic() >= deadline and _retryable_recovery_io(exc):
                return "deferred_terminal_closeout"
            raise
        return action
    check_io_deadline(deadline)
    if lease_live is not False:
        if context.startup and payload.get("status") == "processing" and "model_wait_closeout" in payload:
            try:
                _model_wait_recovery_proof(payload)
            except _ModelWaitRecoveryUnconfirmed as exc:
                if exc.reason != "current_process_alive":
                    raise
        return ""
    if payload.get("status") == "pending":
        if "model_wait_closeout" in payload:
            # 等待检查点只可在原领取期间发布；异常 pending 不得通过运输校验重新进入执行队列。
            return ""
        return _recover_and_release_actor(paths, request_path, payload, context, _finish_interrupted_queue_move)
    return _recover_and_release_actor(paths, request_path, payload, context, _settle_stale_processing)


def _recover_processing_terminal(paths, request_path, payload, context, *, intent):
    from .terminal_closeout_intent import reap_terminal_closeout, terminal_closeout_attempt

    with terminal_closeout_attempt(paths, request_path.stem, payload.get("execution_attempt_id")) as acquired:
        if not acquired:
            if context.startup and not context.wait_for_terminal_turn:
                raise BlockingIOError("原终态提交正在进行")
            return ""
        action = _recover_and_release_actor(
            paths, request_path, payload, context,
            _recover_terminal_closeout if intent else _settle_committed_terminal,
            operation_scope=_processing_terminal_cleanup_scope,
        )
        if action == "archived" and not intent:
            reap_terminal_closeout(paths, payload)
        elif context.startup and not context.wait_for_terminal_turn and action == "":
            raise BlockingIOError("原终态意图尚未完成启动对账" if intent else "原终态尚未完成启动对账")
        return action


def _processing_recovery_evidence(paths, request_path, payload, context) -> tuple[bool, bool, bool | None]:
    # 热终态和原终态意图先对账；冷索引未知仍须阻止无终态证据的回队。
    if (
        payload.get("schema_version") == "gateway_terminal_request.v1"
        or payload.get("capability_closeout") is not None
        or _processing_terminal_exists(paths, request_path, payload, include_sealed=False)
    ):
        return True, False, None
    processing = payload.get("status") == "processing"
    if processing:
        from .terminal_closeout_intent import read_terminal_closeout

        if read_terminal_closeout(paths, payload) is not None:
            return False, True, None
    lease_live = _processing_lease_liveness(payload, request_path, context)
    if not (processing and lease_live is True) and _processing_terminal_exists(
        paths, request_path, payload, probe_seconds=context.sealed_receipt_probe_seconds,
    ):
        return True, False, None
    return False, False, lease_live


def _processing_terminal_cleanup_scope():
    return gateway_terminal_cleanup_scope(deadline=gateway_cleanup_deadline())


# 恢复只消费已发生效果的准确原回执，锁内重新核当前执行代次、内容指纹和答复摘要。
def _recover_terminal_closeout(paths, path, payload, context):
    from .request_worker import _finish_claimed_gateway_request_impl
    from .terminal_closeout_intent import clear_committed_terminal_closeout, read_terminal_closeout

    with gateway_turn_transition(paths, path.stem, blocking=context.wait_for_terminal_turn):
        report = read_json_file_report(path, context="gateway.recovery.terminal_closeout.claim",
                                       blocking=context.wait_for_terminal_turn)
        current = report.payload
        if (report.load_error is not None or current.get("status") != "processing"
                or current.get("id") != path.stem
                or current.get("execution_attempt_id") != payload.get("execution_attempt_id")
                or current.get("lease_epoch") != payload.get("lease_epoch")):
            return ""
        require_standalone_request(current)
        intent = read_terminal_closeout(paths, current, include_owner_epoch=True)
        if intent is None:
            return ""
        outcome = current.get("execution_outcome")
        if isinstance(outcome, dict) and outcome.get("status") == "unknown":
            return ""
        intent_path, response, owner_epoch = intent
        if any(isinstance(response.get(field), dict) for field in ("provider_transient_resume", "restart_resume")):
            raise DataCorruptionError(
                "GATEWAY_TERMINAL_INTENT_NOT_FINAL: retained result includes an execution transport marker; "
                "canonical write and requeue not_started; verify the original closeout before resuming"
            )
        binding = _terminal_closeout_owner_epoch(current, context.agent, owner_epoch)

    from ..user_space.owner_epoch import request_epoch_scope
    from .request_worker import _resolve_request_agent

    with ExitStack() as stack:
        agent = context.agent
        if agent is not None:
            agent = _resolve_request_agent(agent, current, stack, **(
                {"managed_paths": paths} if MANAGED_BUSINESS_INGRESS_KEY in current else {}))
        if binding is not None:
            stack.enter_context(request_epoch_scope(*binding))
        _finish_claimed_gateway_request_impl(paths, path, path.stem, response,
            execution_agent=agent, conversation_store=(getattr(agent, 'conversation_store', None)
                or _recovery_conversation_store(context.agent, current, paths, stack)),
            expected_execution_attempt_id=current["execution_attempt_id"],
            expected_lease_epoch=current["lease_epoch"])
    return "archived" if clear_committed_terminal_closeout(paths, current, intent_path) else ""


# 持回合锁核对完整记录，再移动已落盘的 pending，保留执行和 owner 身份。
# 函数用途: 收回认领rename后或重排rename前退出留下的pending-in-processing文件。
def _finish_interrupted_queue_move(paths, request_path, payload, context):
    with gateway_turn_transition(paths, request_path.stem, blocking=context.wait_for_terminal_turn):
        report = read_json_file_report(request_path, context="gateway.recovery.pending_transport.recheck",
                                       blocking=context.wait_for_terminal_turn)
        if not context.wait_for_terminal_turn and report.lock_busy:
            if context.startup:
                raise BlockingIOError("原回队记录正在使用")
            return ""
        if report.load_error is not None:
            raise DataCorruptionError("interrupted queue move source is unreadable")
        fresh = report.payload
        if fresh != payload or fresh.get("status") != "pending":
            return ""
        if fresh.get("id") != request_path.stem:
            raise DataCorruptionError("interrupted queue move request identity changed")
        validated_gateway_request_fingerprint(fresh, request_path.stem)
        if not _processing_request_stale(fresh, request_path, context):
            return ""
        target = paths.inbox / request_path.name
        # 终态未知沿原异常路径保留 processing，不移动回可执行队列。
        if gateway_record_exists(target) or _processing_terminal_exists(paths, request_path, fresh):
            raise DataCorruptionError("interrupted queue move conflicts with pending or terminal request")
        move_pending_request(request_path, target, fresh, inbox_paths=paths)
        return "requeued"


# LLM: 已确认过期的请求三选一，只读结构化计数、不读 last_error 文本：服务内租约过期累计 processing_failure_count，
#   用尽按 GATEWAY_PROCESSING_TIMEOUT 收口；非计划重启的续跑累计 active_turn_recovery.unplanned_resume_count，
#   已到 MAX_UNPLANNED_RESUME_COUNT 就按 TURN_RESUME_LIMIT_EXCEEDED 收口；其余重排续跑。两个计数互不影响。
# 函数用途: 决定一个过期的 processing 请求是收成失败，还是重排续跑。
def _settle_stale_processing(
    paths: GatewayPaths,
    request_path: Path,
    payload: dict,
    context: _RecoveryContext,
) -> str:
    if "model_wait_closeout" in payload:
        return _settle_stale_model_wait(paths, request_path, payload, context)
    failures = _gateway_processing_failure_count(payload) + (0 if context.startup else 1)
    base = {"paths": paths, "request_path": request_path, "payload": payload, "agent": context.agent,
            "startup": context.startup}
    if payload.get("cancel_requested") is True or payload.get("tool_stop_fence"):
        failure = {**base, "status": "interrupted", "error_code": "INTERRUPTED", "error": "你已停止这一轮。",
                   "event_type": "gateway_request_processing_failed"}
        response = _build_gateway_failure_response(failure)
        response.update(interruption_reason="request_cancelled", side_effect_state="unknown")
        return _commit_stale_processing_failure(base, failure, response, wait_for_turn=context.wait_for_terminal_turn)
    if not context.startup and context.max_attempts > 0 and failures >= context.max_attempts:
        return _fail_stale_processing({
            **base,
            "timeout_seconds": context.lease_stale_seconds or context.timeout_seconds,
            "attempts": gateway_request_attempts(payload),
            "processing_failure_count": failures,
        })
    resumes = _unplanned_resume_count(payload)
    if _counts_as_unplanned_resume(context) and resumes >= MAX_UNPLANNED_RESUME_COUNT:
        return _fail_resume_limit_processing({**base, "unplanned_resume_count": resumes})
    return _requeue_stale_processing(paths, request_path, payload, context)


class _ModelWaitRecoveryUnconfirmed(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"模型等待无法按原领取恢复（{reason}），已保留原记录和模型调用证据。")


def _model_wait_recovery_proof(payload: dict) -> tuple[str, dict]:
    from .daemon_metadata import complete_process_identity, process_identity_is_live
    from .request_continuation import classify_model_wait_closeout_for_recovery

    generation, marker = classify_model_wait_closeout_for_recovery(payload)
    if marker is None:
        raise _ModelWaitRecoveryUnconfirmed("original_model_wait_claim_unconfirmed")
    identity = complete_process_identity(payload.get("lease_process_identity"))
    if identity is None:
        raise _ModelWaitRecoveryUnconfirmed("current_process_birth_identity_missing")
    live = process_identity_is_live(identity)
    if live is not False:
        reason = "current_process_alive" if live is True else "current_process_exit_unconfirmed"
        raise _ModelWaitRecoveryUnconfirmed(reason)
    if generation == "earlier_legacy":
        # 较早预写只证明结果可能已产生。只用现领取认领本次未知收口，保留早代原字节。
        request_id = marker["request_id"]
        if (request_id != request_id.strip()
                or str(payload.get("request_id", request_id)).strip() != request_id
                or payload.get("request_fingerprint") != validated_gateway_request_fingerprint(payload, request_id)):
            raise _ModelWaitRecoveryUnconfirmed("current_request_fingerprint_unconfirmed")
        if (payload.get("cancel_requested") is True or payload.get("tool_stop_fence")
                or payload.get("turn_phase", "open") != "open" or payload.get("status_phase") == "closing"):
            raise _ModelWaitRecoveryUnconfirmed("current_turn_stop_or_closeout_present")
    elif generation == "earlier_verified" or {"request_fingerprint", "lease_process_identity"} & marker.keys():
        if not payload.get("request_fingerprint") or marker.get("request_fingerprint") != payload["request_fingerprint"]:
            raise _ModelWaitRecoveryUnconfirmed("original_request_fingerprint_unconfirmed")
        marker_identity = complete_process_identity(marker.get("lease_process_identity"))
        if marker_identity is None:
            raise _ModelWaitRecoveryUnconfirmed("model_wait_process_birth_identity_missing")
        if generation == "earlier_verified":
            earlier_live = process_identity_is_live(marker_identity)
            if earlier_live is not False:
                reason = "earlier_process_alive" if earlier_live is True else "earlier_process_exit_unconfirmed"
                raise _ModelWaitRecoveryUnconfirmed(reason)
    if generation in ("earlier_verified", "earlier_legacy"):
        heartbeat = payload.get("lease_heartbeat_at")
        if type(heartbeat) not in (int, float) or not math.isfinite(heartbeat) or heartbeat <= 0:
            raise _ModelWaitRecoveryUnconfirmed("current_lease_heartbeat_missing")
    return generation, marker


def restart_needs_receipt_check(context, conversation, repo, binding, facts):
    """核对同一个 owner/线程的精确主执行，包括已被运行层记为 cancelled 的代次。只读，不改 UNKNOWN。"""
    from ..runtime_db.repository import (
        _active_turn_effect_recovery_report,
        _attempt_effect_blocker,
        _normalize_recorded_operation_facts,
    )
    from .request_errors import ConversationPersistenceError

    attempt_id = binding["attempt_id"]
    with repo._runtime_connection() as conn:
        row = conn.execute(
            "SELECT a.attempt_generation, r.current_attempt_id FROM agent_attempts a "
            "JOIN agent_runs r ON r.agent_run_id=a.agent_run_id "
            "JOIN task_runs s ON s.task_run_id=r.task_run_id JOIN tasks t ON t.task_id=s.task_id "
            "WHERE a.attempt_id=? AND r.agent_run_id=? AND r.run_id=? AND t.task_id=? "
            "AND r.role='main' AND r.parent_agent_run_id='' AND t.owner_id=? AND t.thread_id=?",
            (attempt_id, binding["agent_run_id"], binding["run_id"], binding["task_id"],
             context.agent.home_paths.owner_id, conversation.thread_id),
        ).fetchone()
        if row is None:
            raise ConversationPersistenceError("无法确认中断操作属于当前会话，已暂停，不会重复操作。")
        # 普通恢复会独立核对 current 指针与进程死亡。此处不得因 cancelled 或 failed 就跳过副作用核验。
        report = _active_turn_effect_recovery_report(conn, attempt_id, _normalize_recorded_operation_facts(facts))
        if report.get("mismatched_operation_ids"):
            raise ConversationPersistenceError("操作记录与原回执不一致，已暂停，不会重复操作。")
        uncertain = report.get("ok") is not True or _attempt_effect_blocker(
            conn, binding["agent_run_id"], attempt_id, row["attempt_generation"],
        ) is not None
        if uncertain and row["current_attempt_id"] != attempt_id:
            raise ConversationPersistenceError("原任务的执行记录已经变化，已暂停，不会重复操作。")
        return uncertain


def _bound_restart_wait(payload, context) -> bool:
    """仅在启动且具备精确任务与车道绑定时允许接班核验；不凭工具名或模型正文认定只读。"""
    from .request_binding import gateway_runtime_authority

    rid = payload.get("id")
    claim = payload.get("conversation_claim")
    if (not context.startup or context.agent is None or not isinstance(claim, dict)
            or claim.get("schema_version") != "gateway_conversation_claim.v1"
            or claim.get("request_id") != rid or claim.get("task_id") != f"gateway:{rid}"
            or not claim.get("thread_id") or not payload.get("request_fingerprint")
            or payload.get("turn_phase", "open") != "open"):
        return False
    authority = gateway_runtime_authority(payload, rid)
    return authority.get("task_id") == rid and authority.get("request_id") == rid


def _settle_stale_model_wait(paths, request_path, payload, context) -> str:
    generation, marker = _model_wait_recovery_proof(payload)
    phase = marker["phase"]
    cancelled = payload.get("cancel_requested") is True or bool(payload.get("tool_stop_fence"))
    stop_reason = marker.get("reason")
    # 同代原进程已退出。绑定齐全时接班仍须核 RuntimeDB；无证据的操作不能再派工。
    # 无绑定的旧记录仍须证明没有变更。
    host_stopped = phase == "stop" and stop_reason == "gateway_shutdown"
    if (
        not cancelled
        and (phase == "prepared" or host_stopped)
        and generation == "same_generation"
        and ((host_stopped and _bound_restart_wait(payload, context))
             or _model_wait_has_no_mutating_operations(
                 request_path.stem, payload, context,
                 allow_published_write=phase == "prepared" and _bound_restart_wait(payload, context),
             ))
    ):
        resumes = _unplanned_resume_count(payload)
        failures = _gateway_processing_failure_count(payload) + (0 if context.startup else 1)
        within_attempts = context.startup or context.max_attempts <= 0 or failures < context.max_attempts
        within_resumes = not _counts_as_unplanned_resume(context) or resumes < MAX_UNPLANNED_RESUME_COUNT
        if within_attempts and within_resumes:
            return _requeue_stale_processing(paths, request_path, payload, context)
    reason = "earlier_model_wait_process_unconfirmed" if generation == "earlier_legacy" else "previous_gateway_exit"
    if cancelled:
        reason = "request_cancelled"
    elif phase == "stop" and stop_reason in ("request_cancelled", "gateway_shutdown") or phase == "timeout" and stop_reason == "provider_wall_deadline":
        reason = stop_reason
    if cancelled or phase == "stop":
        code, status = "INTERRUPTED", "interrupted"
        message = ("你已停止这一轮。" if reason == "request_cancelled" else
                   "服务重启后无法确认上一步的结果，已暂停，不会重复操作。请告诉我是否只核对结果。")
    elif phase == "timeout":
        code, status = "PROVIDER_TIMEOUT", "failed"
        message = "原模型请求已超时，原执行进程已退出。请查看该会话中的已执行操作后再继续。"
    else:
        code, status = "ACTIVE_TURN_OUTCOME_UNCERTAIN", "failed"
        message = (
            "后续领取的执行进程已退出，无法确认较早模型调用的结果。请核对会话中的已执行操作后再继续。"
            if generation == "earlier_legacy"
            else "原执行进程在模型调用期间退出，无法确认本轮结果。请核对会话中的已执行操作后再继续。"
        )
    source = {"paths": paths, "request_path": request_path, "payload": payload, "agent": context.agent,
              "startup": context.startup}
    if context.startup or marker["lease_epoch"] != payload.get("lease_epoch"):
        source["deadline"] = gateway_cleanup_deadline()
    failure = {"request_path": request_path, "payload": payload, "agent": context.agent,
               "status": status, "error_code": code, "error": message,
               "event_type": "gateway_request_processing_failed"}
    response = _build_gateway_failure_response(failure)
    response.update(user_error=message, side_effect_state="unknown", interruption_reason=reason)
    return _commit_stale_processing_failure(
        source, failure, response, wait_for_turn=context.wait_for_terminal_turn, model_wait_source=payload,
    )


def _model_wait_runtime_repo(record: dict, agent: object):
    home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    if home_root is not None:
        try:
            from ..runtime_db.repository import RuntimeRepository
            from ..runtime_db.schema import runtime_db_path
            from ..user_space.owner_resolver import resolve_owner_home
            from .request_worker import _resolve_request_owner_identity

            owner = _resolve_request_owner_identity(agent, record)
            home = resolve_owner_home(home_root, owner)
            db_path = runtime_db_path(home.home_dir)
            if not db_path.is_file():
                return None
            return RuntimeRepository(db_path, read_only=True, existing_only=True)
        except Exception as exc:
            if _retryable_recovery_io(exc):
                raise
            return None
    return getattr(getattr(agent, "subagents", None), "runtime_db", None) or getattr(agent, "runtime_db", None)


def _declared_readonly_operations(agent: object, names: set[str]) -> bool:
    """一次取宿主已发布的快照；不能根据旧工具输出判断副作用，也不能为恢复启动工具发现。"""
    from ..tooling.models import EffectResolverPolicy, ToolRuntimePolicy
    from ..tooling.registry import ToolRegistry

    tools = getattr(agent, "tools", None)
    try:
        snapshot = tools.runtime_snapshot(wait_for_mcp=False) if isinstance(tools, ToolRegistry) else tools.runtime_snapshot()
        if not names.issubset(snapshot.available_tool_names):
            return False
        if snapshot.allowed_tools is not None and not names.issubset(snapshot.allowed_tools):
            return False
        for name in names:
            runtime = snapshot.runtime(name)
            if runtime is None or runtime.model_spec.name != name:
                return False
            policy = runtime.runtime_policy
            resolver = policy.effect_resolver
            # 这里只知道工具名，没有原始参数。动态策略、组合分支或不允许只读委托的能力均不推断。
            if (not isinstance(policy, ToolRuntimePolicy) or not isinstance(resolver, EffectResolverPolicy)
                    or resolver.strategy != "declared" or resolver.default_effect != "read_only"
                    or resolver.by_parameter or resolver.by_parameter_combinations
                    or policy.mutates_workspace is not False or policy.writes_files or policy.executes_commands
                    or not policy.allow_delegated_read_only):
                return False
    except Exception:
        return False
    return True


def _model_wait_has_no_mutating_operations(
    request_id: str, record: dict, context, *, allow_published_write: bool = False,
) -> bool:
    """只有绑定齐全的启动恢复允许已结算且有发布证明的写入；其它模型等待仍须无副作用。"""
    agent = getattr(context, "agent", None)
    if agent is None:
        return False
    repo = _model_wait_runtime_repo(record, agent)
    if repo is None:
        return False
    from .request_binding import gateway_runtime_authority

    authority = gateway_runtime_authority(record, request_id)
    attempt_id = str(authority.get("attempt_id") or "").strip() if authority else ""
    try:
        if not attempt_id:
            main_run = repo.main_agent_run_for_task(request_id) if callable(getattr(repo, "main_agent_run_for_task", None)) else None
            if main_run is None:
                return False
            attempt_id = str(main_run["current_attempt_id"] or "").strip() if "current_attempt_id" in main_run.keys() else ""
            if not attempt_id:
                return False
        if callable(getattr(repo, "attempt_has_uncertain_operation_effects", None)) and repo.attempt_has_uncertain_operation_effects(attempt_id):
            return False
        with repo._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT operation_type, status, handler_started_at, settled_at, "
                "CASE WHEN operation_type='write_file' AND json_valid(outcome_json) THEN "
                "json_extract(outcome_json,'$.atomic_publication.identity.operation')=operation_id "
                "AND json_extract(outcome_json,'$.atomic_publication.identity.attempt')=attempt_id "
                "AND json_extract(outcome_json,'$.atomic_publication.identity.generation')=tool_operation_generation "
                "AND json_extract(outcome_json,'$.result.effect_outcome')='committed' END AS published "
                "FROM tool_operations WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchall()
    except Exception as exc:
        if _retryable_recovery_io(exc):
            raise  # 账本这一刻正忙不等于无法确认：什么都不判，这条请求留到下一拍再看。
        return False
    names: set[str] = set()
    for row in rows:
        status = str(row["status"] or "").strip().lower()
        if row["handler_started_at"] == 0 and status in {"cancelled", "not_started", "claimed"}:
            continue
        settled = row["settled_at"]
        name = row["operation_type"]
        if (status not in {"succeeded", "failed"} or type(settled) not in (int, float)
                or not math.isfinite(settled) or settled <= 0 or not isinstance(name, str) or not name):
            return False
        if allow_published_write and status == "succeeded" and row["published"]:
            # 仍须由恢复入口按原 attempt 的完整归档和当前执行权复验；普通命令不借此放行。
            continue
        names.add(name)
    return not names or _declared_readonly_operations(agent, names)


def _fail_unreadable_processing(
    paths: GatewayPaths,
    request_path: Path,
    load_error: dict,
    context: _RecoveryContext,
) -> str:
    payload = {"id": request_path.stem, "kind": "unknown", "created_at": 0, "attempts": 0}
    failure_context = {
        "request_path": request_path,
        "payload": payload,
        "status": "failed",
        "error_code": "GATEWAY_REQUEST_LOAD_ERROR",
        "error": str(load_error.get("message") or "gateway processing request file could not be read"),
        "event_type": "gateway_request_processing_failed",
        "agent": context.agent,
        "request_load_error": load_error,
    }
    response = _build_gateway_failure_response(failure_context)
    try:
        terminalize_gateway_request_file(
            paths,
            request_path,
            paths.failed,
            request_path.stem,
            terminal_response=response,
        )
    except OSError as exc:
        _report_gateway_side_effect_error("archive_gateway_unreadable_request", request_path.stem, exc)
        return ""
    _publish_gateway_failure_response(paths, failure_context, response)
    return "failed"


def _non_negative_int(value: object, *, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


# LLM: 证明不授执行权；新库存边界须绑定原claim与原响应。旧已选集合沿旧合同，旧pending缺边界必须保持未确认。
# 函数用途: 校验清理清单仍精确绑定原owner/request/parent/claim。
class _TerminalAuthorityCorruption(DataCorruptionError):
    """确定性终态源文件损坏，可对当前索引版本隔离。"""


def _validated_capability_closeout(payload, *, owner_id=None, paths=None):
    proof = payload.get("capability_closeout")
    if proof is None:
        return None
    from .request_binding import gateway_runtime_authority

    rid = payload.get("id")
    authority = gateway_runtime_authority(payload, rid)
    runtime = payload.get("conversation_runtime")
    parent = str(authority.get("task_id") or (runtime.get("task_id") if isinstance(runtime, dict) else "") or rid)
    if (not isinstance(proof, dict) or proof.get("schema_version") != "gateway_capability_closeout.v1"
            or proof.get("request_id") != rid or proof.get("parent_task_id") != parent
            or type(proof.get("owner_id")) is not str or not proof["owner_id"]
            or (owner_id is not None and proof["owner_id"] != owner_id)
            or any(type(proof.get(key)) is not type(payload.get(key, "" if key != "lease_epoch" else 0))
                   or proof.get(key) != payload.get(key, "" if key != "lease_epoch" else 0)
                   for key in ("execution_attempt_id", "lease_epoch", "lease_owner"))
            or proof.get("reason") not in {"parent_turn_ended", "parent_turn_interrupted"}
            or type(proof.get("acknowledged")) is not bool
            or not isinstance(proof.get("terminal_response"), dict)
            or proof["terminal_response"].get("id") != rid
            or type(proof.get("snapshot_pending", False)) is not bool
            or (proof.get("snapshot_pending") is True and proof["acknowledged"])
            or not isinstance(proof.get("requests"), dict)
            or (not proof["requests"] and not (proof["acknowledged"] or proof.get("snapshot_pending")))):
        raise _TerminalAuthorityCorruption("gateway capability closeout identity unavailable")
    response = payload.get("terminal_response")
    if "terminal_response" in payload and not _same_terminal_response(None, rid, response, proof["terminal_response"]):
        if not (_terminal_lease_matches(payload, proof) and _legacy_terminal_diagnostics(
            paths, rid, response, proof["terminal_response"],
        )):
            raise _TerminalAuthorityCorruption(
                "gateway terminal_response differs from capability_closeout.terminal_response. "
                "Only the verified old chunk_stream_path or a nonnegative integer input_settlement_errors may be appended."
            )
    for run_id, ids in proof["requests"].items():
        if (type(run_id) is not str or not run_id or not isinstance(ids, list) or not ids
                or any(type(value) is not str or not value for value in ids) or len(ids) != len(set(ids))):
            raise _TerminalAuthorityCorruption("gateway capability closeout request identity unavailable")
    boundary = proof.get("selection_boundary")
    if boundary is not None:
        if (not isinstance(boundary, dict) or boundary.get("schema_version") != "gateway_capability_selection.v1"
                or boundary.get("scope") != _capability_selection_scope(proof)
                or not isinstance(boundary.get("children"), dict)
                or (proof.get("snapshot_pending") and proof["requests"])):
            raise _TerminalAuthorityCorruption("gateway capability selection boundary unavailable")
        for run_id, metadata in boundary["children"].items():
            if not isinstance(metadata, dict):
                raise _TerminalAuthorityCorruption("gateway capability selection metadata unavailable")
            count, indices = metadata.get("request_count"), metadata.get("open_indices")
            has_descendant_root = "root_id" in metadata
            expected_parent = proof["parent_task_id"]
            if has_descendant_root:
                descendant_valid = (
                    type(metadata.get("root_id")) is str
                    and metadata.get("root_id") == expected_parent
                    and type(metadata.get("parent_task_id")) is str
                    and bool(metadata.get("parent_task_id"))
                    and metadata.get("parent_task_id") != expected_parent
                )
            else:
                descendant_valid = metadata.get("parent_task_id") == expected_parent
            if (type(run_id) is not str or not run_id or metadata.get("run_id") != run_id
                    or metadata.get("owner_id") != proof["owner_id"]
                    or not descendant_valid
                    or type(metadata.get("state_revision")) is not int or metadata["state_revision"] < 1
                    or type(count) is not int or count < 1 or not isinstance(indices, list) or not indices
                    or any(type(i) is not int or not 0 <= i < count for i in indices)
                    or len(indices) != len(set(indices))
                    or type(metadata.get("request_prefix_sha256")) is not str
                    or len(metadata["request_prefix_sha256"]) != 64):
                raise _TerminalAuthorityCorruption("gateway capability selection metadata unavailable")
        if not proof.get("snapshot_pending") and (
                proof["requests"].keys() != boundary["children"].keys()
                or any(len(ids) != len(boundary["children"][run_id]["open_indices"])
                       for run_id, ids in proof["requests"].items())):
            raise _TerminalAuthorityCorruption("gateway capability selected set changed")
    return proof


# LLM: 纯投影固定原owner/parent/request/attempt/lease/reason及响应字节摘要；不能单独充当来源或恢复许可。
# 函数用途: 让首份库存边界和以后还原的集合始终属于原来那次结果。
def _capability_selection_scope(proof):
    import hashlib

    scope = {key: proof[key] for key in ("owner_id", "parent_task_id", "request_id", "execution_attempt_id",
                                         "lease_epoch", "lease_owner", "reason")}
    scope["terminal_response_sha256"] = hashlib.sha256(json.dumps(proof["terminal_response"],
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return scope


# LLM: live和冷恢复唯一pending转换；只读原库存，先耐久发表精确ID才可写孩子；缺边界的旧证明不补造，来源拒绝不重试。
# 函数用途: 把有原库存证据的未完快照恢复成不可扩大的清理清单。
def _resume_capability_snapshot(workspace, proof, publish):
    from ..conversation.agent_activity import parent_capability_request_snapshot

    if not proof.get("snapshot_pending"):
        return True
    boundary = proof.get("selection_boundary")
    if boundary is None or publish is None:
        return False
    for attempt in range(2):
        selected = {}
        try:
            parent_capability_request_snapshot(None, proof["parent_task_id"], request_ids=selected,
                                               selection_boundary=boundary, workspace=workspace)
            candidate = dict(proof, requests={run_id: list(ids) for run_id, ids in selected.items()},
                             snapshot_pending=False, acknowledged=not selected)
            publish(candidate)
        except OSError:
            if attempt == 0:
                continue
            return False
        except (DataCorruptionError, ValueError, TypeError):
            return False
        proof.update(candidate)
        return True
    return False


# LLM: 先恢复原pending库存；一次普通IO仅在同一原窗口重试，读回不能豁免locator，来源拒绝不重试。
# 函数用途: 尝试收口并精确读回，未确认时保留父结果旁的待办证明。
def _reconcile_capability_closeout(workspace, proof, *, close=None, publish=None):
    from ..conversation.agent_activity import (
        parent_capability_request_snapshot,
        reconcile_parent_capability_requests,
    )

    if not _resume_capability_snapshot(workspace, proof, publish):
        return False
    boundary = proof.get("selection_boundary")
    metadata = boundary["children"] if boundary is not None else None
    if boundary is not None:
        observed = {}
        try:
            parent_capability_request_snapshot(None, proof["parent_task_id"], request_ids=observed,
                                               selection_boundary=boundary, workspace=workspace)
        except (OSError, DataCorruptionError, ValueError, TypeError):
            return False
        if proof["requests"] != {run_id: list(ids) for run_id, ids in observed.items()}:
            return False
    from ..concurrency.retry import retry_remaining_seconds

    selected = {run_id: tuple(ids) for run_id, ids in proof["requests"].items()}
    for attempt in range(2):
        write_confirmed = False
        try:
            if close is None:
                reconcile_parent_capability_requests(workspace, proof["parent_task_id"], proof["reason"], selected,
                                                    selection_metadata=metadata)
            else:
                close()
            write_confirmed = True
        except OSError:
            pass
        except (DataCorruptionError, ValueError, TypeError):
            return False
        try:
            confirmed = reconcile_parent_capability_requests(workspace, proof["parent_task_id"], proof["reason"], selected,
                                                            read_only=True, selection_metadata=metadata)
            if confirmed and write_confirmed:
                return True
        except (OSError, ValueError, TypeError):
            pass
        remaining = retry_remaining_seconds()
        if remaining is not None and remaining <= 0:
            break
    return False


# 只取原 owner 已常驻的工作区；冷 owner 未能收口时保留欠账等待下次投影。
# 函数用途: 在合法恢复短窗中补精确孩子清理，不重跑模型或更换终答。
def _recover_parent_capability_closeout(payload, agent, *, publish=None, paths=None):
    import copy

    proof = _validated_capability_closeout(payload, paths=paths)
    if proof is None or proof["acknowledged"]:
        return payload
    proof = copy.deepcopy(proof)
    try:
        owner_agent = _capability_closeout_owner_agent(agent, payload, proof["owner_id"])
        if owner_agent is None:
            return payload
        workspace = owner_agent.subagents.workspace
    except OSError:
        return payload
    proof["acknowledged"] = _reconcile_capability_closeout(workspace, proof, publish=publish)
    return dict(payload, capability_closeout=proof)


# LLM: S5-1c：宿主Agent本身就是证明owner时直接用；否则按请求冻结owner（host_request_owner.v1，经与会话库同一个resolver）
#   只取 owner 池里已常驻的实例，不新建或登记活跃 owner。
#   实例home的owner必须与证明owner完全一致；解析失败、冷owner或不一致都返回None，欠账原样保留，绝不回落到别的用户。
def _capability_closeout_owner_agent(agent, payload, owner_id):
    if agent is None:
        return None
    if agent.home_paths.owner_id == owner_id:
        return agent
    from .request_worker import (
        _resolve_loaded_request_agent_for_owner,
        _resolve_request_owner_identity,
    )

    try:
        owner_agent = _resolve_loaded_request_agent_for_owner(agent, _resolve_request_owner_identity(agent, payload))
    except Exception:  # noqa: BLE001 归属解析失败只保留原欠账，等下一次停放到期重试。
        return None
    if (owner_agent is None or getattr(getattr(owner_agent, "home_paths", None), "owner_id", None) != owner_id
            or getattr(owner_agent, "subagents", None) is None):
        return None
    return owner_agent


def _terminal_closeout_owner_epoch(payload, agent, owner_epoch):
    """按原 owner 读取已有代次，恢复器不激活或补写 owner epoch。"""
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import runtime_db_path
    from ..user_space.owner_epoch import require_current
    from ..user_space.owner_resolver import resolve_owner_home
    from .request_worker import _resolve_request_owner_identity

    if agent is None and owner_epoch is not None:
        raise BlockingIOError("gateway terminal owner-epoch validation awaits the original owner")
    config = getattr(agent, "config", None)
    if not getattr(config, "owner_epoch_fence_enabled", False):
        return None
    if owner_epoch is None:
        raise DataCorruptionError(
            "GATEWAY_TERMINAL_OWNER_EPOCH_UNAVAILABLE: original terminal intent has no owner epoch; "
            "canonical write not_started; verify original owner generation")
    home = resolve_owner_home(agent.home_paths.root, _resolve_request_owner_identity(agent, payload))
    db_path = runtime_db_path(home.home_dir)
    if not db_path.is_file():
        raise FileNotFoundError("original owner epoch database is unavailable")
    repository = RuntimeRepository(db_path, read_only=True)
    require_current(repository, owner_epoch)
    return repository, owner_epoch, config


def _terminal_recovery_owner_id(payload, agent):
    if agent is None:
        return None
    from ..user_space.owner_resolver import resolve_owner_home
    from .request_worker import _resolve_request_owner_identity

    owner = _resolve_request_owner_identity(agent, payload)
    return resolve_owner_home(agent.home_paths.root, owner).owner_id


def _capability_closeout_pending(payload):
    proof = payload.get("capability_closeout")
    return proof is not None and (not isinstance(proof, dict) or proof.get("acknowledged") is not True)


# LLM: 插话持久操作经 guidance 领域组件； A canonical archive always wins over a leftover hot record. Legacy sealed processing rows
# are committed without re-running the provider. Exact request-affine claim cleanup precedes
# the same canonical commit, so a cleanup I/O failure remains a commit retry, not a model retry.
# 归档后退出回合锁，再结算可能涉及其他输入的回执。
#   S5-1c：能力收口按证明owner路由（见 _recover_parent_capability_closeout），收尾marker带 closeout_retry 以便未确认时停放。
# 函数用途: 补交已封口的答复和执行权释放，不重跑模型；随后修复用户可见投影。
def _recover_committed_terminal_processing(
    paths: GatewayPaths,
    request_path: Path,
    request_id: str,
    *,
    payload: dict,
    agent: SimpleAgent | None,
    wait_for_turn: bool = True,
    projection_version: int | None = None,
) -> str:
    conversation_store, settlement_ok = None, True
    retained = None
    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    with ExitStack() as leases, ExitStack() as turn:
        managed = MANAGED_BUSINESS_INGRESS_KEY in payload
        managed_store = _recovery_conversation_store(agent, payload, paths, leases) if managed else None
        if wait_for_turn:
            turn.enter_context(gateway_turn_transition(paths, request_id))
        elif not turn.enter_context(try_gateway_turn_transition(paths, request_id)):
            return ""  # 未进入原回合，保留这一版投影责任给下一拍。
        canonical = paths.terminal / f"{request_id}.json"
        # 终态未知向原恢复故障上报，不把旧 processing 当作新的终态来源。
        canonical_committed = _processing_terminal_exists(paths, request_path, payload)
        if canonical_committed:
            report = read_json_file_report(
                canonical,
                context="gateway.recovery.terminal.read",
                blocking=wait_for_turn,
            )
            if not wait_for_turn and report.lock_busy:
                return ""  # 尚未读取或修改原件，先退出 T 锁，保留原票。
            if report.transient and report.source_error is not None:
                raise report.source_error
            if report.load_error is not None or not report.payload:
                raise DataCorruptionError(
                    f"canonical gateway terminal archive is unreadable: {request_id}"
                )
            terminal_payload = report.payload
            require_standalone_request(terminal_payload)
        else:
            terminal_payload = dict(payload)
            from .terminal_closeout_intent import read_terminal_closeout

            retained = read_terminal_closeout(paths, terminal_payload, include_owner_epoch=True)
            if retained is not None:
                _terminal_closeout_owner_epoch(terminal_payload, agent, retained[2])
            proof = _validated_capability_closeout(terminal_payload, paths=paths)
            if proof is not None and terminal_payload.get("schema_version") != "gateway_terminal_request.v1":
                terminal_payload = _terminal_gateway_request_payload(request_id, terminal_payload, proof["terminal_response"])
        terminal_response = terminal_payload.get("terminal_response")
        if (
            terminal_payload.get("schema_version") != "gateway_terminal_request.v1"
            or str(terminal_payload.get("id") or "").strip() != request_id
            or not isinstance(terminal_response, dict)
            or not terminal_response
        ):
            raise _TerminalAuthorityCorruption(
                f"gateway terminal archive is incomplete: {request_id}"
            )
        _validated_terminal_chunk_target(paths, request_id, terminal_response)
        try:
            validated_gateway_request_fingerprint(terminal_payload, request_id)
        except DataCorruptionError as error:
            raise _TerminalAuthorityCorruption(f"gateway terminal request fingerprint conflicts: {request_id}") from error
        proof = _validated_capability_closeout(terminal_payload, paths=paths)
        if proof is not None and terminal_response != proof["terminal_response"]:
            # 只在原 owner 核实后迁移旧 v1 的派生诊断。原 proof/hash 与 commit token 保持原值。
            owner_id = _terminal_recovery_owner_id(terminal_payload, agent)
            if owner_id is None:
                raise BlockingIOError("gateway terminal diagnostics migration awaits the original owner")
            if proof["owner_id"] != owner_id:
                raise _TerminalAuthorityCorruption("gateway terminal diagnostics migration owner differs from original owner")
            from hashlib import sha256

            original_response = terminal_response
            terminal_response = dict(proof["terminal_response"])
            diagnostics = _legacy_terminal_diagnostics(paths, request_id, original_response, terminal_response)
            if not diagnostics:
                raise _TerminalAuthorityCorruption("gateway terminal legacy diagnostics changed before migration")
            terminal_payload = dict(terminal_payload, terminal_response=terminal_response,
                terminal_response_migration={
                    "schema_version": "gateway_terminal_response_migration.v1",
                    "source_schema_version": terminal_payload["schema_version"],
                    "previous_sha256": sha256(json.dumps(original_response, sort_keys=True).encode()).hexdigest(),
                    "verified_sha256": sha256(json.dumps(terminal_response, sort_keys=True).encode()).hexdigest(),
                    **diagnostics,
                })
            # 封存段中的旧文件仍是原权威，只在本轮内解释其派生字段。
            if not canonical_committed or gateway_record_exists(canonical):
                write_json_file_atomic(canonical if canonical_committed else request_path,
                                       terminal_payload, durability="terminal" if canonical_committed else "state")
        check_io_deadline(deadline)
        if managed or MANAGED_BUSINESS_INGRESS_KEY in terminal_payload:
            if _same_managed_recovery_scope(terminal_payload, payload):
                conversation_store = managed_store
        else:
            conversation_store = _recovery_conversation_store(agent, terminal_payload, paths, leases)
        guidance_key = None
        if (canonical_committed and request_path == canonical and projection_version is not None
                and conversation_store is not None):
            stamp = projection_file_stamp(canonical)
            if stamp not in {"missing", "invalid"}:
                guidance_key = projection_version, stamp
        with _TERMINAL_RETRY_GATE:
            guidance_done = guidance_key is not None and _TERMINAL_GUIDANCE_PROGRESS.get(canonical) == guidance_key
        if not guidance_done:
            terminal_payload, settlement_ok = _settle_recovered_guidance(
                request_id, terminal_payload, terminal_response, conversation_store, canonical_committed,
                retained=retained is not None,
            )
            if settlement_ok and guidance_key is not None and projection_file_stamp(canonical) == guidance_key[1]:
                with _TERMINAL_RETRY_GATE:
                    _TERMINAL_GUIDANCE_PROGRESS[canonical] = guidance_key
                    _TERMINAL_GUIDANCE_PROGRESS.move_to_end(canonical)
                    if len(_TERMINAL_GUIDANCE_PROGRESS) > _TERMINAL_RETRY_CACHE_MAX_COUNT:
                        _TERMINAL_GUIDANCE_PROGRESS.popitem(last=False)
        if not canonical_committed:
            terminal_payload = _terminal_gateway_request_payload(
                request_id,
                terminal_payload,
                terminal_response,
            )
        def publish_selection(proof):
            write_json_file_atomic(canonical if canonical_committed else request_path,
                                   dict(terminal_payload, capability_closeout=proof))

        check_io_deadline(deadline)
        reconciled = _recover_parent_capability_closeout(terminal_payload, agent, publish=publish_selection, paths=paths)
        if reconciled != terminal_payload:
            # 只发表原证明的确认，不改变终答、claim或请求指纹；投影随后沿原幂等链修复。
            write_json_file_atomic(canonical if canonical_committed else request_path, reconciled)
            terminal_payload = reconciled
        target = gateway_terminal_projection_folder(paths, terminal_response)
        check_io_deadline(deadline)
        _finish_gateway_conversation_claim(terminal_payload, request_id, conversation_store)
        _commit_gateway_terminal_request(
            paths,
            request_path,
            target,
            request_id,
            terminal_payload,
        )

        turn.close()
        from .input_delivery_service import settle_gateway_inputs_for_turn

        check_io_deadline(deadline)
        summary = settle_gateway_inputs_for_turn(
            paths,
            target_turn_id=request_id,
            conversation_store=conversation_store,
        )
    check_io_deadline(deadline)
    repair_gateway_chunk_projection(paths, request_id, terminal_response)
    projection = gateway_terminal_response_projection(paths, request_id, terminal_response)
    publish_terminal_response_projection(paths, request_id, projection)
    append_gateway_history_once(paths, projection)
    mark_gateway_terminal_projection_complete(paths, request_id, terminal_response,
                                              settlement_pending=not settlement_ok or bool(summary.get("errors")),
                                              closeout_retry=True)
    return "archived"


class _TerminalResponseAlreadyPacked(Exception):
    """原响应已按同一份内容发表；本次更新不应重新创建散件。"""


def publish_terminal_response_projection(paths: GatewayPaths, request_id: str, projection: dict) -> None:
    """只补写规范终答的派生结果。相同热件/冷件不可因重放获得新时间戳。"""
    from ..user_space import kept_files

    path = gateway_response_path(paths, request_id)
    is_kept = kept_files.active_ref(path) is not None
    # 还没有热件时，封存件由下面写入的那一笔里查一次就够。
    if kept_files.exists(path) if is_kept else os.path.lexists(path) or (paths.receipt_archive / "segments").is_dir():
        report = read_json_snapshot(path, trusted_root=paths.root, deadline=gateway_cleanup_deadline())
        if isinstance(report.source_error, (json.JSONDecodeError, UnicodeDecodeError)):
            repair_incomplete_terminal_projection(paths.root, path, projection)
            return
        if report.load_error is not None:
            if report.source_error is not None:
                raise report.source_error
            raise DataCorruptionError("gateway terminal response cannot be verified")
        if report.payload and json.dumps(report.payload, sort_keys=True) == json.dumps(projection, sort_keys=True):
            return
    def update(current):
        # 821 两个正规写者读到未发布：第二个落锁时，第一份可能已留热或已清退为冷件。
        if not current and (kept_files.has_archive(paths.root) if is_kept else (paths.receipt_archive / "segments").is_dir()):
            from .runtime_file_retention import lookup_gateway_terminal_segment

            raw = (lookup_gateway_receipt_bytes(path, deadline=gateway_cleanup_deadline()) if is_kept else
                   lookup_gateway_terminal_segment(paths, "responses", path.name, deadline=gateway_cleanup_deadline()))
            if raw is not None and json.dumps(json.loads(raw), sort_keys=True) == json.dumps(projection, sort_keys=True):
                raise _TerminalResponseAlreadyPacked
        return projection

    try:
        update_json_file_atomic(path, update, deadline=gateway_cleanup_deadline())
    except _TerminalResponseAlreadyPacked:
        if not is_kept:
            from .io import release_moved_lock_sidecar

            release_moved_lock_sidecar(path)


def _update_terminal_marker(marker, merge, *, deadline):
    """原 marker 锁内补读。空字典不能区分缺失和半截 JSON；只有真缺失才查封存版。"""
    from ..contracts.optimization_contracts import require_schema_generation

    def update(current):
        if not current:
            report = read_json_snapshot(marker, context="gateway.terminal_marker.merge", deadline=deadline)
            if report.load_error is not None:
                if report.source_error is not None:
                    raise report.source_error
                raise DataCorruptionError("gateway terminal marker cannot be verified")
            current = report.payload
            require_schema_generation(current)
        if current.get("request_id", marker.stem) != marker.stem:
            raise DataCorruptionError("gateway terminal marker does not match request")
        return merge(current)

    return update_json_file_atomic(marker, update, deadline=deadline)


# LLM: The canonical terminal archive remains the sole completion authority. This marker is only
# a rebuildable acknowledgement that every derived projection was checked once for the exact
# canonical file version; changing or deleting a projection invalidates the fast path.
# LLM: marker仅为投影与原结算欠账，不授完成/释放权；展示补交不能清掉已存在的pending。
#   S5-1c：closeout_retry=True 只由恢复路径（刚按原owner试过能力收口）传入：收口仍未确认就按次数倍增停放到期时间，
#   投影车道据此先确认这一行、到期再唤醒重试，不再每拍重结算；正常完成路径不停放，首个投影拍立即重试一次。
# 函数用途: 记录原终态展示版本，保留未结输入等待下轮准确补交。
def mark_gateway_terminal_projection_complete(
    paths: GatewayPaths,
    request_id: str,
    terminal_response: dict,
    *, settlement_pending: bool | None = None,
    closeout_retry: bool = False,
) -> Path:
    selected = str(request_id or "").strip()
    if not selected:
        raise ValueError("gateway terminal projection marker requires request_id")
    canonical = paths.terminal / f"{selected}.json"
    canonical_report = read_json_file_report(
        canonical,
        context="gateway.recovery.terminal_marker.canonical",
    )
    if canonical_report.load_error is not None or not canonical_report.payload:
        raise DataCorruptionError(
            f"canonical gateway terminal archive is unreadable: {selected}"
        )
    if not _same_terminal_response(
        paths, selected, canonical_report.payload.get("terminal_response"), terminal_response,
    ):
        raise DataCorruptionError(
            f"gateway terminal response conflicts with canonical archive: {selected}"
        )
    target = gateway_terminal_projection_folder(paths, terminal_response)
    projection = target / canonical.name
    projection_report = read_json_file_report(
        projection,
        context="gateway.recovery.terminal_marker.projection",
    )
    if (
        projection_report.load_error is not None
        or not projection_report.payload
        or not _same_gateway_terminal_outcome(
            canonical_report.payload,
            projection_report.payload,
            paths=paths,
        )
    ):
        raise DataCorruptionError(
            f"gateway terminal outcome projection is incomplete: {selected}"
        )
    rewritten = _refresh_terminal_display_projection(projection, canonical_report.payload, projection_report.payload)
    if rewritten is not None and projection_report.kept_stamp is not None:
        projection_report = read_json_file_report(projection, context="gateway.recovery.terminal_marker.projection")
        if projection_report.load_error is not None or projection_report.payload != rewritten:
            raise BlockingIOError("gateway terminal projection changed before confirmation")
    response_path = gateway_response_path(paths, selected)
    response_report = read_json_file_report(
        response_path,
        context="gateway.recovery.terminal_marker.response",
    )
    if response_report.load_error is not None or not _same_terminal_response(
        paths, selected, response_report.payload, terminal_response,
    ):
        raise DataCorruptionError(
            f"gateway terminal response projection is incomplete: {selected}"
        )
    marker = _terminal_projection_marker_path(paths, selected)
    from .durable_commit import TERMINAL_COMMIT_TOKEN

    token = canonical_report.payload.get(TERMINAL_COMMIT_TOKEN)
    previous = read_json_snapshot(marker, trusted_root=paths.root, deadline=gateway_cleanup_deadline())
    incomplete = isinstance(previous.source_error, (json.JSONDecodeError, UnicodeDecodeError))
    if previous.load_error is not None and not incomplete:
        if previous.source_error is not None:
            raise previous.source_error
        raise DataCorruptionError("gateway terminal confirmation cannot be verified")
    if token and previous.payload.get(TERMINAL_COMMIT_TOKEN) != token:
        if kept_files.owns_write(marker):
            # 正开着网关写事务，不能再等回合锁；这一行留给后台 projector 按原顺序补确认。
            raise BlockingIOError("gateway terminal confirmation is missing")
        with gateway_turn_transition(paths, selected):
            fresh = read_json_file_report(canonical).payload
            if fresh.get(TERMINAL_COMMIT_TOKEN) != token:
                raise DataCorruptionError("原终态持久确认代次发生变化")
            _confirm_terminal_durability(canonical, fresh, trusted_root=paths.root)
    elif not token and incomplete:
        # 旧代无令牌；只能补回待结提示，不能从展示推导已结算。
        repair_incomplete_terminal_projection(paths.root, marker, {"request_id": selected, "settlement_pending": True})
    closeout_pending = _capability_closeout_pending(canonical_report.payload)
    stamps, revisions = {}, {}
    for field, path, report in (("canonical_stamp", canonical, canonical_report),
                                ("projection_stamp", projection, projection_report),
                                ("response_stamp", response_path, response_report)):
        if report.kept_stamp is None:
            stamps[field] = _required_terminal_stamp(path)
        else:
            size, mtime_ns, revision = report.kept_stamp
            stamps[field] = {"size": size, "mtime_ns": mtime_ns}
            if not _valid_terminal_stamp(stamps[field]):
                raise _TerminalStampUnavailable(path)
            revisions[field] = revision
    if revisions:
        stamps["kept_revisions"] = revisions

    def complete(current):
        # 展示与输入收尾可交错，必须在原 marker 写锁内合并刚刚提交的欠账。
        if token and current.get(TERMINAL_COMMIT_TOKEN) != token:
            raise BlockingIOError("gateway terminal confirmation changed before projection")
        pending = settlement_pending
        if pending is None or incomplete and pending is False:
            pending = current.get("settlement_pending", incomplete)
        return {
            **({TERMINAL_COMMIT_TOKEN: token} if token else {}),
            "schema_version": _TERMINAL_PROJECTION_MARKER_SCHEMA,
            "display_derivation_version": 1,
            "request_id": selected,
            "projection_folder": target.name,
            "settlement_pending": pending is not False,
            "capability_closeout_pending": closeout_pending,
            **_capability_closeout_park(current, closeout_pending, closeout_retry),
            **stamps,
            "updated_at": time.time(),
        }

    completed = _update_terminal_marker(marker, complete, deadline=gateway_cleanup_deadline())
    from ..user_space import kept_files as _kept_mod

    if (not _kept_mod.is_enabled(paths.root, scope="gateway")
            and token and canonical_report.payload.get("terminal_segment_generation") == token
            and not completed["settlement_pending"] and not closeout_pending):
        from .runtime_file_retention import (
            gateway_terminal_packing_policy,
            pack_completed_gateway_terminal,
        )

        try:
            policy = gateway_terminal_packing_policy(paths)
            if policy is not None:
                pack_completed_gateway_terminal(paths, selected, period=policy[0], max_bytes=policy[1])
        except (OSError, ValueError, sqlite3.Error, DataCorruptionError) as exc:
            _report_gateway_side_effect_error("pack_gateway_terminal", selected, exc)
    return marker


# 恢复路径试过原owner收口仍未确认时，投影行第一次停放的秒数；之后每次未确认翻倍。
_CAPABILITY_CLOSEOUT_RETRY_BASE_SECONDS = 60.0
# 能力收口停放的封顶秒数，与终态投影每小时完整复核同频。
_CAPABILITY_CLOSEOUT_RETRY_MAX_SECONDS = 3600.0


# LLM: S5-1c：停放只是投影车道的重试节拍提示，不确认、不改证明，也不进canonical。收口已确认就不再带停放字段；恢复路径
#   （attempted）每次未确认把次数+1并倍增到期时间（封顶每小时）；其它写入沿用上一份marker的停放，不把退避清零。
# 函数用途: 计算未确认能力收口写进投影marker的停放字段。
def _capability_closeout_park(previous: dict, pending: bool, attempted: bool) -> dict:
    if not pending:
        return {}
    attempts = previous.get("capability_closeout_attempts")
    attempts = attempts if type(attempts) is int and attempts > 0 else 0
    if not attempted:
        retry_at = previous.get("capability_closeout_retry_at")
        if attempts and type(retry_at) in (int, float) and math.isfinite(retry_at):
            return {"capability_closeout_attempts": attempts, "capability_closeout_retry_at": retry_at}
        return {}
    attempts += 1
    delay = min(_CAPABILITY_CLOSEOUT_RETRY_MAX_SECONDS,
                _CAPABILITY_CLOSEOUT_RETRY_BASE_SECONDS * 2 ** min(attempts - 1, 16))
    return {"capability_closeout_attempts": attempts, "capability_closeout_retry_at": time.time() + delay}


# LLM: S5-1c：到期时间必须是有限数、在未来且不超过封顶窗口；坏值或过远的值一律按已到期处理，不能把欠账永久藏起来。
# 函数用途: 判断marker里未确认的能力收口此刻是否仍在停放期内，停放中返回到期时间。
def _capability_closeout_parked_until(marker: dict, now: float | None = None) -> float | None:
    retry_at = marker.get("capability_closeout_retry_at")
    if marker.get("capability_closeout_pending") is not True or type(retry_at) not in (int, float):
        return None
    now = time.time() if now is None else now
    if not math.isfinite(retry_at) or not now < retry_at <= now + _CAPABILITY_CLOSEOUT_RETRY_MAX_SECONDS:
        return None
    return float(retry_at)


# LLM: A marker may skip expensive conversation/history reconciliation only while all three exact
# files still match the versions observed after the successful projection transaction.
# 未结输入标记不构成追平，快照不授予 owner 写权。
#   S5-1c：严格口径不变（能力收口未确认就不算追平），封存/失败观察照旧只认它；停放口径另见 _terminal_projection_parked_until。
# 函数用途: 检查原终态展示与结算欠账，变化后回原幂等修复。
def _terminal_projection_marker_matches(paths: GatewayPaths, canonical: Path, *, marker_report=None) -> bool:
    marker = _terminal_projection_current_marker(paths, canonical, marker_report=marker_report)
    return marker is not None and marker.get("capability_closeout_pending") is False


# 普通读取和换库复核共用凭据检查，只有合格凭据才能指定展示目录和三份原件的预期版本。
def _kept_terminal_proof(key, marker):
    from .durable_commit import TERMINAL_COMMIT_TOKEN

    if not isinstance(marker, dict):
        return None
    folder = marker.get("projection_folder")
    token = marker.get(TERMINAL_COMMIT_TOKEN)
    fields = ("canonical_stamp", "projection_stamp", "response_stamp")
    revisions = marker.get("kept_revisions")
    if not (isinstance(revisions, dict) and all(type(revisions.get(field)) is int for field in fields)
            # 有提交标记以前写下的终态没有它，收尾证明里也就没有；两边都没有才算对得上。
            and folder in ("done", "failed") and (token is None or (isinstance(token, str) and token))
            and marker.get("schema_version") == _TERMINAL_PROJECTION_MARKER_SCHEMA
            and marker.get("display_derivation_version") == 1
            and marker.get("request_id") == key[:-5]
            and marker.get("settlement_pending") is False
            and type(marker.get("capability_closeout_pending")) is bool
            and all(_valid_terminal_stamp(marker.get(field)) for field in fields)):
        return None
    return folder, (token, *(marker[field][part] for field in fields for part in ("size", "mtime_ns")),
                    *(revisions[field] for field in fields))


# 单条核对只取凭据指定的那份展示，抢救时由批量联查提供相同顺序的字段。
def _kept_terminal_marker_current(conn, key: str, marker: dict) -> bool:
    proof = _kept_terminal_proof(key, marker)
    if proof is None:
        return False
    folder, expected = proof
    projection = kept_files.FAMILIES[f"gateway_request_{folder}"]
    row = conn.execute(f"""
        SELECT c.body,c.mtime_ns,{projection.size_sql("p.body")},p.mtime_ns,
               {kept_files.FAMILIES["gateway_response"].size_sql("r.body")},r.mtime_ns,
               c.revision,p.revision,r.revision
        FROM kept_files c JOIN kept_files p ON p.key=c.key AND p.family=?
        JOIN kept_files r ON r.key=c.key AND r.family='gateway_response'
        WHERE c.family='gateway_request_terminal' AND c.key=?""",
        (projection.name, key)).fetchone()
    return _kept_terminal_matches(row, expected)


# 按解包后的规范正文核提交标记与大小，其余尺寸、时间和代次必须在同一份快照中逐项匹配。
def _kept_terminal_matches(row, expected):
    from .durable_commit import TERMINAL_COMMIT_TOKEN

    if row is None:
        return False
    body = kept_files.FAMILIES["gateway_request_terminal"].plain(row[0])
    try:
        record = json.loads(body)
    except ValueError:  # keep: 读不懂的规范终答没有提交标记，下面按「没有标记」比对
        record = None
    kept_token = record.get(TERMINAL_COMMIT_TOKEN) if isinstance(record, dict) else None
    return (kept_token, len(body), *row[1:]) == expected


def _terminal_projection_current_marker(paths: GatewayPaths, canonical: Path, *, marker_report=None) -> dict | None:
    if marker_report is None:
        marker_report = read_json_snapshot(
            _terminal_projection_marker_path(paths, canonical.stem),
            context="gateway.recovery.terminal_marker.read",
            deadline=gateway_cleanup_deadline(),
        )
    marker = marker_report.payload
    if marker_report.load_error is not None or not marker:
        return None
    if kept_files.active_ref(canonical) is not None and kept_files.exists(canonical):
        with kept_files.read_connection(paths.root) as conn:
            return marker if _kept_terminal_marker_current(conn, canonical.name, marker) else None
    folder_name = str(marker.get("projection_folder") or "").strip()
    target = (
        paths.done
        if folder_name == paths.done.name
        else paths.failed
        if folder_name == paths.failed.name
        else None
    )
    if target is None:
        return None
    projection = target / canonical.name
    response_path = gateway_response_path(paths, canonical.stem)
    current = bool(
        marker.get("schema_version") == _TERMINAL_PROJECTION_MARKER_SCHEMA
        and marker.get("display_derivation_version") == 1
        and marker.get("settlement_pending") is False
        and str(marker.get("request_id") or "").strip() == canonical.stem
        and all(_valid_terminal_stamp(marker.get(field))
                for field in ("canonical_stamp", "projection_stamp", "response_stamp"))
        and marker.get("canonical_stamp")
        == _terminal_projection_file_stamp(canonical)
        and marker.get("projection_stamp")
        == _terminal_projection_file_stamp(projection)
        and marker.get("response_stamp")
        == _terminal_projection_file_stamp(response_path)
    )
    return marker if current else None


# LLM: S5-1c：只给投影车道用（确认、审计唤醒）。marker在严格口径下只差“能力收口未确认”且停放未到期时，本行可先确认出待核页，
#   到期后由已知键审计唤醒、交恢复路径按原owner重试；封存与失败观察不用它，停放中的终态不会被封存或报告为已结算。
# 函数用途: 返回停放中能力收口的到期时间（三份文件须与marker一致），不处于停放返回None。
def _terminal_projection_parked_until(paths: GatewayPaths, canonical: Path, *, now: float | None = None) -> float | None:
    report = read_json_snapshot(
        _terminal_projection_marker_path(paths, canonical.stem),
        context="gateway.recovery.terminal_marker.parked",
        deadline=gateway_cleanup_deadline(),
    )
    if report.load_error is not None or not report.payload:
        return None
    parked_until = _capability_closeout_parked_until(report.payload, now)
    if parked_until is None or _terminal_projection_current_marker(paths, canonical, marker_report=report) is None:
        return None
    _note_terminal_parked(canonical, parked_until)
    return parked_until


# 函数用途: 记下停放行的到期时刻（复用审计缓存的锁与容量上限），供投影车道到期按键复核。
def _note_terminal_parked(canonical: Path, until: float) -> None:
    with _TERMINAL_MARKER_AUDIT_LOCK:
        parked = _TERMINAL_PARKED_UNTIL.setdefault(canonical.parent, {})
        if canonical.stem in parked or len(parked) < _TERMINAL_MARKER_AUDIT_CACHE_MAX_COUNT:
            parked[canonical.stem] = until
        if len(_TERMINAL_PARKED_UNTIL) > _TERMINAL_CANDIDATES_CACHE_MAX_COUNT:
            _TERMINAL_PARKED_UNTIL.pop(next(iter(_TERMINAL_PARKED_UNTIL)))


# 函数用途: 复核过的到期停放行出账；复核中重新停放（到期时刻已后移）的保留。
def _forget_due_parked(parked: dict, keys, now: float) -> None:
    with _TERMINAL_MARKER_AUDIT_LOCK:
        for key in keys:
            if parked.get(key, now) <= now:
                parked.pop(key, None)


# LLM: S5-1c：投影车道的确认口径 = 严格一致，或能力收口停放中；严格核对先走（测试替身与原快速路径不变）。
# 函数用途: 判断投影车道此刻能否确认这一终态行。
def _terminal_projection_settled(paths: GatewayPaths, canonical: Path, *, now: float | None = None) -> bool:
    return (_terminal_projection_marker_matches(paths, canonical)
            or _terminal_projection_parked_until(paths, canonical, now=now) is not None)


class _TerminalStampUnavailable(DataCorruptionError):
    """冷段的派生指纹不可核。仅使当前 marker 失效，不能据此隔离规范正文。"""

    def __init__(self, path: Path):
        super().__init__("gateway_terminal_segment_stamp_unreadable")
        self.artifact = path.parent.name


def _valid_terminal_stamp(stamp):
    return (isinstance(stamp, dict) and stamp.keys() == {"size", "mtime_ns"}
            and all(type(value) is int and value > 0 for value in stamp.values()))


def _required_terminal_stamp(path):
    stamp = _terminal_projection_file_stamp(path)
    if not _valid_terminal_stamp(stamp):
        raise _TerminalStampUnavailable(path)
    return stamp


# LLM: File stamps are projection freshness hints, never task-completion authority. Missing files
# use an explicit zero stamp so marker validation fails closed without raising in the hot loop.
# 函数用途: 返回投影文件的大小与纳秒修改时间，用于低成本发现丢失或外部改写。
def _terminal_projection_file_stamp(path: Path) -> dict[str, int]:
    from ..user_space import kept_files

    check_io_deadline(gateway_cleanup_deadline())
    if kept_files.active_ref(path) is not None:
        found = kept_files.read_with_stat(path)
        if found is not None:
            return {"size": int(found[1].st_size), "mtime_ns": int(found[1].st_mtime_ns)}
        if path.parent.name in ("terminal", "done", "failed") and path.parent.parent.name == "requests":
            root, directory = path.parent.parent.parent, f"requests/{path.parent.name}"
        elif path.parent.name == "responses":
            root, directory = path.parent.parent, "responses"
        else:
            return {"size": 0, "mtime_ns": 0}
        if path.suffix == ".json" and kept_files.has_archive(root):
            try:
                stamp = lookup_sealed_terminal_stamp(gateway_paths_from_root(root), directory, path.name,
                                                     deadline=gateway_cleanup_deadline())
            except (DataCorruptionError, ValueError, FileNotFoundError, PermissionError) as exc:
                raise _TerminalStampUnavailable(path) from exc
            if stamp is not None:
                if not _valid_terminal_stamp(stamp):
                    raise _TerminalStampUnavailable(path) from None
                return stamp
        return {"size": 0, "mtime_ns": 0}
    try:
        stat = path.stat()
    except FileNotFoundError:
        if path.parent.name in ("terminal", "done", "failed") and path.parent.parent.name == "requests":
            root, directory = path.parent.parent.parent, f"requests/{path.parent.name}"
        elif path.parent.name == "responses":
            root, directory = path.parent.parent, "responses"
        else:
            return {"size": 0, "mtime_ns": 0}
        if path.suffix == ".json":
            try:
                stamp = lookup_sealed_terminal_stamp(gateway_paths_from_root(root), directory, path.name,
                                                     deadline=gateway_cleanup_deadline())
            except (DataCorruptionError, ValueError, FileNotFoundError, PermissionError) as exc:
                raise _TerminalStampUnavailable(path) from exc
            if stamp is not None:
                if not _valid_terminal_stamp(stamp):
                    raise _TerminalStampUnavailable(path) from None
                return stamp
        return {"size": 0, "mtime_ns": 0}
    except OSError:
        return {"size": 0, "mtime_ns": 0}
    return {"size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}


# LLM: Marker filenames reuse the already validated canonical request filename and live only under
# projection_state; they are indexes and may be deleted to force a complete repair pass.
# 函数用途: 返回单个终态请求的可重建投影完成标记路径。
def _terminal_projection_marker_path(paths: GatewayPaths, request_id: str) -> Path:
    return paths.root / "projection_state" / "terminal_complete" / f"{request_id}.json"


# LLM: 目录时间戳（mtime_ns + 条目大小）只在增删文件时变化，用作稳态节流信号；内容被改写不改目录
#   时间戳，那种破坏交给低频全量复核。目录缺失返回 None，与"没有终态可扫"等价。
# 函数用途: 返回终态目录的增删时间戳，供扫描节流比较。
_KEPT_TERMINAL_CURSORS: dict[Path, dict] = {}


def _terminal_directory_stamp(directory: Path) -> tuple[int, int] | None:
    if kept_files.active_dir(directory) is not None:
        return (kept_files.change_token(directory), 0)
    try:
        stat = directory.stat()
    except OSError:  # absent: missing terminal directory yields empty stamp
        return None
    return (int(stat.st_mtime_ns), int(stat.st_size))


# 精确待核票和发现进度在恢复索引。last_name 只决定轮转起点，进程内访问位置可以丢。
# settlement_pending 只报可运行欠账；quarantined 另计，绝不代表原业务结算成功。
# 类用途: 承载终态投影扫描的位置、节奏与整轮欠账观察，不替代原结算账。
@dataclass(frozen=True)
class _TerminalProjectionCursor:
    last_name: str
    directory_stamp: tuple[int, int] | None
    full_scan_at: float
    caught_up: bool
    settlement_pending: bool = False
    quarantined: int = 0


# LLM: 整轮欠账随原扫描游标持久化，后页成功不得覆盖前页失败；不保存任务/结算权威。
# 函数用途: 原子写入终态投影游标（轮转位置 + 目录时间戳 + 追平状态 + 上次全量复核时间）。
def _write_terminal_projection_cursor(
    cursor_path: Path,
    state: _TerminalProjectionCursor, *, blocking: bool = True,
    step: Callable[[str], None] | None = None,
) -> None:
    payload = {
        "schema_version": "gateway_terminal_projection_cursor.v1",
        "last_name": state.last_name,
        "directory_stamp": list(state.directory_stamp) if state.directory_stamp is not None else None,
        "caught_up": bool(state.caught_up),
        "settlement_pending": bool(state.settlement_pending),
        "quarantined": state.quarantined,
        "full_scan_at": state.full_scan_at,
        "updated_at": time.time(),
    }
    if kept_files.is_enabled(cursor_path.parent.parent, scope="gateway"):
        with _TERMINAL_RETRY_GATE:
            _KEPT_TERMINAL_CURSORS[cursor_path] = payload
        return
    write_json_file_atomic(
        cursor_path,
        payload,
        blocking=blocking,
        write_stage=step,
    )


# LLM: S5-1c P3：游标除 updated_at 外的全部字段与盘上上一份相同就不再原子重写（稳态每拍省一次锁+临时文件+rename）；
#   读不出、schema不同或任一字段不同都照常写，updated_at 仅用于限制单纯位置的落盘频率。
# 函数用途: 判断本拍游标状态是否与盘上已有游标完全相同。
def _terminal_projection_cursor_unchanged(previous: dict, state: _TerminalProjectionCursor) -> bool:
    return bool(
        previous.get("schema_version") == "gateway_terminal_projection_cursor.v1"
        and previous.get("last_name") == state.last_name
        and previous.get("directory_stamp") == (list(state.directory_stamp) if state.directory_stamp is not None else None)
        and previous.get("caught_up") is bool(state.caught_up)
        and previous.get("settlement_pending") is bool(state.settlement_pending)
        and type(previous.get("quarantined")) is int and previous.get("quarantined") == state.quarantined
        and type(previous.get("full_scan_at")) is float and previous.get("full_scan_at") == state.full_scan_at
    )


# 已知键审计里“marker已核且一致”的进程内stat缓存最多保留的终态条数；超出按插入序淘汰，淘汰后回到逐条读marker。
_TERMINAL_MARKER_AUDIT_CACHE_MAX_COUNT = 8192
_TERMINAL_MARKER_AUDIT_CACHE: dict[str, tuple[tuple, float]] = {}
_TERMINAL_MARKER_AUDIT_LOCK = threading.Lock()
# 规范目录不变时也要轮转停放到期和派生文件损坏的复核。只记成功完成的一页。
_TERMINAL_AUDIT_AFTER: dict[Path, float] = {}
# 本进程见过的停放行到期时刻（按终态目录）；到期即按键复核，不等审计页轮转到它。重启后由启动全量发现重新记上。
_TERMINAL_PARKED_UNTIL: dict[Path, dict[str, float]] = {}


# LLM: S5-1c P4：缓存键只用投影目录给出的派生文件（marker、两种展示投影、答复）；canonical不必再stat——审计返回的已确认行
#   说明canonical与确认时记录的stamp相同。paths缺这些目录（轻量替身）返回None，退回逐条完整核对。
# 函数用途: 取一条已确认终态的派生文件stat指纹。
def _terminal_marker_audit_stamps(paths, canonical: Path) -> tuple | None:
    folders = (getattr(paths, "done", None), getattr(paths, "failed", None), getattr(paths, "responses", None))
    if any(folder is None for folder in folders):
        return None
    files = (_terminal_projection_marker_path(paths, canonical.stem), folders[0] / canonical.name,
             folders[1] / canonical.name, gateway_response_path(paths, canonical.stem))
    if kept_files.active_ref(canonical) is not None:
        try:
            info = kept_files.stat_file(canonical)
        except FileNotFoundError as exc:
            # 只有 stat_file 指名本条记录不存在时才走旧投影路径；库或父目录的读取错误原样上抛。
            if exc.filename != str(canonical):
                raise
        else:
            return (("kept", info.revision, info.st_size, info.st_mtime_ns),
                    *(projection_file_stamp(path) for path in files))
    try:
        return tuple(tuple(_terminal_projection_file_stamp(path).values()) for path in files)
    except _TerminalStampUnavailable:
        # 缓存还会探测非目标展示目录。缺少缓存证据时只核对 marker 真正引用的三份文件。
        return None


# LLM: S5-1c P4：已知键审计对已确认行的marker核对是可重建投影的新鲜度检查。派生文件stat指纹都没变、距上次完整读核不到一小时
#   （停放中的行不超过停放到期）就沿用上次“一致”的结论，省掉nofollow逐级打开读marker；任一指纹变化、淘汰或到期都回到完整核对，
#   每行至少每小时完整复核一次。缓存只记“已核且一致”，不确认、不唤醒、不授结算或owner权限；进程重启即清空。
#   B5B：指纹在完整核对之前取；核对期间有并发写入时，核完再取一次，两次一致才缓存，不把旧指纹记成“一致”。
# 函数用途: 按stat指纹节流已确认终态的marker重读，同时保住每小时完整复核。
def _terminal_marker_audit_matches(paths, canonical: Path, now: float) -> bool:
    key, stamps = str(canonical), _terminal_marker_audit_stamps(paths, canonical)
    if stamps is not None:
        with _TERMINAL_MARKER_AUDIT_LOCK:
            cached = _TERMINAL_MARKER_AUDIT_CACHE.get(key)
        if cached is not None and cached[0] == stamps and now < cached[1]:
            return True
    valid_until = now + _TERMINAL_PROJECTION_FULL_RESCAN_SECONDS
    if not _terminal_projection_marker_matches(paths, canonical):
        parked_until = _terminal_projection_parked_until(paths, canonical, now=now)
        if parked_until is None:
            with _TERMINAL_MARKER_AUDIT_LOCK:
                _TERMINAL_MARKER_AUDIT_CACHE.pop(key, None)
            return False
        valid_until = min(valid_until, parked_until)
    if stamps is not None and _terminal_marker_audit_stamps(paths, canonical) != stamps:
        with _TERMINAL_MARKER_AUDIT_LOCK:
            _TERMINAL_MARKER_AUDIT_CACHE.pop(key, None)
        return True
    if stamps is not None:
        with _TERMINAL_MARKER_AUDIT_LOCK:
            if key not in _TERMINAL_MARKER_AUDIT_CACHE and len(_TERMINAL_MARKER_AUDIT_CACHE) >= _TERMINAL_MARKER_AUDIT_CACHE_MAX_COUNT:
                _TERMINAL_MARKER_AUDIT_CACHE.pop(next(iter(_TERMINAL_MARKER_AUDIT_CACHE)), None)
            _TERMINAL_MARKER_AUDIT_CACHE[key] = (stamps, valid_until)
    return True


def _refresh_terminal_discovery(paths: GatewayPaths, index: RecoveryPendingIndex, *, force: bool) -> bool:
    """推进一页目录发现和已知投影复核。到期时原索引保留待核责任。"""
    try:
        check_io_deadline(index.deadline)
        audited = index.refresh("terminal", paths.terminal, force=force)
        now = time.time()
        for key, version in index.terminal_held_review:
            check_io_deadline(index.deadline)
            try:
                if _terminal_projection_marker_matches(paths, paths.terminal / f"{key}.json"):
                    # 迟到的完整证明只唤醒原版本。后续仍须在原路径锁内按原规则确认。
                    index.wake("terminal", key, version)
            except _TerminalStampUnavailable:
                continue
        with _TERMINAL_MARKER_AUDIT_LOCK:
            parked = _TERMINAL_PARKED_UNTIL.get(paths.terminal, {})
            due = {key for key, until in parked.items() if until <= now}
        if due:
            # 停放到期的行并入本页按键复核；索引里已没有的行直接出账。
            rows = index.versions("terminal", due)
            seen = {row[0] for row in audited}
            audited = (*audited, *(row for row in rows if row[0] not in seen))
            _forget_due_parked(parked, due.difference(row[0] for row in rows), now)
        for key, version, pending in audited:
            check_io_deadline(index.deadline)
            if pending in (0, KEPT_CLOSEOUT_PARKED_STATUS):
                try:
                    current = _terminal_marker_audit_matches(paths, paths.terminal / f"{key}.json", now)
                except _TerminalStampUnavailable:
                    current = False
                if not current:
                    index.wake("terminal", key, version)
            if key in due:
                _forget_due_parked(parked, (key,), now)
        # 已提交的发现页及本页审计不能因下一步领取预算耗尽而撤销。后续读另行核时。
    except (BlockingIOError, ProjectionReadUnavailableError) as exc:
        if index.deadline is None or not _retryable_recovery_io(exc):
            raise
        return False
    with _TERMINAL_MARKER_AUDIT_LOCK:
        _TERMINAL_AUDIT_AFTER[paths.terminal] = now + _CAPABILITY_CLOSEOUT_RETRY_BASE_SECONDS
        if len(_TERMINAL_AUDIT_AFTER) > _TERMINAL_CANDIDATES_CACHE_MAX_COUNT:
            _TERMINAL_AUDIT_AFTER.pop(next(iter(_TERMINAL_AUDIT_AFTER)))
    return True


def _recorded_terminal_page(index, directory, *, after, limit, force):
    with _TERMINAL_MARKER_AUDIT_LOCK:
        audit_after = min(_TERMINAL_AUDIT_AFTER.get(directory, 0),
                          min(_TERMINAL_PARKED_UNTIL.get(directory, {}).values(), default=math.inf))
    try:
        return index.maintenance_page("terminal", directory, after=after, limit=limit,
                                      audit_due=force or time.time() >= audit_after)
    except ProjectionReadUnavailableError as exc:
        # 冷启动仍走原刷新初始化/修复，已存在的索引不必先做这一步。
        if exc.reason not in {"projection_file_missing", "projection_permission_repair_required", "schema_unavailable"}:
            raise
        return (), None


def _cache_terminal_candidates(
    terminal_dir: Path, directory_stamp: tuple[int, int] | None, candidates: tuple[Path, ...],
) -> None:
    if directory_stamp is None:
        _TERMINAL_CANDIDATES_CACHE.pop(terminal_dir, None)
        return
    if len(_TERMINAL_CANDIDATES_CACHE) >= _TERMINAL_CANDIDATES_CACHE_MAX_COUNT and terminal_dir not in _TERMINAL_CANDIDATES_CACHE:
        _TERMINAL_CANDIDATES_CACHE.pop(next(iter(_TERMINAL_CANDIDATES_CACHE)), None)
    _TERMINAL_CANDIDATES_CACHE[terminal_dir] = (directory_stamp, candidates, tuple(item.name for item in candidates))


# LLM: marker核验与确认均在原canonical路径锁内；writer先拿同一锁再登记，不能确认尚未发布的新写前责任。
#   S5-1c：确认口径为 _terminal_projection_settled（严格一致，或能力收口停放中）；停放行到期由已知键审计重新唤醒。
# 函数用途: 只确认领取的确切终态版本，缺失松散文件仅去掉调度引用，不碰封存历史。
def _ack_kept_terminal_marker(index, key, version):
    canonical = index.root / "requests" / "terminal" / key
    with kept_files.transaction(index.root, scope="gateway", durable=False,
                                wait_ms=index._kept_wait_ms()) as db:
        row = db.execute("SELECT body FROM kept_files WHERE family='gateway_terminal_complete' AND key=?",
                         (key,)).fetchone()
        if row is None:
            return False
        try:
            marker = json.loads(row[0])
        except (ValueError, UnicodeDecodeError):  # keep: unreadable proof leaves this canonical generation pending
            return False
        if not _kept_terminal_marker_current(db, key, marker):
            return False
        until = _capability_closeout_parked_until(marker)
        if marker["capability_closeout_pending"] and until is None:
            return False
        changed = db.execute("""UPDATE kept_files SET pending=? WHERE family='gateway_request_terminal'
                                AND key=? AND revision=?""", (KEPT_CLOSEOUT_PARKED_STATUS if until is not None else 0,
                                                             key, version)).rowcount == 1
        if changed and until is not None:
            kept_files.after_commit(index.root, lambda: _note_terminal_parked(canonical, until))
        return changed


def _ack_terminal_projection(paths: GatewayPaths, canonical: Path, index: RecoveryPendingIndex, version: int) -> bool:
    try:
        check_io_deadline(index.deadline)
        if (projection_file_stamp(canonical) == "missing"
                and index.forget_unpublished_terminal(canonical.stem, version)):
            return True
        with locked_json_path(canonical, blocking=index.blocking):
            check_io_deadline(index.deadline)
            stamp = projection_file_stamp(canonical)
            if stamp == "missing":
                index.forget("terminal", canonical.stem, version)
                return True
            if stamp == "invalid":
                return False
            if kept_files.active_ref(canonical) is None and not _terminal_projection_settled(paths, canonical):
                return False
            return index.acknowledge("terminal", canonical.stem, version, stamp)
    except _TerminalStampUnavailable:
        return False
    except (BlockingIOError, ProjectionReadUnavailableError) as exc:
        if index.blocking or not _retryable_recovery_io(exc):
            raise
        return False


class _OldTerminalProjectionUnproven(RuntimeError):
    """超过补交窗口的旧投影缺少完整结算证明，不判定原件损坏。"""


def _confirm_imported_terminal_marker(paths, canonical, index, version):
    """旧盘只有三份文件的戳。原文和完整凭据都吻合时，只给凭据补上入库代次。"""
    from ..contracts.optimization_contracts import require_schema_generation
    from .response_renderer import project_gateway_terminal_display

    key = canonical.name
    items = [(family, key) for family in (
        "gateway_request_terminal", "gateway_request_done", "gateway_request_failed",
        "gateway_response", "gateway_terminal_complete",
    )]
    rows = kept_files.read_batch(paths.root, items)
    terminal, done, failed, response, complete = items
    if (terminal not in rows or rows[terminal][2] != version or response not in rows or complete not in rows
            or (done in rows) == (failed in rows)):
        return False
    shown = done if done in rows else failed
    try:
        record, display, answer, marker = (json.loads(rows[item][0]) for item in (terminal, shown, response, complete))
    except ValueError:  # keep: 旧凭据不全仍按原路径隔离，不从残片重造
        return False
    for value in (record, display, answer, marker):
        if not isinstance(value, dict):
            return False
        require_schema_generation(value)
    if ("kept_revisions" in marker or marker.get("capability_closeout_pending") is not False
            or record.get("id") != canonical.stem or answer.get("id") != canonical.stem
            or gateway_terminal_projection_folder(paths, answer).name != marker.get("projection_folder")
            or not _same_gateway_terminal_outcome(record, display, paths=paths)
            or project_gateway_terminal_display(record) != display
            or not _same_terminal_response(None, canonical.stem, record.get("terminal_response"), answer)
            or _capability_closeout_pending(record)):
        return False
    _validated_capability_closeout(record, owner_id=record.get("owner_id"), paths=paths)
    marker["kept_revisions"] = {
        "canonical_stamp": version, "projection_stamp": rows[shown][2], "response_stamp": rows[response][2],
    }
    with kept_files.transaction(paths.root, wait_ms=index._kept_wait_ms()) as db:
        if kept_files.revisions(paths.root, items) != {item: row[2] for item, row in rows.items()}:
            raise BlockingIOError("核对旧终态时记录已变更，留待下轮核对")
        if not _kept_terminal_marker_current(db, key, marker):
            return False
        kept_files.write(_terminal_projection_marker_path(paths, canonical.stem),
                         json.dumps(marker, ensure_ascii=False, sort_keys=True).encode())
    return True


def _check_old_terminal_evidence(paths, canonical, stamp, payload, now, *, cold_unavailable=False):
    # 只在原件和已知完成时间都足够旧时停放。重新发布、锁忙或根本不能核对原件版本时仍留原票。
    cutoff = now - _TERMINAL_UNPROVEN_AGE_SECONDS
    ended = payload.get("completed_at")
    if stamp in {"missing", "invalid"} or (type(ended) in (int, float) and ended >= cutoff):
        return
    if gateway_record_mtime(canonical) >= cutoff:
        return
    # 完成三件一致但能力收口刚到期的行仍沿原路径找原 owner，不能仅凭年龄吞掉这一轮。
    if not cold_unavailable:
        try:
            if _terminal_projection_current_marker(paths, canonical) is not None:
                return
        except _TerminalStampUnavailable:
            pass
    raise _OldTerminalProjectionUnproven(
        "GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN: 超过七天的原终态缺少一致的完成凭据；"
        "未重建或重投，保留原件，等待同键更新或每小时复查完成标记。"
    )


def _recovery_retry_delay(attempt: int) -> float:
    # 上限 4 秒，单条长期阻塞不必等待周期全扫，也不在每一拍重复触碰。
    return 0.25 * 2 ** min(attempt - 1, 4)


def _terminal_retry_due(canonical: Path, version: int) -> bool:
    with _TERMINAL_RETRY_GATE:
        entry = _TERMINAL_RETRY.get(canonical)
        return entry is None or entry[0] != version or entry[2] <= time.monotonic()


def _defer_terminal_projection(canonical: Path, version: int) -> None:
    with _TERMINAL_RETRY_GATE:
        entry = _TERMINAL_RETRY.get(canonical)
        attempt = min(entry[1] + 1, 5) if entry is not None and entry[0] == version else 1
        _TERMINAL_RETRY[canonical] = (version, attempt, time.monotonic() + _recovery_retry_delay(attempt))
        _TERMINAL_RETRY.move_to_end(canonical)
        if len(_TERMINAL_RETRY) > _TERMINAL_RETRY_CACHE_MAX_COUNT:
            _TERMINAL_RETRY.popitem(last=False)


# 函数用途: 本页仍在重试退避中的版本里最早的到期时刻（单调钟）；O(本页)，没有则为 None。
def _terminal_retry_due_at(selected) -> float | None:
    with _TERMINAL_RETRY_GATE:
        due = [entry[2] for canonical, version in selected
               if (entry := _TERMINAL_RETRY.get(canonical)) is not None and entry[0] == version]
    return min(due, default=None)


def _clear_terminal_retry(canonical: Path, version: int) -> None:
    with _TERMINAL_RETRY_GATE:
        entry = _TERMINAL_RETRY.get(canonical)
        if entry is not None and entry[0] == version:
            del _TERMINAL_RETRY[canonical]
        guidance = _TERMINAL_GUIDANCE_PROGRESS.get(canonical)
        if guidance is not None and guidance[0] == version:
            del _TERMINAL_GUIDANCE_PROGRESS[canonical]


def _retryable_recovery_io(error: BaseException) -> bool:
    return _transient_read_failure(error)


# 只从待核索引按调用方持久游标领取有界页，逐条核验原终态及结算。
#   full_scan只开始有界再审计，不同步全目录枚举；并发提交以写前版本CAS留到下一拍，坏行不会挡住后页。
#   S5-1c：返回值不变（重结算条数, 错误）；page_report（可选）回填本拍领取的待核页条数 selected，含只需确认的行，
#   车道据此判断“还有积压”。停放中的能力收口行按停放口径直接确认；游标未变化不重写。
# 函数用途: 分页修复原终态投影并确认本拍版本，不把检索索引变成业务权威。
def repair_gateway_terminal_projections(
    paths: GatewayPaths,
    *,
    agent: SimpleAgent | None,
    limit: int = 16,
    full_scan: bool = False,
    page_report: dict | None = None,
    slice_ms: int | None = None,
    deadline: float | None = None,
) -> tuple[int, list[dict]]:
    if slice_ms is not None:
        local_deadline = time.monotonic() + slice_ms / 1000
        deadline = local_deadline if deadline is None else min(deadline, local_deadline)
    scope = nullcontext() if deadline is None else gateway_request_deadline_scope(
        0, enqueued_at=deadline, cleanup=True,
    )
    with scope:
        return _repair_gateway_terminal_projection_page(
            paths, agent=agent, limit=limit, full_scan=full_scan, page_report=page_report, deadline=deadline,
        )


def _repair_gateway_terminal_projection_page(
    paths: GatewayPaths, *, agent: SimpleAgent | None, limit: int, full_scan: bool,
    page_report: dict | None, deadline: float | None,
) -> tuple[int, list[dict]]:
    index = RecoveryPendingIndex(paths.root, blocking=deadline is None, deadline=deadline)
    projected = 0
    errors: list[dict] = []
    cursor_path = paths.root / "projection_state" / "terminal_cursor.json"
    if kept_files.is_enabled(paths.root, scope="gateway"):
        with _TERMINAL_RETRY_GATE:
            cursor = dict(_KEPT_TERMINAL_CURSORS.get(cursor_path, {}))
    else:
        try:
            cursor_report = read_json_file_report(
                cursor_path,
                context="gateway.recovery.terminal_projector.cursor", blocking=index.blocking,
            )
        except BlockingIOError:
            if deadline is None:
                raise
            return _terminal_page_deferred(page_report, deadline, contended=True)
        if cursor_report.lock_busy and deadline is not None:
            return _terminal_page_deferred(page_report, deadline, contended=True)
        cursor = cursor_report.payload if cursor_report.load_error is None else None
        cursor = cursor if isinstance(cursor, dict) else {}
    persisted_name = str(cursor.get("last_name") or "")
    cursor_generation = persisted_name, cursor.get("updated_at")
    with _TERMINAL_RETRY_GATE:
        visit = _TERMINAL_VISIT_PROGRESS.get(cursor_path)
        previous = visit[1] if visit is not None and visit[0] == cursor_generation else persisted_name
    directory_stamp = _terminal_directory_stamp(paths.terminal)
    now_epoch = time.time()
    try:
        last_full_scan_at = float(cursor.get("full_scan_at") or 0.0)
    except (TypeError, ValueError):
        last_full_scan_at = 0.0
    if not math.isfinite(last_full_scan_at):
        last_full_scan_at = 0.0
    full_due = full_scan or now_epoch - last_full_scan_at >= _TERMINAL_PROJECTION_FULL_RESCAN_SECONDS
    after = Path(previous).stem if previous else ""
    page_limit = max(1, int(limit or 1))
    discovery_pending = True
    prefetched_work_state = None
    with segment_stage("candidates"):
        try:
            # 限时车道先处理已登记版本；无待核项时，保留发现后同拍处理的路径。
            pending, idle_count = (), None
            if deadline is not None:
                pending, idle_count = _recorded_terminal_page(
                    index, paths.terminal, after=after, limit=page_limit, force=full_due,
                )
            if idle_count is not None:
                discovery_pending = False
            elif not pending:
                discovery_pending = not _refresh_terminal_discovery(paths, index, force=full_due)
                if discovery_pending:
                    return _terminal_page_deferred(page_report, deadline, advanced=index.discovery_advanced)
                check_io_deadline(deadline)
                pending, prefetched_work_state = index.page_with_terminal_work_state(after=after, limit=page_limit)
        except (BlockingIOError, ProjectionReadUnavailableError) as exc:
            if deadline is None or not _retryable_recovery_io(exc) or time.monotonic() < deadline:
                raise
            return _terminal_page_deferred(page_report, deadline, advanced=index.discovery_advanced,
                                           discovery_pending=discovery_pending)
    selected = tuple((paths.terminal / f"{key}.json", version) for key, version in pending)
    _cache_terminal_candidates(paths.terminal, directory_stamp, tuple(path for path, _version in selected))
    settlement_pending = False
    progressed = False
    last_name = previous if selected or cursor.get("caught_up") is True else ""
    budget_exhausted = False
    for canonical, version in selected:
        if deadline is not None and time.monotonic() >= deadline:
            budget_exhausted = True
            break
        # 访问位置只决定下一拍从哪里看；精确版本一直待核，直至原确认 CAS 成功。
        last_name = canonical.name
        if deadline is not None and not _terminal_retry_due(canonical, version):
            settlement_pending = True
            continue
        observed_stamp = None
        try:
            with segment_stage("read"):
                observed_stamp = projection_file_stamp(canonical)
                try:
                    marker_matches = observed_stamp != "missing" and _terminal_projection_settled(paths, canonical)
                    if (not marker_matches and observed_stamp not in {"missing", "invalid"}
                            and kept_files.active_ref(canonical) is not None
                            and gateway_record_mtime(canonical) < now_epoch - _TERMINAL_UNPROVEN_AGE_SECONDS):
                        marker_matches = _confirm_imported_terminal_marker(paths, canonical, index, version)
                except _TerminalStampUnavailable:
                    # 冷段失证不能补写热副本。仅对稳定旧版作调度停放，不标坏、不结清。
                    report = read_json_snapshot(canonical, context="gateway.recovery.terminal_projector.read",
                                                deadline=deadline)
                    if not (report.lock_busy or report.transient):
                        _check_old_terminal_evidence(paths, canonical, observed_stamp, report.payload, now_epoch,
                                                     cold_unavailable=True)
                    raise
            if observed_stamp == "missing" or marker_matches:
                with segment_stage("ack"):
                    if _ack_terminal_projection(paths, canonical, index, version):
                        progressed |= observed_stamp != "missing"
                        _clear_terminal_retry(canonical, version)
                    else:
                        _defer_terminal_projection(canonical, version)
                        settlement_pending = True
                continue
            with segment_stage("read"):
                report = read_json_snapshot(
                    canonical, context="gateway.recovery.terminal_projector.read",
                    deadline=deadline,
                )
            if report.load_error is not None:
                if deadline is not None and (report.lock_busy or report.transient):
                    _defer_terminal_projection(canonical, version)
                    settlement_pending = True
                    continue
                if report.load_error.get("error_type") not in {"JSONDecodeError", "ValueError", "UnicodeDecodeError"}:
                    if not (report.lock_busy or report.transient):
                        _check_old_terminal_evidence(paths, canonical, observed_stamp, report.payload, now_epoch)
                    errors.append(dict(report.load_error, path=str(canonical)))
                    _defer_terminal_projection(canonical, version)
                    settlement_pending = True
                    continue
                raise _TerminalAuthorityCorruption(
                    f"canonical gateway terminal archive is invalid: {canonical.stem}"
                )
            if report.payload.get("id") != canonical.stem:
                raise _TerminalAuthorityCorruption(
                    f"canonical gateway terminal archive identity is invalid: {canonical.stem}"
                )
            _check_old_terminal_evidence(paths, canonical, observed_stamp, report.payload, now_epoch)
            context = _RecoveryContext(time.time(), 1, 1, False, agent, None, wait_for_terminal_turn=deadline is None,
                                       projection_version=version if deadline is not None else None)
            with segment_stage("settle"):
                check_io_deadline(deadline)
                outcome = _recover_and_release_actor(
                    paths, canonical, report.payload, context, _settle_committed_terminal,
                    operation_scope=(gateway_terminal_cleanup_scope if deadline is None
                                     else lambda: gateway_terminal_cleanup_scope(deadline=deadline)),
                )
                if outcome == "":
                    _defer_terminal_projection(canonical, version)
                    settlement_pending = True
                    continue
        except _TerminalStampUnavailable:
            # 仍在补交窗口的冷件指纹未核实：继续待核，不生成会遮蔽该错误的热副本。
            _defer_terminal_projection(canonical, version)
            settlement_pending = True
            continue
        except Exception as exc:
            if deadline is not None and _retryable_recovery_io(exc):
                _defer_terminal_projection(canonical, version)
                settlement_pending = True
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                    break
                continue
            failure = runtime_error_report(
                exc,
                context="gateway.recovery.terminal_projector",
            )
            failure["path"] = str(canonical)
            if isinstance(exc, _TerminalAuthorityCorruption):
                failure.update(
                    error_code="GATEWAY_TERMINAL_AUTHORITY_CORRUPT",
                    phase="terminal_projection_validation",
                    reason=str(exc),
                    effect_outcome="not_started",
                    next_action="核对原终态文件、同代请求与能力证明。纠正原文件后由维护复查，勿再次执行原请求。",
                )
            if isinstance(exc, _OldTerminalProjectionUnproven):
                failure.update(
                    error_code="GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN",
                    phase="terminal_projection_validation", reason=str(exc), effect_outcome="not_started",
                    next_action="原终态同键更新后自动重新核验；迟到的完成凭据按小时复核，无需重发原请求。",
                )
            if isinstance(exc, (_TerminalAuthorityCorruption, StandaloneSourceUnproven, _OldTerminalProjectionUnproven)):
                try:
                    check_io_deadline(deadline)
                    with locked_json_path(canonical, blocking=False):
                        if observed_stamp is not None and projection_file_stamp(canonical) == observed_stamp:
                            failure["quarantined"] = index.quarantine(
                                "terminal", canonical.stem, version, observed_stamp,
                            )
                except BlockingIOError:
                    failure["quarantined"] = False
            if failure.get("quarantined"):
                operation = ("hold_old_terminal_projection" if isinstance(exc, _OldTerminalProjectionUnproven)
                             else "quarantine_gateway_terminal_authority")
                _report_gateway_side_effect_error(operation, canonical.stem, exc)
                _clear_terminal_retry(canonical, version)
                progressed = True
            else:
                # 暂缺的目标、争用和版本交接仍留在原队列，不因一次失败隔离新请求。
                _defer_terminal_projection(canonical, version)
                settlement_pending = True
            errors.append(failure)
            continue
        projected += 1
        with segment_stage("ack"):
            acknowledged = _ack_terminal_projection(paths, canonical, index, version)
        if acknowledged:
            progressed = True
            _clear_terminal_retry(canonical, version)
        else:
            _defer_terminal_projection(canonical, version)
            settlement_pending = True
    if discovery_pending:
        with segment_stage("candidates"):
            discovery_pending = not _refresh_terminal_discovery(paths, index, force=full_due)
        budget_exhausted = budget_exhausted or (deadline is not None and time.monotonic() >= deadline)
    runnable_pending = True
    contended = False
    quarantined = cursor.get("quarantined", 0)
    quarantined = quarantined if type(quarantined) is int and quarantined >= 0 else 0
    with segment_stage("cursor"), terminal_cursor_steps() as step:
        try:
            check_io_deadline(deadline)
            if idle_count is not None:
                drained, quarantined = True, idle_count
            elif not selected and prefetched_work_state is not None:
                drained, quarantined = prefetched_work_state
            else:
                step("state")
                try:
                    drained, quarantined = index.terminal_work_state()
                finally:
                    step("prepare")
            runnable_pending = (discovery_pending or not drained or settlement_pending
                                or any(not error.get("quarantined") for error in errors))
        except (BlockingIOError, ProjectionReadUnavailableError) as exc:
            if deadline is None or not _retryable_recovery_io(exc):
                raise
            budget_exhausted = budget_exhausted or time.monotonic() >= deadline
        caught_up = False
        if not runnable_pending:
            step("restat")
            caught_up = directory_stamp == _terminal_directory_stamp(paths.terminal)
            step("prepare")
        state = _TerminalProjectionCursor(
            last_name=last_name,
            directory_stamp=directory_stamp,
            full_scan_at=now_epoch if full_due and not discovery_pending else last_full_scan_at,
            caught_up=caught_up,
            settlement_pending=runnable_pending,
            quarantined=quarantined,
        )
        if not _terminal_projection_cursor_unchanged(cursor, state):
            # 没有结算或停放的轮转只记内存。未追平时目录侧车变化也不是进展；追平和债务变更立即存。
            updated_at = cursor.get("updated_at")
            rotation = {**cursor, "last_name": last_name}
            if not state.caught_up:
                rotation["directory_stamp"] = list(directory_stamp) if directory_stamp is not None else None
            coalesce = (not progressed and not (projected and budget_exhausted)
                        and type(updated_at) is float
                        and 0 <= now_epoch - updated_at < _TERMINAL_VISIT_CHECKPOINT_SECONDS
                        and _terminal_projection_cursor_unchanged(rotation, state))
            contended = not coalesce and _checkpoint_terminal_visit(cursor_path, state, deadline, step)
            budget_exhausted = budget_exhausted or contended
            step("retry")
            with _TERMINAL_RETRY_GATE:
                if coalesce or contended:
                    _TERMINAL_VISIT_PROGRESS[cursor_path] = (cursor_generation, last_name)
                    _TERMINAL_VISIT_PROGRESS.move_to_end(cursor_path)
                    if len(_TERMINAL_VISIT_PROGRESS) > _TERMINAL_CANDIDATES_CACHE_MAX_COUNT:
                        _TERMINAL_VISIT_PROGRESS.popitem(last=False)
                else:
                    _TERMINAL_VISIT_PROGRESS.pop(cursor_path, None)
        elif visit is not None:
            # 回绕至磁盘位置：不保留上一片的内存位置，也不撤销另一片新发布的进展。
            step("retry")
            with _TERMINAL_RETRY_GATE:
                if _TERMINAL_VISIT_PROGRESS.get(cursor_path) is visit:
                    _TERMINAL_VISIT_PROGRESS.pop(cursor_path, None)
    if page_report is not None:
        page_report["selected"] = len(selected)
        page_report["scan_pending"] = runnable_pending or budget_exhausted
        page_report["discovery_pending"] = discovery_pending
        # 推进了发现游标（真进展）或游标锁忙未存档（争用）都不是“仅超时”的空拍。
        page_report["discovery_advanced"] = index.discovery_advanced
        page_report["cursor_contended"] = contended
        # 待结算行的最早重试到期；车道空载时不早于它醒来。
        page_report["retry_due_at"] = _terminal_retry_due_at(selected) if settlement_pending else None
        if budget_exhausted:
            page_report["budget_exhausted"] = True
    return projected, errors


def _terminal_page_deferred(page_report, deadline: float | None, *, contended: bool = False,
                            advanced: bool = False, discovery_pending: bool = True) -> tuple[int, list[dict]]:
    if page_report is not None:
        page_report.update(selected=0, scan_pending=True, discovery_pending=discovery_pending,
                           cursor_contended=contended, discovery_advanced=advanced)
        if deadline is not None and time.monotonic() >= deadline:
            page_report["budget_exhausted"] = True
    return 0, []


def _checkpoint_terminal_visit(
    cursor_path: Path, state: _TerminalProjectionCursor, deadline: float | None, step: Callable[[str], None],
) -> bool:
    if deadline is None:
        _write_terminal_projection_cursor(cursor_path, state, step=step)
        return False
    try:
        with gateway_request_deadline_scope(_TERMINAL_RECOVERY_FINAL_IO_SECONDS, cleanup=True):
            _write_terminal_projection_cursor(cursor_path, state, blocking=False, step=step)
    except BlockingIOError:
        return True
    return False


# LLM: All normal and recovery terminal paths use the same typed outcome-to-projection rule. A
# response cannot land in done merely because a projection file happened to exist first.
# 函数用途: 根据原终态答复选择展示目录，前台结束但后台待办沿非失败目录。
def gateway_terminal_projection_folder(paths: GatewayPaths, response: dict) -> Path:
    return paths.done if response.get("status") == "work_pending" or bool(response.get("ok")) else paths.failed


def _processing_request_stale(
    payload: dict,
    request_path: Path,
    context: _RecoveryContext,
    *,
    verify_now: bool = False,
) -> bool:
    return _processing_lease_liveness(payload, request_path, context, verify_now=verify_now) is False


def _processing_lease_liveness(
    payload: dict, request_path: Path, context: _RecoveryContext, *, verify_now: bool = False,
) -> bool | None:
    from .lease_service import _gateway_root_for_processing_path, is_heartbeat_alive_for_request

    request_id = request_path.stem
    effective_timeout = context.lease_stale_seconds if context.lease_stale_seconds is not None else context.timeout_seconds
    from .daemon_metadata import process_identity_is_live

    attempt_id = payload.get("execution_attempt_id")
    epoch = payload.get("lease_epoch")
    owner = payload.get("lease_owner")
    exact_attempt = (
        isinstance(attempt_id, str) and bool(attempt_id.strip())
        and isinstance(owner, str) and bool(owner.strip())
        and type(epoch) is int and epoch > 0
    )
    process_identity = payload.get("lease_process_identity")
    if "lease_process" in payload:
        from .process_lease import process_lease_liveness

        live = process_lease_liveness(
            gateway_paths_from_root(_gateway_root_for_processing_path(request_path)), payload["lease_process"],
            process_identity, now=time.time() if verify_now else context.now, startup=context.startup,
            observations=None if verify_now else context.process_lease_observations,
        )
        return None if live is True and not exact_attempt else live
    process_live = process_identity_is_live(process_identity)
    if context.startup and process_live is True:
        return True if exact_attempt else None
    if context.startup and process_live is False:
        return False
    if context.startup and not isinstance(process_identity, dict):
        return False
    lease_at = gateway_processing_lease_at(payload, request_path)
    if not lease_at:
        return False
    if context.now - lease_at >= effective_timeout:
        alive = is_heartbeat_alive_for_request(
            request_id, execution_attempt_id=str(attempt_id or "").strip(), lease_epoch=_gateway_lease_epoch(payload),
        )
        return (True if exact_attempt else None) if alive else False
    if exact_attempt and any(
        type(stamp) in (float, int) and context.now - effective_timeout < stamp <= context.now
        for stamp in (payload.get("lease_heartbeat_at"), payload.get("lease_started_at"))
    ):
        return True
    return None


# LLM: Recovery decisions made before T are only hints. The winner must re-read the hot record
# under T and compare the immutable attempt, epoch, and last observed heartbeat before mutation.
# 函数用途: 在回合锁内确认过期快照仍指向同一个未恢复执行，避免误收口新 worker。
def _fresh_matching_stale_payload(
    request_path: Path,
    snapshot: dict,
    context: _RecoveryContext,
) -> dict | None:
    report = read_json_file_report(
        request_path,
        context="gateway.recovery.processing.recheck",
        blocking=context.wait_for_terminal_turn,
    )
    if report.lock_busy and not context.wait_for_terminal_turn:
        raise BlockingIOError("gateway processing record is busy during recovery")
    if report.load_error is not None:
        raise DataCorruptionError(
            f"gateway processing request became unreadable: {request_path.stem}"
        )
    fresh = report.payload
    if (
        not fresh
        or str(fresh.get("id") or "").strip() != request_path.stem
        or str(snapshot.get("id") or "").strip() != request_path.stem
    ):
        return None
    require_standalone_request(fresh)
    expected_attempt = str(snapshot.get("execution_attempt_id") or "").strip()
    if expected_attempt and str(fresh.get("execution_attempt_id") or "").strip() != expected_attempt:
        return None
    expected_epoch = _gateway_lease_epoch(snapshot)
    if expected_epoch and _gateway_lease_epoch(fresh) != expected_epoch:
        return None
    if "lease_process" in fresh or "lease_process" in snapshot:
        if any(fresh.get(key) != snapshot.get(key) for key in ("lease_process", "lease_owner", "lease_process_identity")):
            return None
        if not expected_attempt or not expected_epoch or not snapshot.get("lease_owner"):
            return None
    if _gateway_lease_heartbeat(snapshot) != _gateway_lease_heartbeat(fresh):
        return None
    if str(fresh.get("status") or "") != "processing":
        return None
    return fresh if _processing_request_stale(fresh, request_path, context, verify_now=True) else None


# LLM: Lease epoch is the monotonic half of the execution fence and malformed persisted values
# must not accidentally match a live attempt.
# 函数用途: 从请求记录读取非负租约代次，坏值统一视为零。
def _gateway_lease_epoch(payload: dict) -> int:
    try:
        return max(0, int(payload.get("lease_epoch") or 0))
    except (TypeError, ValueError):
        return 0


# LLM: Recovery compares the exact heartbeat value it used for the stale decision. A concurrent
# heartbeat changes this value before the recovery winner may mutate the file.
# 函数用途: 读取用于过期裁决的心跳时间，坏值统一视为零。
def _gateway_lease_heartbeat(payload: dict) -> float:
    try:
        return float(payload.get("lease_heartbeat_at") or 0)
    except (TypeError, ValueError):
        return 0.0


# LLM: This is only an exhausted processing-lease failure budget, never startup recovery.
# The terminal response records failures separately from dispatch attempts; exact lease CAS
# remains the authority before any archive or visible response is written.
# 函数用途: 真正卡死次数用尽时提交失败及准确诊断，不把进程恢复代次说成任务超时次数。
def _fail_stale_processing(context: dict) -> str:
    failure_context = {
        "request_path": context["request_path"],
        "payload": context["payload"],
        "status": "failed",
        "error_code": "GATEWAY_PROCESSING_TIMEOUT",
        "error": (
            f"gateway processing lease expired; threshold={context['timeout_seconds']}s; "
            f"failures={context['processing_failure_count']}; attempts={context['attempts']}"
        ),
        "event_type": "gateway_request_processing_failed",
        "agent": context["agent"],
    }
    response = _build_gateway_failure_response(failure_context)
    response["processing_failure_count"] = context["processing_failure_count"]
    return _commit_stale_processing_failure(context, failure_context, response)


# LLM: 续跑次数用完（3a 10-02 定）：按 TURN_RESUME_LIMIT_EXCEEDED 收成 failed，走与卡死超时同一条带 CAS 的终态提交。
#   error 与 user_error 都放 turn_resume_notice 表里同一句话：TUI 显示 user_error，IM 公开结果显示 user_error、
#   管理员完整结果显示 error，三处一致；续跑次数和上限另放结构化字段，供诊断读取。
# 函数用途: 一个回合被非计划重启打断太多次时停止自动续跑，告诉用户发“继续”接着做。
def _fail_resume_limit_processing(context: dict) -> str:
    failure_context = {
        "request_path": context["request_path"],
        "payload": context["payload"],
        "status": "failed",
        "error_code": TURN_RESUME_LIMIT_ERROR_CODE,
        "error": TURN_RESUME_LIMIT_NOTICE,
        "event_type": "gateway_request_processing_failed",
        "agent": context["agent"],
    }
    response = _build_gateway_failure_response(failure_context)
    response.update({
        "user_error": TURN_RESUME_LIMIT_NOTICE,
        "unplanned_resume_count": context["unplanned_resume_count"],
        "max_unplanned_resume_count": MAX_UNPLANNED_RESUME_COUNT,
    })
    return _commit_stale_processing_failure(context, failure_context, response)


# LLM: 过期请求收成失败的唯一提交口：在回合锁内按原执行编号、租约代次、心跳、状态、阶段和取消标记做 CAS，
#   terminalize 同时释放执行车道、收口插话；归档成功后才写 response、history 和 request_aborted 流事件。
#   归档 I/O 失败只记副作用错误，启动扫描遇暂忙即重试，其余登记延期收尾，都不重跑模型。
# 函数用途: 把已经构造好的失败答复按精确执行身份提交成终态并对外发布。
def _commit_stale_processing_failure(
    context: dict, failure_context: dict, response: dict, *, wait_for_turn: bool = True,
    model_wait_source: dict | None = None,
) -> str:
    paths = context["paths"]
    request_path = context["request_path"]
    request_id = request_path.stem
    # 已核实原模型等待进程退出。发现片仍限时，原代提交复用独立收尾期限，且不等待忙锁。
    cleanup = (nullcontext() if wait_for_turn else gateway_terminal_cleanup_scope(deadline=context.get("deadline")))
    with ExitStack() as leases, cleanup:
        conversation_store = _recovery_conversation_store(context.get("agent"), context["payload"], paths, leases)
        try:
            options = {} if model_wait_source is None else {"expected_model_wait_source": model_wait_source}
            terminalize_gateway_request_file(
                paths,
                request_path,
                paths.failed,
                request_id,
                conversation_store=conversation_store,
                terminal_response=response,
                expected_execution_attempt_id=str(context["payload"].get("execution_attempt_id") or "").strip(),
                expected_lease_epoch=_gateway_lease_epoch(context["payload"]),
                expected_lease_heartbeat_at=_gateway_lease_heartbeat(context["payload"]),
                expected_request_status="processing",
                expected_turn_phase=str(context["payload"].get("turn_phase") or "open"),
                expected_cancel_requested=(context["payload"].get("cancel_requested") is True),
                wait_for_turn=wait_for_turn,
                **options,
            )
        except OSError as exc:
            if isinstance(exc, _TerminalConfirmationError) or (
                context.get("startup") and _transient_read_failure(exc)
            ):
                raise
            if model_wait_source is not None and isinstance(exc, InterruptedError):
                # 原回合内已有新领取、取消或真实终态。按下一拍的规范记录决定。
                return ""
            _report_gateway_side_effect_error("archive_gateway_failed_request", request_path.stem, exc)
            # 答复可能已经写进处理中的记录、只差发表：交给延期收尾，不等下一次全量扫描（默认五分钟）。
            return "deferred_terminal_closeout"
        _publish_gateway_failure_response(paths, failure_context, response)
    return "failed"


# LLM: cause 是续跑排序与诊断读取的结构化事实：安全重启接班、普通重启、服务内租约过期三者互斥。
# 函数用途: 给重排的回合标注这次续跑的原因。
def _requeue_cause(context: _RecoveryContext) -> str:
    if context.planned_restart:
        return GATEWAY_SAFE_RESTART_CAUSE
    return "gateway_restart" if context.startup else "processing_lease_expired"


# LLM: Preserve request/run identity and committed effects while replacing only the dead lease.
# Record observed processing failures under the existing turn lock; startup resumes do not
# consume that budget or reset earlier failures. The resume marker carries unplanned_resume_count
# forward (_active_turn_recovery_marker). This does not start/restart the Gateway itself.
# 函数用途: 精确重排原回合；服务重启沿用原任务，卡死单独计数，保留启动退避及旧副作用保护。
def _requeue_stale_processing(paths, request_path, payload, context) -> str:
    try:
        with ExitStack() as leases:
            managed = MANAGED_BUSINESS_INGRESS_KEY in payload
            managed_store = _recovery_conversation_store(context.agent, payload, paths, leases) if managed else None
            with gateway_turn_transition(paths, request_path.stem, blocking=context.wait_for_terminal_turn):
                return _requeue_stale_processing_locked(paths, request_path, payload, context, leases, managed_store)
    except OSError as exc:
        if isinstance(exc, _TerminalConfirmationError) or (context.startup and isinstance(exc, BlockingIOError)):
            raise
        _report_gateway_side_effect_error("requeue_gateway_request", request_path.stem, exc)
        return ""


# 同进程内由 request_execution 传递到重排收尾的有界线路提示表上限（条），避免在重排交接间丢掉退避线路身份。
_PENDING_BACKOFF_ROUTES_LOCK = threading.Lock()
_PENDING_BACKOFF_ROUTES: OrderedDict[tuple[str, str, int], tuple[str, int]] = OrderedDict()


# 函数用途: 暂存一次待重排请求的供应商退避线路及代次，供紧随其后的重排收尾消费，有界 LRU 防止泄漏。
def remember_provider_backoff_route(
    request_id: str,
    execution_attempt_id: str,
    lease_epoch: int,
    backoff_key: str,
    backoff_generation: int = 0,
) -> None:
    if not request_id or not backoff_key:
        return
    key = (str(request_id), str(execution_attempt_id or ""), max(0, int(lease_epoch or 0)))
    gen = backoff_generation if type(backoff_generation) is int and backoff_generation > 0 else 0
    from ..backends.provider_backoff import PROVIDER_BACKOFF_MAX_KEYS_COUNT

    with _PENDING_BACKOFF_ROUTES_LOCK:
        _PENDING_BACKOFF_ROUTES[key] = (str(backoff_key), gen)
        _PENDING_BACKOFF_ROUTES.move_to_end(key)
        while len(_PENDING_BACKOFF_ROUTES) > PROVIDER_BACKOFF_MAX_KEYS_COUNT:
            _PENDING_BACKOFF_ROUTES.popitem(last=False)


# 函数用途: 取出并消费指定执行代次暂存的供应商退避线路提示（无匹配返回空元组）。
def _consume_provider_backoff_route(
    request_id: str,
    execution_attempt_id: str,
    lease_epoch: int,
) -> tuple[str, int]:
    key = (str(request_id), str(execution_attempt_id or ""), max(0, int(lease_epoch or 0)))
    with _PENDING_BACKOFF_ROUTES_LOCK:
        entry = _PENDING_BACKOFF_ROUTES.pop(key, None)
    return entry if entry is not None else ("", 0)


# LLM: 供应商故障自动续跑的输入载体：次数、错误码与调用方会话存储收在一起，保持主函数参数不增长
#   （code-size 参数守卫）；只承载结构化事实，不改任何状态。
# 类用途: 保存一次供应商故障重排要用的结构化输入。
@dataclass(frozen=True)
class ProviderTransientResume:
    resume_count: int
    error_code: str
    conversation_store: object | None = None
    # 2.6：回合为共享退避让出执行槽时登记的最早重排时刻（墙钟）；0 表示只按续跑阶梯退避。
    not_before_at: float = 0.0
    first_failed_at: float = 0.0
    deadline_at: float = 0.0
    expected_execution_attempt_id: str = ""
    expected_lease_epoch: int = 0
    logical_call_id: str = ""
    episode_generation: int = 0
    admission_deferred: bool = False
    backoff_key: str = ""
    backoff_generation: int = 0


# LLM: 供应商临时故障的回合级重排：请求保留同一身份写回 inbox（status=pending、priority=recovery、
#   not_before_at 退避），active_turn_recovery 标记写 cause=provider_transient_resume 与累计次数；
#   与 _requeue_stale_processing 的差别只在触发来源与退避值，共用 turn 锁与死 attempt 的 guidance 释放。
#   重排不重放工具：下一轮从会话里已落盘的完成工具往返继续。写失败返回 False，由调用方照常收失败终态。
# 函数用途: 把因供应商临时故障失败的长回合重排回队列，等待下一轮自动续跑。
def requeue_provider_transient_processing(
    paths: GatewayPaths,
    processing_path: Path,
    request_id: str,
    resume: ProviderTransientResume,
    *,
    config: object | None = None,
) -> bool:
    try:
        with gateway_turn_transition(paths, request_id):
            return _provider_transient_requeue_locked(
                paths, processing_path, request_id, resume, config=config,
            )
    except OSError as exc:
        _report_gateway_side_effect_error("requeue_provider_transient_request", request_id, exc)
        return False


# LLM: turn 锁内的重排动作：读请求、释放死 attempt 的预留、写回 inbox；任何一步失败返回 False，
#   由调用方照常收失败终态，不把请求留在 processing 卡死。读不到合法请求文件时不重排。
# 函数用途: 在回合锁内完成一次供应商故障重排。
def _provider_transient_requeue_locked(
    paths: GatewayPaths,
    processing_path: Path,
    request_id: str,
    resume: ProviderTransientResume,
    *,
    config: object | None = None,
) -> bool:
    report = read_json_file_report(
        processing_path, context="gateway.recovery.provider_transient.read"
    )
    if report.load_error is not None or not isinstance(report.payload, dict):
        return False
    fresh = report.payload
    require_standalone_request(fresh)
    if (processing_path != paths.processing / f"{request_id}.json"
            or not _provider_retry_owns_processing(fresh, request_id, resume)
            or fresh.get("cancel_requested")
            or fresh.get("turn_phase", "open") != "open"):
        return False
    target = paths.inbox / processing_path.name
    if gateway_record_exists(target) or gateway_terminal_exists(paths, processing_path.name):
        return False
    dead_attempt_id = str(fresh.get("execution_attempt_id") or "").strip()
    requeued = _provider_transient_requeued_payload(
        fresh, request_id, dead_attempt_id, resume, config=config,
    )
    deadline_at = requeued["active_turn_recovery"]["provider_retry_deadline_at"]
    if deadline_at and requeued["not_before_at"] >= deadline_at:
        return False
    _release_dead_attempt_guidance(resume.conversation_store, request_id, dead_attempt_id=dead_attempt_id)
    _publish_pending_retry(paths, processing_path, target, requeued)
    backoff_key = str(requeued.get("active_turn_recovery", {}).get("provider_backoff_key") or "")
    if backoff_key or request_id:
        from ..backends.provider_backoff import (
            provider_shared_backoff_open_seconds,
            release_provider_backoff_probe,
        )

        still_open = bool(backoff_key and provider_shared_backoff_open_seconds(backoff_key) > 0.0)
        release_provider_backoff_probe(request_id, key=backoff_key, wake=not still_open)
    if isinstance(fresh.get("conversation_claim"), dict):
        from .request_worker import pin_gateway_conversation

        pin_gateway_conversation(requeued, request_id, thread_id=str(fresh["conversation_claim"].get("thread_id") or ""))
    return True


def _provider_retry_owns_processing(payload: dict, request_id: str, resume: ProviderTransientResume) -> bool:
    outcome = payload.get("execution_outcome")
    return (
        payload.get("id") == request_id
        and payload.get("status") == "processing"
        and (not resume.expected_execution_attempt_id
             or payload.get("execution_attempt_id") == resume.expected_execution_attempt_id)
        and (not resume.expected_lease_epoch or payload.get("lease_epoch") == resume.expected_lease_epoch)
        and (not isinstance(outcome, dict) or outcome.get("status") != "unknown")
    )


# LLM: 跨多次供应商故障重排保留最早一次的时刻，作为回合级重试的统一请求期限起点；坏值按本次时刻重新起算。
# 函数用途: 取本请求首次因供应商故障重排的时刻（墙钟）。
def provider_retry_recovery_times(payload: dict) -> tuple[float, float | None]:
    marker = payload.get("active_turn_recovery")
    if (not isinstance(marker, dict) or marker.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
            or marker.get("request_id") != payload.get("id")):
        return 0.0, None
    first_failed = _valid_provider_retry_time(marker.get("provider_first_failed_at"))
    deadline = marker.get("provider_retry_deadline_at")
    if type(deadline) not in (float, int) or not math.isfinite(deadline) or deadline < 0:
        return first_failed, None
    # 尚未发送的排队请求可只有 due；第一次真实失败才开始计时。
    return first_failed, float(deadline) if first_failed or deadline else None


def provider_retry_episode(payload: dict) -> dict | None:
    marker = payload.get("active_turn_recovery")
    if (not isinstance(marker, dict) or marker.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
            or marker.get("request_id") != payload.get("id")):
        return None
    logical_call_id = marker.get("provider_logical_call_id")
    generation = marker.get("provider_episode_generation")
    if logical_call_id is None and generation is None:
        return None
    if (not isinstance(logical_call_id, str) or not logical_call_id or len(logical_call_id) > 128
            or type(generation) is not int or generation <= 0):
        raise DataCorruptionError("invalid persisted provider retry episode identity")
    first_failed_at, deadline_at = provider_retry_recovery_times(payload)
    return {"logical_call_id": logical_call_id, "episode_generation": generation,
            "first_failed_at": first_failed_at, "deadline_at": deadline_at,
            "resume_count": provider_resume_count(payload)}


def acknowledge_provider_retry_episode(paths, processing_path, request_id, *, execution_attempt_id,
                                       lease_epoch, logical_call_id, episode_generation) -> bool:
    """已落盘的成功只能结束当前执行代次内匹配的供应商失败期。"""
    from .request_binding import GatewayActiveTurnTransition

    if processing_path != paths.processing / f"{request_id}.json":
        return False
    transition = GatewayActiveTurnTransition(processing_path, request_id, execution_attempt_id)
    try:
        with transition.scope("acknowledge") as current:
            episode = provider_retry_episode(current)
            marker = current.get("active_turn_recovery")
            if current.get("lease_epoch") != lease_epoch or not isinstance(marker, dict):
                return False
            if episode is None:
                first_failed, deadline = provider_retry_recovery_times(current)
                if ((logical_call_id, episode_generation) != ("", 0) or marker.get("request_id") != request_id
                        or marker.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
                        or not (first_failed or deadline or provider_resume_count(current))):
                    return False
            elif (episode["logical_call_id"], episode["episode_generation"]) != (logical_call_id, episode_generation):
                return False
            marker = dict(marker)
            for field in ("provider_logical_call_id", "provider_episode_generation",
                          "provider_first_failed_at", "provider_retry_deadline_at", "provider_resume_count",
                          "provider_backoff_key", "provider_backoff_generation", "provider_admission_deferred"):
                marker.pop(field, None)
            write_json_file_atomic(processing_path, dict(current, active_turn_recovery=marker), durability="state")
            return True
    except InterruptedError:
        return False


def _valid_provider_retry_time(value) -> float:
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value > 0 else 0.0


def _clear_processing_lease(payload: dict) -> None:
    # 保留 lease_epoch，下一次领取继续递增代次。
    for key in ("execution_attempt_id", "lease_owner", "lease_started_at",
                "lease_heartbeat_at", "lease_process_identity", "lease_process", "model_wait_closeout"):
        payload.pop(key, None)


def _publish_pending_retry(paths: GatewayPaths, processing_path: Path, target: Path, payload: dict) -> None:
    from .request_worker import mark_pending_retry_wait

    mark_pending_retry_wait(payload, processing_path)
    write_json_file_atomic(processing_path, payload)
    move_pending_request(processing_path, target, payload, coalesce=True, inbox_paths=paths)


# 重排时一次更新状态、优先级、退避和恢复标记，再清除原租约字段。
#   不读文件、不写盘，便于单测与审阅。
# 函数用途: 生成重排后要写回 inbox 的请求 payload。
def _provider_transient_requeued_payload(
    fresh: dict,
    request_id: str,
    dead_attempt_id: str,
    resume: ProviderTransientResume,
    *,
    config: object | None = None,
) -> dict:
    effective_config = (
        config
        or getattr(resume, "config", None)
        or getattr(getattr(resume, "conversation_store", None), "config", None)
    )
    now = time.time()
    first_failed_at, deadline_at = provider_retry_recovery_times(fresh)
    episode = provider_retry_episode(fresh)
    if type(resume.admission_deferred) is not bool:
        raise DataCorruptionError("invalid provider retry admission-deferred flag: "
                                  f"field=admission_deferred type={type(resume.admission_deferred).__name__}")
    identity = (resume.logical_call_id, resume.episode_generation)
    if identity[0] or identity[1]:
        if not isinstance(identity[0], str) or not identity[0] or len(identity[0]) > 128 or type(identity[1]) is not int or identity[1] <= 0:
            raise DataCorruptionError("invalid provider retry episode identity: "
                                      + _episode_field_mismatch(identity, None))
        if episode is not None and identity != (episode["logical_call_id"], episode["episode_generation"]):
            raise DataCorruptionError("original provider retry episode requires success acknowledgement: "
                                      + _episode_field_mismatch(identity, episode))
    elif episode is not None:
        if not resume.admission_deferred:
            raise DataCorruptionError("provider retry update is missing the active episode identity: "
                                      + _episode_field_mismatch(identity, episode))
        # LLM: 准入延后不改失败期：标记没带身份时原样沿用文件里的活动失败期，不清掉也不换代。
        identity = (episode["logical_call_id"], episode["episode_generation"])
    resume_count = max(0, int(resume.resume_count))
    if resume.admission_deferred:
        # LLM: 准入延后发生在请求发出之前，从不推进失败期：计数取请求文件当前值（标记里的旧值不覆盖它），
        #   失败期身份已由上面核对。没有活动失败期是正常形态——上一调用成功后 note_success 已清掉 logical_call_id，
        #   本次只是被别的请求触发的端点共享退避拦下；2026-11-27 60 路压测 w46 因此被误判为数据损坏而整轮失败。
        #   放行时刻按共享退避的剩余时长加抖动错开，避免同一退避放行时整批同秒认领（惊群）。
        resume_count = provider_resume_count(fresh)
        wait = _valid_provider_retry_time(resume.not_before_at) - now
        deadline_at = deadline_at or 0.0
    else:
        if not first_failed_at:
            first_failed_at = min(now, _valid_provider_retry_time(resume.first_failed_at))
        if deadline_at is None:
            deadline_at = _valid_provider_retry_time(resume.deadline_at)
        wait = _provider_transient_resume_delay(resume.resume_count, config=effective_config)
    not_before = _valid_provider_retry_time(resume.not_before_at)
    base_due = max(now + max(wait, 0.0), not_before)
    due = max(now + _jittered_delay(wait, config=effective_config), not_before)
    if deadline_at and due >= deadline_at > base_due:
        # LLM: 抖动只用于错峰，不能把原本赶得上请求期限的续跑推过期限（调用方见 due>=期限即放弃续跑）。
        due = base_due
    requeued = dict(fresh)
    requeued.pop("model_wait_closeout", None)
    requeued.update(
        {
            "status": "pending",
            "priority": "recovery",
            "requeued_at": now,
            "not_before_at": due,
            "last_error": f"provider transient failure: {resume.error_code}",
            "active_turn_recovery": {
                "schema_version": _ACTIVE_TURN_RECOVERY_SCHEMA,
                "request_id": request_id,
                "dead_execution_attempt_id": dead_attempt_id,
                "requeued_at": now,
                "first_eligible_at": _recovery_first_eligible_at(
                    fresh, due,
                ),
                "cause": "provider_transient_resume",
                "unplanned_resume_count": _unplanned_resume_count(fresh),
                "provider_resume_count": resume_count,
                "provider_first_failed_at": first_failed_at,
                "provider_retry_deadline_at": deadline_at,
                "provider_pin_execution": {
                    "execution_attempt_id": dead_attempt_id,
                    "lease_epoch": _gateway_lease_epoch(fresh),
                },
            },
        }
    )
    if identity[0]:
        requeued["active_turn_recovery"].update(
            provider_logical_call_id=identity[0], provider_episode_generation=identity[1],
        )
    resolved_backoff_key = resume.backoff_key if isinstance(resume.backoff_key, str) else ""
    resolved_backoff_gen = (
        resume.backoff_generation
        if type(resume.backoff_generation) is int and resume.backoff_generation > 0
        else 0
    )
    if not resolved_backoff_key:
        cached_key, cached_gen = _consume_provider_backoff_route(
            request_id, dead_attempt_id, _gateway_lease_epoch(fresh),
        )
        resolved_backoff_key = cached_key
        resolved_backoff_gen = cached_gen
    if not resolved_backoff_key:
        resolved_backoff_key, resolved_backoff_gen, _ = _prior_provider_backoff(fresh, request_id)
    if resolved_backoff_key:
        requeued["active_turn_recovery"]["provider_backoff_key"] = resolved_backoff_key
        if resolved_backoff_gen > 0:
            requeued["active_turn_recovery"]["provider_backoff_generation"] = resolved_backoff_gen
        if resume.admission_deferred:
            requeued["active_turn_recovery"]["provider_admission_deferred"] = True
    _clear_processing_lease(requeued)
    return requeued


# 函数用途: 按已用次数与配置给出下一次续跑的退避秒数（默认 30/120 秒）。
def _provider_transient_resume_delay(resume_count: int, *, config: object | None = None) -> float:
    raw_delays = (
        getattr(config, "provider_transient_turn_resume_delays_seconds", (30.0, 120.0))
        if config is not None
        else (30.0, 120.0)
    )
    delays: list[float] = []
    if isinstance(raw_delays, (list, tuple)):
        for item in raw_delays:
            if not isinstance(item, bool) and isinstance(item, (int, float)) and math.isfinite(item) and item >= 0:
                delays.append(float(item))
    if not delays:
        delays = [30.0, 120.0]
    index = min(max(0, int(resume_count) - 1), len(delays) - 1)
    return delays[index]


# LLM: 抖动沿 concurrency.retry.apply_retry_jitter 与配置比例（只往后加，不提前）；负值或零按立即放行处理。
# 函数用途: 给一段重排延迟加上错峰抖动。
def _jittered_delay(delay: float, *, config: object | None = None) -> float:
    if delay <= 0:
        return 0.0
    from ..concurrency.retry import apply_retry_jitter

    raw_ratio = getattr(config, "model_retry_jitter_ratio", 0.5) if config is not None else 0.5
    if isinstance(raw_ratio, bool) or not isinstance(raw_ratio, (int, float)) or not math.isfinite(raw_ratio) or raw_ratio < 0:
        return apply_retry_jitter(delay)
    return apply_retry_jitter(delay, jitter_ratio=min(1.0, float(raw_ratio)))


# LLM: 只披露结构化身份字段（逻辑调用 ID 与代次），不含请求正文；供数据损坏错误写清是哪一项失配。
#   episode 为 None 时核对的是标记自身的合法性（文件侧无活动失败期），列出不合法的字段；值截断防止异常长串撑大日志。
# 函数用途: 描述重排标记与请求文件里活动失败期身份的差异。
def _episode_field_mismatch(identity: tuple, episode: dict | None) -> str:
    call_id, generation = identity
    if episode is None:
        expected = ("", 0)
        fields = [name for name, valid in (
            ("logical_call_id", isinstance(call_id, str) and 0 < len(call_id) <= 128),
            ("episode_generation", type(generation) is int and generation > 0)) if not valid]
    else:
        expected = (episode.get("logical_call_id", ""), episode.get("episode_generation", 0))
        fields = [name for name, have, want in zip(("logical_call_id", "episode_generation"), identity, expected)
                  if have != want]
    return (f"fields={','.join(fields) or 'none'} marker_logical_call_id={repr(call_id)[:140]} "
            f"marker_episode_generation={repr(generation)[:40]} file_logical_call_id={repr(expected[0])[:140]} "
            f"file_episode_generation={repr(expected[1])[:40]}")


def _remember_restart_lane(fresh: dict, marker: dict, store) -> None:
    """二次重启可能只接管了车道，没有新建 RuntimeDB 执行。分别保存两个前任，不靠任务编号猜代次。"""
    previous = fresh.get("active_turn_recovery")
    binding = fresh.get("conversation_claim")
    rid = marker["request_id"]
    if (not isinstance(previous, dict) or previous.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
            or previous.get("request_id") != rid or store is None or not isinstance(binding, dict)
            or binding.get("schema_version") != "gateway_conversation_claim.v1" or binding.get("request_id") != rid
            or binding.get("task_id") != f"gateway:{rid}" or not binding.get("thread_id")):
        return
    thread = binding["thread_id"]
    holder, error = store.claims.load_report(thread)
    if (error or holder.get("status") != "running" or holder.get("recover_same_task_only") is not True
            or holder.get("task_id") != binding["task_id"] or holder.get("thread_id") != thread
            or holder.get("claim_scope_id") != thread):
        return
    held = holder.get("gateway_execution_identity")
    if (not isinstance(held, dict) or type(held.get("lease_epoch")) is not int
            or not isinstance(held.get("execution_attempt_id"), str) or not held["execution_attempt_id"]):
        return
    # 只允许刚退出的运输、上次交接证明中的运输或它已经核实的车道。最终接管仍在原 claim 锁下核死亡及 CAS。
    if held == previous.get("lane_predecessor") or any(
        held == {"execution_attempt_id": proof.get("dead_execution_attempt_id"), "lease_epoch": proof.get("dead_lease_epoch")}
        for proof in (marker, previous)
    ):
        marker["lane_predecessor"] = held


# LLM: 续跑标记只由 recovery 写：身份字段供续跑核对，cause 供排序和提示；unplanned_resume_count 在旧标记基础上
#   按 _counts_as_unplanned_resume 累加，安全重启接班和服务内租约过期原样带过去。认领时整条请求记录原样保留，
#   所以计数能跨重启累计；用户发的新请求没有这个标记，从 0 开始。provider_resume_count 是供应商故障
#   自动续跑的独立计数，重启重排时原样带过去，不重置已用次数。
# 函数用途: 生成重排请求要写的 active_turn_recovery 标记。
def _active_turn_recovery_marker(
    request_id: str,
    dead_attempt_id: str,
    fresh: dict,
    context: _RecoveryContext,
) -> dict:
    marker = {
        "schema_version": _ACTIVE_TURN_RECOVERY_SCHEMA,
        "request_id": request_id,
        "dead_execution_attempt_id": dead_attempt_id,
        "requeued_at": context.now,
        "first_eligible_at": _recovery_first_eligible_at(
            fresh, context.now + 10 if context.startup and not context.planned_restart else context.now,
        ),
        "cause": _requeue_cause(context),
        "unplanned_resume_count": (
            _unplanned_resume_count(fresh) + (1 if _counts_as_unplanned_resume(context) else 0)
        ),
        "provider_resume_count": provider_resume_count(fresh),
    }

    if context.planned_restart and context.update_notices is not None:
        from .request_owner_binding import REQUEST_OWNER_KEY

        # Repeated preparation of the same request keeps its original decision. Old
        # records without a frozen owner use their original transport identity only.
        owner = fresh.get(REQUEST_OWNER_KEY)
        if isinstance(owner, dict):
            key = tuple(str(owner.get(name) or "") for name in ("provider", "owner_kind", "owner_id"))
        else:
            key = (str(fresh.get("channel") or "local"), str(fresh.get("user_id") or "main"))
        marker["update_notice"] = context.update_notices.setdefault(key, request_id) == request_id

    epoch = fresh.get("lease_epoch")
    if dead_attempt_id and type(epoch) is int and epoch > 0:
        marker["dead_lease_epoch"] = epoch
    authority = fresh.get("runtime_authority")
    if isinstance(authority, dict) and authority.get("gateway_execution_attempt_id") != dead_attempt_id:
        from .request_binding import gateway_runtime_recovery_predecessor

        predecessor = gateway_runtime_recovery_predecessor(fresh, request_id)
        if predecessor and predecessor["execution_attempt_id"] == authority.get("gateway_execution_attempt_id"):
            marker["runtime_predecessor"] = predecessor
    first_failed_at, deadline_at = provider_retry_recovery_times(fresh)
    if first_failed_at:
        marker["provider_first_failed_at"] = first_failed_at
    if deadline_at is not None:
        marker["provider_retry_deadline_at"] = deadline_at
    if episode := provider_retry_episode(fresh):
        marker.update(provider_logical_call_id=episode["logical_call_id"],
                      provider_episode_generation=episode["episode_generation"])
    if pin_identity := _provider_recovery_pin_execution(fresh):
        marker["provider_pin_execution"] = pin_identity
    prior_key, prior_gen, admission_deferred = _prior_provider_backoff(fresh, request_id)
    if prior_key:
        marker["provider_backoff_key"] = prior_key
        if prior_gen:
            marker["provider_backoff_generation"] = prior_gen
        if admission_deferred:
            marker["provider_admission_deferred"] = True
    return marker


def _prior_provider_backoff(payload: dict, request_id: str) -> tuple[str, int, bool]:
    marker = payload.get("active_turn_recovery")
    if (not isinstance(marker, dict) or marker.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
            or marker.get("request_id") != request_id):
        return "", 0, False
    key = marker.get("provider_backoff_key")
    if not isinstance(key, str) or not key:
        return "", 0, False
    generation = marker.get("provider_backoff_generation")
    return key, generation if type(generation) is int and generation > 0 else 0, marker.get("provider_admission_deferred") is True


def _recovery_first_eligible_at(payload: dict, next_eligible_at: float) -> float:
    marker = payload.get("active_turn_recovery")
    if isinstance(marker, dict) and marker.get("schema_version") == _ACTIVE_TURN_RECOVERY_SCHEMA and marker.get("request_id") == payload.get("id"):
        previous = marker.get("first_eligible_at")
        if type(previous) in (int, float) and math.isfinite(previous) and 0 < previous <= next_eligible_at:
            return float(previous)
    return next_eligible_at


# LLM: 只有“启动恢复、且不是安全重启接班”的续跑计入续跑上限，和 _requeue_cause 的 gateway_restart 是同一个判断。
# 函数用途: 判断这次重排算不算一次非计划重启后的自动续跑。
def _counts_as_unplanned_resume(context: _RecoveryContext) -> bool:
    return context.startup and not context.planned_restart


# LLM: 计数只存在 active_turn_recovery 标记里；没有标记或旧版标记按 0。坏值（非整数、布尔、负数）按数据损坏
#   fail-closed，不当 0 把已用掉的次数重置（同 processing_failure_count 的约定），由恢复报告带出诊断。
# 函数用途: 读出这个请求已经因非计划重启自动续跑了几次。
def _unplanned_resume_count(payload: dict) -> int:
    marker = payload.get("active_turn_recovery")
    if not isinstance(marker, dict):
        return 0
    value = marker.get("unplanned_resume_count", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DataCorruptionError("invalid gateway active_turn_recovery.unplanned_resume_count")
    return value


# LLM: 供应商故障自动续跑的计数与 unplanned_resume_count 分开落盘在同一标记里；没有标记或旧版标记按 0，
#   坏值按数据损坏 fail-closed（同 unplanned_resume_count 的约定），重启重排时由 _active_turn_recovery_marker
#   原样带过去。Gateway 失败收口与恢复重排共用这一份读法。
# 函数用途: 读出这个请求已经因供应商临时故障自动续跑了几次。
def provider_resume_count(payload: dict) -> int:
    marker = payload.get("active_turn_recovery")
    if not isinstance(marker, dict):
        return 0
    value = marker.get("provider_resume_count", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DataCorruptionError("invalid gateway active_turn_recovery.provider_resume_count")
    return value


# LLM: This new host-owned counter is independent from legacy total dispatch attempts.
# Missing old records start at zero observed lease failures; history prose cannot reconstruct
# a cause. Malformed persisted counters must fail closed rather than reset a consumed budget.
# 函数用途: 读取已记录的真正卡死次数；旧记录无法证明的重启/失败不瞎猜，坏计数交给数据诊断。
def _gateway_processing_failure_count(payload: dict) -> int:
    value = payload.get("processing_failure_count", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DataCorruptionError("invalid gateway processing_failure_count")
    return value


# LLM: 插话持久操作经 guidance 领域组件； Recovery calls this only after the request lease proves the owning process/attempt dead.
# Reserved input is then safe to release; submitted input stays as it is. At startup release_dead_turn frees both.
# 函数用途: 在过期请求重排或失败前释放尚未开始模型提交的补充消息。
def _release_dead_attempt_guidance(
    conversation_store: object | None,
    request_id: str,
    *,
    dead_attempt_id: str,
) -> None:
    release = getattr(getattr(getattr(conversation_store, 'guidance', None), 'recovery', None), 'release_reserved', None)
    if callable(release):
        release(request_id, dead_attempt_id=dead_attempt_id)


# LLM: Failure construction is pure so terminalization can persist the complete response under the
# exact-turn lock before any client-visible response or history projection is written.
# 函数用途: 根据恢复失败事实构造最终答复，不写文件也不发送日志。
def _build_gateway_failure_response(context: dict) -> dict:

    request_path = context["request_path"]
    payload = context["payload"]
    request_id = request_path.stem
    now = time.time()
    started_at = gateway_processing_started_at(payload, request_path) or now
    response = {
        "id": request_id,
        "kind": str(payload.get("kind") or "unknown"),
        "ok": False,
        "status": context["status"],
        "created_at": payload.get("created_at", 0),
        "started_at": started_at,
        "ended_at": now,
        "duration_seconds": round(now - started_at, 3),
        "response": "",
        "error_code": context["error_code"],
        "error": context["error"],
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(request_path),
        "attempts": gateway_request_attempts(payload),
    }
    if context.get("request_load_error") is not None:
        response["request_load_error"] = context["request_load_error"]
    return response


# LLM: This projection runs only after the terminal archive contains the full response. A crash
# before or during projection can therefore be repaired from that archive without rerunning a model.
# 流终态经 stream_writer 直接投影，不加载请求执行器；显示失败不改变已归档终态。
# 函数用途: 在终态归档成功后写 response、history 和流事件，仅向实际业务宿主写原索引。
def _publish_gateway_failure_response(
    paths: GatewayPaths,
    context: dict,
    response: dict,
) -> None:
    request_path = context["request_path"]
    payload = context["payload"]
    request_id = request_path.stem
    response_path = gateway_response_path(paths, request_id)
    if not gateway_record_exists(response_path):
        write_json_file_atomic(response_path, response)
    append_gateway_history_once(paths, response)
    # #4: recovery 失败也向 chunks 流写终态事件(对齐 会话运行时 TurnAborted)——纯 chunks
    # 消费者(rich TUI 等)收到即复位, 不依赖 response 文件轮询。
    try:
        from .paths import claimed_request_chunk_path
        from .stream_writer import write_chunk_event

        chunk_path = claimed_request_chunk_path(request_path, request_id)
        if chunk_path.exists() or chunk_path.parent.exists():
            write_chunk_event(
                chunk_path,
                {
                    "kind": "request_aborted",
                    "error_code": str(context.get("error_code") or "GATEWAY_REQUEST_ABORTED"),
                    "status": "failed",
                },
            )
    except (OSError, ValueError):  # keep: abort chunk event is best-effort and must not block recovery
        pass
    agent = context.get("agent")
    if agent:
        log_gateway_payload(
            agent,
            {**response, "prompt": payload.get("prompt", "")},
            event_type=context["event_type"],
            request_path=request_path,
            response_path=response_path,
        )


def _archive_gateway_request(path: Path, target_dir: Path) -> Path:

    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    if target.exists():
        target = target_dir / f"{path.stem}-{int(time.time())}{path.suffix}"
    path.replace(target)
    return target


class _TerminalConfirmationError(OSError):
    """规范终态已发表，持久确认与热记录退出仍归原执行代次。"""

    def __init__(self, canonical: Path, payload: dict, token: object, phase: str, cause: Exception):
        code = getattr(cause, "errno", None)
        message = str(cause)
        if type(code) is int:
            super().__init__(code, getattr(cause, "strerror", None) or message)
        else:
            super().__init__(message)
        self.canonical = canonical
        self.attempt_id = payload.get("execution_attempt_id")
        self.lease_epoch = payload.get("lease_epoch")
        self.phase = phase
        self.source = cause
        self.identity = (token, self.attempt_id, self.lease_epoch, phase, type(cause), code)

    def diagnostic(self) -> dict:
        report = runtime_error_report(self.source, context="gateway.recovery.terminal_confirmation")
        published = None if self.phase == "canonical_presence" else True
        report.update(
            error_code="GATEWAY_TERMINAL_DURABILITY_PENDING", phase=self.phase, path=str(self.canonical),
            execution_attempt_id=self.attempt_id, lease_epoch=self.lease_epoch, errno=self.errno,
            terminal_published=published, durability_pending=None if published is None else self.phase != "hot_retirement",
            hot_retirement_pending=self.phase == "hot_retirement", effect_outcome="unknown",
            next_action="核对原终态的持久确认记录与热副本，修复读取故障后等待对账。请勿重发原请求。",
        )
        return report


class _TerminalConfirmationDeferred(_TerminalConfirmationError, BlockingIOError):
    """暂时争用或预算到期，由原恢复车道按到期时间确认。"""


def _processing_terminal_exists(paths, request_path, payload, *, include_sealed=True, probe_seconds=None) -> bool:
    from .durable_commit import TERMINAL_COMMIT_TOKEN

    try:
        return gateway_terminal_exists(paths, request_path.name, include_sealed=include_sealed, probe_seconds=probe_seconds)
    except (OSError, DataCorruptionError) as exc:
        if probe_seconds is not None and _transient_read_failure(exc):
            # 本拍结束是未观察到结论，保留本条给下轮，勿制造终态诊断。
            check_io_deadline(gateway_cleanup_deadline())
        kind = _TerminalConfirmationDeferred if _transient_read_failure(exc) else _TerminalConfirmationError
        raise kind(
            paths.terminal / request_path.name, payload, payload.get(TERMINAL_COMMIT_TOKEN), "canonical_presence", exc,
        ) from exc


def _confirm_terminal_durability(
    canonical: Path, payload: dict, *, synced: bool = False, trusted_root: Path | None = None,
) -> None:
    from .durable_commit import (
        TERMINAL_COMMIT_TOKEN,
        reaffirm_durable_commit,
        terminal_confirmation_path,
    )

    token = payload.get(TERMINAL_COMMIT_TOKEN)
    if not token:
        return
    marker = terminal_confirmation_path(canonical)
    stamp = None
    deadline = gateway_cleanup_deadline()
    phase = "canonical_read"
    try:
        stamp = projection_file_stamp(canonical)
        if stamp == "missing":
            # 只有已提交封存段能解释真实缺失；权限与 I/O 失败由原异常退出。
            archived = lookup_gateway_receipt_bytes(canonical, no_repair=True, deadline=deadline)
            row = json.loads(archived) if archived is not None else None
            if not isinstance(row, dict) or json.dumps(row, sort_keys=True) != json.dumps(payload, sort_keys=True):
                raise DataCorruptionError("已发表规范终态缺失，封存段未证明同一次提交")
            # 封存只证明规范正文；热 marker 若半写，仍必须保留待结提示。
            synced = True
        if stamp == "invalid":
            raise DataCorruptionError("规范终态确认要求原单链接普通文件")
        with _TERMINAL_RETRY_GATE:
            synced = synced or _TERMINAL_SYNCED.get(canonical) == (token, stamp)
        phase = "confirmation_read"
        old = read_json_snapshot(marker, trusted_root=trusted_root,
                                 context="gateway.terminal_durability.confirmation", deadline=deadline)
        partial = isinstance(old.source_error, (json.JSONDecodeError, UnicodeDecodeError))
        if old.load_error is not None and not partial:
            if old.source_error is not None:
                raise old.source_error
            raise DataCorruptionError("原终态确认记录读取失败，缺少原读取诊断")
        if old.payload.get(TERMINAL_COMMIT_TOKEN) != token:
            if not synced:
                phase = "terminal_sync"
                check_io_deadline(deadline)
                reaffirm_durable_commit(canonical, "terminal")
                synced = True
            phase = "confirmation_publish"
            check_io_deadline(deadline)
            if projection_file_stamp(canonical) != stamp:
                raise BlockingIOError("持久确认前规范终态版本发生变化")
            confirmation = {"request_id": canonical.stem, TERMINAL_COMMIT_TOKEN: token}
            # 规范终态已确认、展示或历史仍可能超时；先保留该代次的能力收口欠账。
            # 此处只置待办，不可替代完整投影核销、停放或重算原 owner。
            if _capability_closeout_pending(payload):
                confirmation["capability_closeout_pending"] = True
            if partial:
                # 只可在同一 canonical 完成介质屏障后补凭证；丢失的结算结果仍由原链重验。
                if trusted_root is None:
                    raise DataCorruptionError("gateway terminal repair requires an established root")
                repair_incomplete_terminal_projection(trusted_root, marker, {**confirmation, "settlement_pending": True})
            else:
                def confirm(current):
                    # 介质屏障期间输入结算可能已完成或重新挂账。只补同一版本的凭证。
                    if projection_file_stamp(canonical) != stamp:
                        raise BlockingIOError("持久确认前规范终态版本发生变化")
                    if current.get(TERMINAL_COMMIT_TOKEN) not in (None, token):
                        raise DataCorruptionError("终态确认代次冲突")
                    return {**current, **confirmation}

                _update_terminal_marker(marker, confirm, deadline=deadline)
    except (OSError, ValueError, DataCorruptionError) as exc:
        if synced and stamp is not None and stamp not in {"missing", "invalid"}:
            with _TERMINAL_RETRY_GATE:
                _TERMINAL_SYNCED[canonical] = (token, stamp)
                _TERMINAL_SYNCED.move_to_end(canonical)
                if len(_TERMINAL_SYNCED) > _TERMINAL_RETRY_CACHE_MAX_COUNT:
                    _TERMINAL_SYNCED.popitem(last=False)
        kind = _TerminalConfirmationDeferred if _transient_read_failure(exc) else _TerminalConfirmationError
        raise kind(canonical, payload, token, phase, exc) from exc
    with _TERMINAL_RETRY_GATE:
        _TERMINAL_SYNCED.pop(canonical, None)


def _retire_confirmed_hot_request(paths, path, canonical, payload, *, verify_identity):
    from .durable_commit import TERMINAL_COMMIT_TOKEN

    if path == canonical:
        return
    try:
        is_kept = kept_files.active_ref(path) is not None
        if is_kept:
            if not gateway_record_exists(path):
                return
        else:
            try:
                path.lstat()
            except FileNotFoundError:  # absent: hot request already removed from disk
                return
        if verify_identity:
            report = read_json_file_report(path, context="gateway.terminal_archive.hot_request.read")
            if report.load_error is not None and report.source_error is not None:
                raise report.source_error
            if report.load_error is not None or not _same_gateway_request_identity(
                payload, report.payload, request_id=canonical.stem,
            ):
                raise DataCorruptionError(f"gateway hot request conflicts with canonical terminal: {canonical.stem}")
            if (path.parent == paths.processing and payload.get(TERMINAL_COMMIT_TOKEN)
                    and payload.get("execution_attempt_id") and not _terminal_lease_matches(payload, report.payload)):
                raise DataCorruptionError(f"gateway hot request belongs to a different execution attempt: {canonical.stem}")
        check_io_deadline(gateway_cleanup_deadline())
        if is_kept:
            kept_files.remove(path)
        else:
            path.unlink(missing_ok=True)
    except (OSError, sqlite3.Error, DataCorruptionError) as exc:
        kind = _TerminalConfirmationDeferred if _transient_read_failure(exc) else _TerminalConfirmationError
        raise kind(canonical, payload, payload.get(TERMINAL_COMMIT_TOKEN), "hot_retirement", exc) from exc
    kept_files.after_commit(paths.root, partial(_after_hot_request_retired, paths, path, is_kept=is_kept))


# 函数用途: 热请求确实退出之后（库里的记录要等提交成功），归还它占的收件名额并清掉旧布局留下的锁文件。
def _after_hot_request_retired(paths, path, *, is_kept):
    from .request_active_index import forget_finished_active_request

    forget_finished_active_request(paths.inbox, path.name)
    if path.parent == paths.inbox:
        release_gateway_inbox(paths, path.stem)
    elif path.parent == paths.processing:
        note_inbox_terminal(paths, path.stem)
    if not is_kept:
        release_moved_lock_sidecar(path)


# LLM: A Gateway request has exactly one canonical terminal file named by request id. Replays may
# retire an identical processing copy, but conflicting terminal outcomes fail closed without suffixes.
#   S5-1：移除热文件后尽力把请求名移出活动索引的 owner 成员（失败留给后台清理，不影响终态提交）。
# 函数用途: 原子提交唯一终态归档，并修复 done/failed 展示投影。
def _commit_gateway_terminal_request(
    paths: GatewayPaths,
    path: Path,
    target_dir: Path,
    request_id: str,
    terminal_payload: dict,
) -> Path:
    canonical = paths.terminal / f"{request_id}.json"
    # 终态未知沿原提交失败路径退出，不能覆盖已封存的唯一终态。
    canonical_exists = gateway_terminal_exists(paths, canonical.name)
    write = partial(_write_terminal_records, paths, path, target_dir, terminal_payload, canonical,
                    canonical_exists=canonical_exists)
    if canonical_exists or _has_terminal_leftovers(paths, canonical):
        write()
    else:
        # 第一次收尾：终态、确认、热记录退出、原结果意图和展示行同一笔提交，要么都在，要么都不在。
        try:
            with kept_files.transaction(paths.root, scope="gateway", durable=True, single_record=True):
                write()
        except _TerminalConfirmationError as exc:
            raise exc.source from exc  # 整笔已经退回，终态没有发表，不能按“已发表、待确认”处理。
    retire_gateway_turn_transition(paths, request_id)
    return canonical


# 函数用途: 旧文件布局，或这条请求已经留有确认、展示记录时返回 True，由调用方逐件核对补齐。
def _has_terminal_leftovers(paths: GatewayPaths, canonical: Path) -> bool:
    if not kept_files.is_enabled(paths.root, scope="gateway"):
        return True
    records = (_terminal_projection_marker_path(paths, canonical.stem), paths.done / canonical.name,
               paths.failed / canonical.name)
    return any(gateway_record_exists(record) for record in records)


def _write_terminal_records(paths: GatewayPaths, path: Path, target_dir: Path, terminal_payload: dict,
                            canonical: Path, *, canonical_exists: bool) -> None:
    from .durable_commit import TERMINAL_COMMIT_TOKEN
    from .response_renderer import project_gateway_terminal_display

    request_id = canonical.stem
    display_source = terminal_payload
    if kept_files.active_dir(paths.terminal) is None:
        paths.terminal.mkdir(parents=True, exist_ok=True)
    if canonical_exists:
        existing_report = read_json_file_report(
            canonical,
            context="gateway.terminal_archive.read",
        )
        if (
            existing_report.load_error is not None
            or not _same_gateway_terminal_outcome(existing_report.payload, terminal_payload, paths=paths)
        ):
            raise RuntimeError(f"conflicting gateway terminal outcome: {request_id}")
        display_source = existing_report.payload
        _confirm_terminal_durability(canonical, display_source, trusted_root=paths.root)
    else:
        # Commit the complete terminal authority before retiring the mutable
        # processing record. A crash can leave both files, but never leaves a
        # completed answer only inside a record that recovery may requeue.
        import uuid

        display_source = project_gateway_terminal_display(terminal_payload)
        display_source[TERMINAL_COMMIT_TOKEN] = uuid.uuid4().hex
        # 只在首次提交时绑定系统新签的 token，恢复既存终态不会将老文件提升为新写。
        display_source["terminal_segment_generation"] = display_source[TERMINAL_COMMIT_TOKEN]
        write_json_file_atomic(canonical, display_source, durability="terminal")
        _confirm_terminal_durability(canonical, display_source, synced=True, trusted_root=paths.root)
    _retire_confirmed_hot_request(paths, path, canonical, display_source, verify_identity=canonical_exists)

    from .terminal_closeout_intent import reap_terminal_closeout

    try:
        reap_terminal_closeout(paths, terminal_payload)
    except OSError as error:
        _report_gateway_side_effect_error("release_gateway_terminal_closeout", request_id, error)
    other_folder = paths.failed if target_dir == paths.done else paths.done
    other_projection = other_folder / f"{request_id}.json"
    if gateway_record_exists(other_projection):
        other_report = read_json_snapshot(
            other_projection, trusted_root=paths.root, context="gateway.terminal_projection.read",
            deadline=gateway_cleanup_deadline(),
        )
        if isinstance(other_report.source_error, (json.JSONDecodeError, UnicodeDecodeError)):
            repair_incomplete_terminal_projection(paths.root, other_projection, None)
        elif other_report.load_error is not None or not _same_gateway_terminal_outcome(
            other_report.payload, terminal_payload, paths=paths,
        ):
            raise RuntimeError(f"conflicting gateway terminal projection: {request_id}")
        else:
            repair_incomplete_terminal_projection(paths.root, other_projection, None, duplicate=other_report.payload)

    if kept_files.active_dir(target_dir) is None:
        target_dir.mkdir(parents=True, exist_ok=True)
    projection = target_dir / f"{request_id}.json"
    if gateway_record_exists(projection):
        projection_report = read_json_snapshot(
            projection, trusted_root=paths.root, context="gateway.terminal_projection.read",
            deadline=gateway_cleanup_deadline(),
        )
        if isinstance(projection_report.source_error, (json.JSONDecodeError, UnicodeDecodeError)):
            repair_incomplete_terminal_projection(paths.root, projection, project_gateway_terminal_display(display_source))
        elif projection_report.load_error is not None or not _same_gateway_terminal_outcome(
            projection_report.payload, terminal_payload, paths=paths,
        ):
            raise RuntimeError(f"conflicting gateway terminal projection: {request_id}")
        else:
            _refresh_terminal_display_projection(projection, display_source, projection_report.payload)
    else:
        write_json_file_atomic(projection, project_gateway_terminal_display(display_source))


def _refresh_terminal_display_projection(projection: Path, canonical: dict, current: dict) -> dict | None:
    from .response_renderer import project_gateway_terminal_display

    derived = project_gateway_terminal_display(canonical)
    fields = ("status_phase", "status_message", "foreground_work")
    if any((field in derived, derived.get(field)) != (field in current, current.get(field)) for field in fields):
        write_json_file_atomic(projection, derived)
        return derived
    return None


# LLM: Idempotent terminal replay requires both the immutable request fingerprint and complete
# terminal response to match. Equal prose alone never proves that two request executions are one.
# 函数用途: 判断两份终态记录是否属于同一请求内容且有完全相同的答复。
def _same_gateway_terminal_outcome(left: dict, right: dict, *, paths=None) -> bool:
    left_response = left.get("terminal_response") if isinstance(left, dict) else None
    right_response = right.get("terminal_response") if isinstance(right, dict) else None
    if isinstance(left_response, dict) and isinstance(right_response, dict):
        request_id = str(left.get("id") or "").strip()
        return (
            bool(request_id)
            and request_id == str(right.get("id") or "").strip()
            and _same_gateway_request_identity(
                left,
                right,
                request_id=request_id,
            )
            and (
                _same_terminal_response(None, request_id, left_response, right_response)
                or (_terminal_lease_matches(left, right)
                    and _same_terminal_response(paths, request_id, left_response, right_response))
            )
        )
    return left == right


# LLM: Canonical/hot retirement compares a freshly recomputed immutable fingerprint on both rows;
# a copied or stale digest cannot hide changed owner, prompt, task, or execution options.
# 函数用途: 校验终态归档和待清理热请求确实是同一份请求。
def _same_gateway_request_identity(
    left: dict,
    right: dict,
    *,
    request_id: str,
) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if (
        str(left.get("id") or "").strip() != request_id
        or str(right.get("id") or "").strip() != request_id
    ):
        return False
    try:
        left_fingerprint = validated_gateway_request_fingerprint(left, request_id)
        right_fingerprint = validated_gateway_request_fingerprint(right, request_id)
    except DataCorruptionError:
        return False
    return left_fingerprint == right_fingerprint


def _settle_stopped_foreground_link(payload, request_id, store, binding, identity) -> None:
    """收口冻结之后才建立、且属于同一已停止执行轮的普通前台任务。"""
    stop_id = payload.get("tool_stop_fence")
    runtime = payload.get("conversation_runtime")
    if (payload.get("status") not in ("interrupted", "cancelled") or payload.get("cancel_requested") is not True
            or not isinstance(stop_id, str) or not stop_id or not isinstance(runtime, dict)):
        return
    from .request_binding import gateway_runtime_authority

    thread_id = binding["thread_id"]
    owner_id = payload.get("owner_id")
    task_path = runtime.get("task_path")
    if (not owner_id or not isinstance(task_path, str) or not task_path or runtime.get("thread_id") != thread_id
            or runtime.get("request_id") != request_id or runtime.get("task_id") != request_id
            or not payload.get("execution_attempt_id") or identity["lease_epoch"] <= 0):
        return
    authority = gateway_runtime_authority(payload, request_id)
    if (not authority or authority["task_id"] != request_id
            or authority["gateway_execution_attempt_id"] != identity["execution_attempt_id"]):
        return
    link, link_error = store.tasks.link_report(thread_id, request_id)
    if link_error is not None:
        raise DataCorruptionError(f"Gateway 前台停止收尾无法读取原任务链接：{link_error.get('error_type', 'unknown')}")
    if link is None or link.status != "active":
        return
    claim_path = store.storage.background_claim_path(thread_id)
    with (store.goals.transition_guard(thread_id), store.tasks.transition_guard(request_id),
          locked_file_transition(claim_path, blocking=False)):
        thread, thread_error = store.threads.load_report(thread_id)
        if thread_error is not None:
            raise DataCorruptionError(f"Gateway 前台停止收尾无法读取原会话线程：{thread_error.get('error_type', 'unknown')}")
        if thread is None or thread.owner_id != owner_id or not thread.owner_home:
            return
        link, link_error = store.tasks.link_report(thread_id, request_id)
        if link_error is not None:
            raise DataCorruptionError(f"Gateway 前台停止收尾无法读取原任务链接：{link_error.get('error_type', 'unknown')}")
        if (link is None or link.status != "active" or link.task_path != task_path
                or link.cancellation_scope != "foreground" or link.work_kind or link.run_epoch):
            return
        goal, goal_error = store.goals.load_report(thread_id)
        if goal_error is not None:
            raise DataCorruptionError(f"Gateway 前台停止收尾无法核验 Goal 归属：{goal_error.get('error_type', 'unknown')}")
        if goal is not None and goal.task_id == request_id:
            return
        claim, claim_error = store.claims.load_report(thread_id)
        if claim_error is not None:
            raise DataCorruptionError(f"Gateway 前台停止收尾无法读取原会话租约：{claim_error.get('error_type', 'unknown')}")
        if (claim.get("schema_version") != "background_run_claim.v1" or not claim.get("claim_id")
                or claim.get("reason") != "gateway_foreground_turn" or claim.get("recover_same_task_only") is not True
                or claim.get("task_id") != binding["task_id"] or claim.get("thread_id") != thread_id
                or claim.get("claim_scope_id") != thread_id or claim.get("gateway_execution_identity") != identity
                or claim.get("status") not in ("running", "cancelled")):
            return
        if not _stopped_foreground_runtime_attempt(thread.owner_home, request_id, thread_id, owner_id, stop_id, authority,
                                                   payload.get("lease_process_identity")):
            return
        if store.tasks.update_status({
            "task_id": request_id, "expected_status": link.status, "status": "interrupted",
        }) is None:
            raise BlockingIOError("Gateway 前台停止收尾的任务链接在提交时发生变化")


def _stopped_foreground_runtime_attempt(owner_home, request_id, thread_id, owner_id, stop_id, authority, process) -> bool:
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.run_cancellation import RuntimeCancellationTarget, cancel_runtime_run
    from ..runtime_db.schema import runtime_db_path
    from .daemon_metadata import process_identity_is_live
    from .stop_convergence import retryable_stop_busy

    path = runtime_db_path(Path(owner_home))
    repo = RuntimeRepository(path, read_only=True, existing_only=True)
    # 在同一读快照核对原 owner、现行代次以及原停止操作的持久栅栏。
    with repo._runtime_connection() as connection:
        original = connection.execute(
            "SELECT a.status FROM tasks t JOIN task_runs tr ON tr.task_id=t.task_id "
            "JOIN agent_runs r ON r.task_run_id=tr.task_run_id "
            "JOIN agent_attempts a ON a.attempt_id=r.current_attempt_id AND a.agent_run_id=r.agent_run_id "
            "JOIN thread_stop_fences f ON f.attempt_id=a.attempt_id "
            "WHERE t.task_id=? AND t.conversation_task_id=t.task_id AND t.owner_id=? AND t.thread_id=? "
            "AND r.agent_run_id=? AND r.run_id=? AND r.role='main' AND r.parent_agent_run_id='' AND a.attempt_id=? "
            "AND f.thread_id=t.thread_id AND f.stop_id=?",
            (request_id, owner_id, thread_id, authority["agent_run_id"], authority["run_id"], authority["attempt_id"], stop_id),
        ).fetchone()
    if original is None or original["status"] not in ("created", "pending", "running", "unknown"):
        return original is not None and original["status"] == "cancelled"
    if process_identity_is_live(process) is not False:
        raise BlockingIOError("Gateway 前台停止收尾等待原执行轮提交终态")
    # 原执行轮所在的进程已经不在，不会再有人提交它的终态：接手的进程按同一次停止关闭它的执行权（结果未知的仍记未知）。
    target = RuntimeCancellationTarget(request_id, authority["run_id"], authority["agent_run_id"], authority["attempt_id"])
    try:
        cancel_runtime_run(RuntimeRepository(path, existing_only=True), target,
                           reason="conversation_user_stop", source="gateway_stop_closeout")
    except sqlite3.OperationalError as error:
        if not retryable_stop_busy(error):
            raise
        raise BlockingIOError("Gateway 前台停止收尾等待运行账本写锁") from error
    return True


# LLM: Release only the host-bound request's running recovery claim, using the already scoped
# store and atomic task selector. No model calls, path guessing, or replacement-attempt recovery.
#   L01：claim 结束成功后同步解除内存会话钉住（只解除同一原请求的钉住）；回队路径传 release_pin=False，
#   原请求回到 inbox 仍保留排位（L04 重排保 pin），由终态或扫描对账解除。
# 函数用途: 结束原请求遗留的执行权；旧清理不能释放其他请求、线程或普通后台的租约。
def _finish_gateway_conversation_claim(
    payload: dict, request_id: str, conversation_store: object | None, *, release_pin: bool = True,
) -> None:
    binding = payload.get("conversation_claim")
    if binding is None:
        return
    if (
        not isinstance(binding, dict)
        or binding.get("schema_version") != "gateway_conversation_claim.v1"
        or binding.get("request_id") != request_id
        or binding.get("task_id") != f"gateway:{request_id}"
        or not isinstance(binding.get("thread_id"), str)
        or not binding["thread_id"].strip()
    ):
        raise DataCorruptionError("Gateway 执行车道引用与原请求不一致")
    if conversation_store is None:
        raise RuntimeError("Gateway 执行车道收尾缺少原用户会话存储")
    from .request_worker import (
        gateway_conversation_execution_identity,
        release_gateway_conversation_pin,
    )

    identity = gateway_conversation_execution_identity(payload)
    finish_request = {
        "thread_id": binding["thread_id"],
        "expected_gateway_execution_identity": identity,
        "expected_task_id": binding["task_id"],
        "recover_same_task_only": True,
        "status": {"failed": "failed", "cancelled": "cancelled", "interrupted": "cancelled"}.get(
            payload.get("status"), "finished",
        ),
        "runtime_facts": {"execution_source": "gateway", "request_id": request_id},
    }
    if release_pin:
        _settle_stopped_foreground_link(payload, request_id, conversation_store, binding, identity)
    finished = conversation_store.claims.finish(finish_request)
    if release_pin:
        release_gateway_conversation_pin(payload, request_id)
        # 截止或取消可能在新执行取得会话车道之前结束。终态只可结清请求仍引用的旧代次。
        previous = _provider_recovery_pin_execution(payload)
        if isinstance(payload.get("active_turn_recovery"), dict):
            from .request_binding import gateway_lane_recovery_predecessor

            previous = gateway_lane_recovery_predecessor(payload, request_id) or previous
        if previous and previous != identity:
            if finished is None:
                conversation_store.claims.finish({**finish_request, "expected_gateway_execution_identity": previous})
            release_gateway_conversation_pin(payload, request_id,
                expected_attempt_id=previous["execution_attempt_id"], expected_lease_epoch=previous["lease_epoch"])


def _provider_recovery_pin_execution(payload: dict) -> dict | None:
    marker = payload.get("active_turn_recovery")
    if (not isinstance(marker, dict) or marker.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
            or marker.get("request_id") != payload.get("id")):
        return None
    identity = marker.get("provider_pin_execution")
    if not isinstance(identity, dict):
        return None
    attempt = identity.get("execution_attempt_id")
    epoch = identity.get("lease_epoch")
    if (not isinstance(attempt, str) or not attempt or type(epoch) is not int
            or not 0 < epoch <= _gateway_lease_epoch(payload)):
        return None
    return {"execution_attempt_id": attempt, "lease_epoch": epoch}


# LLM: 插话持久操作经 guidance 领域组件； Sole terminal transition seals the response before exact claim/guidance cleanup. Failed
# cleanup leaves a sealed hot record for startup commit repair, never another model invocation.
# 函数用途: 原终态只提交一次，实际输入欠账留原marker重试，不重放业务。
def terminalize_gateway_request_file(
    paths: GatewayPaths,
    path: Path,
    target_dir: Path,
    request_id: str,
    *,
    conversation_store: object | None = None,
    terminal_response: dict | None = None,
    expected_execution_attempt_id: str = "",
    expected_lease_epoch: int = 0,
    expected_lease_heartbeat_at: float | None = None,
    expected_request_status: str = "",
    expected_turn_phase: str = "",
    expected_cancel_requested: bool | None = None,
    wait_for_turn: bool = True,
    expected_model_wait_source: dict | None = None,
    capability_closeout: dict | None = None,
    settlement: list[bool] | None = None,
) -> Path:
    turn_id = str(request_id or path.stem).strip()
    canonical_path = paths.terminal / f"{turn_id}.json"
    if (
        not turn_id
        or path.stem != turn_id
        or (path != canonical_path and path.parent != paths.processing)
    ):
        raise DataCorruptionError(
            "gateway terminal transition path conflicts with exact request id"
        )
    expected = {
        "expected_execution_attempt_id": expected_execution_attempt_id,
        "expected_lease_epoch": expected_lease_epoch,
        "expected_lease_heartbeat_at": expected_lease_heartbeat_at,
        "expected_request_status": expected_request_status,
        "expected_turn_phase": expected_turn_phase,
        "expected_cancel_requested": expected_cancel_requested,
        "expected_model_wait_source": expected_model_wait_source,
    }
    with gateway_turn_transition(paths, turn_id, blocking=wait_for_turn):
        archived, settlement_ok = _terminalize_gateway_request_locked(
            paths, path, target_dir, turn_id, conversation_store, terminal_response, expected,
            wait_for_turn=wait_for_turn, capability_closeout=capability_closeout,
        )
    settlement_ok = _settle_terminal_inputs(paths, turn_id, conversation_store, settlement_ok)
    if settlement is None:
        _record_terminal_settlement(paths, turn_id, settlement_ok)
    else:
        settlement.append(settlement_ok)  # 调用方紧接着写完成标记，结算结果随那一笔一起写。
    return archived


# 持回合锁按执行代次 CAS，先封存热记录、结算 guidance、释放 claim，再提交规范终态。
def _terminalize_gateway_request_locked(paths, path, target_dir, turn_id, conversation_store, terminal_response, expected,
                                        *, wait_for_turn=True, capability_closeout=None):
    canonical_path = paths.terminal / f"{turn_id}.json"
    terminal_payload, settlement = {}, []
    retained = None
    canonical = canonical_path
    path_exists = gateway_record_exists(path)
    request_report = (
        read_json_file_report(
            path,
            context="gateway.terminalize.request.read",
            blocking=wait_for_turn,
        )
        if path_exists
        else None
    )
    if request_report is not None:
        if not wait_for_turn and request_report.lock_busy:
            raise BlockingIOError("gateway terminal processing record is busy")
        require_standalone_request(request_report.payload)
        _require_expected_gateway_execution_attempt(
            request_report.payload,
            turn_id,
            expected_execution_attempt_id=expected["expected_execution_attempt_id"],
            expected_lease_epoch=expected["expected_lease_epoch"],
            expected_lease_heartbeat_at=expected["expected_lease_heartbeat_at"],
            expected_request_status=expected["expected_request_status"],
            expected_turn_phase=expected["expected_turn_phase"],
            expected_cancel_requested=expected["expected_cancel_requested"],
        )
    if (source := expected.get("expected_model_wait_source")) is not None:
        _revalidate_model_wait_source(paths, turn_id, source, request_report)
    if not path_exists:
        canonical_report = read_json_file_report(
            canonical,
            context="gateway.terminalize.missing_processing.read",
            blocking=wait_for_turn,
        )
        if not wait_for_turn and canonical_report.lock_busy:
            raise BlockingIOError("gateway canonical terminal record is busy")
        canonical_response = canonical_report.payload.get("terminal_response")
        if (
            canonical_report.load_error is not None
            or canonical_report.payload.get("schema_version")
            != "gateway_terminal_request.v1"
            or str(canonical_report.payload.get("id") or "").strip() != turn_id
            or not isinstance(canonical_response, dict)
            or not canonical_response
        ):
            raise FileNotFoundError(
                f"gateway processing and canonical terminal request are missing: {turn_id}"
            )
        expected_attempt = expected["expected_execution_attempt_id"]
        expected_epoch = expected["expected_lease_epoch"]
        if ((expected_attempt and expected_attempt != canonical_report.payload.get("execution_attempt_id"))
                or (expected_epoch and expected_epoch != canonical_report.payload.get("lease_epoch"))):
            raise InterruptedError(f"gateway terminal committed by another attempt: {turn_id}")
        if terminal_response is not None and not _same_terminal_response(
            paths if expected_attempt and expected_epoch else None, turn_id, canonical_response, terminal_response,
        ):
            raise DataCorruptionError(
                f"gateway terminal replay conflicts with canonical outcome: {turn_id}"
            )
        terminal_payload = dict(canonical_report.payload)
    elif terminal_response is not None:
        assert request_report is not None
        from .terminal_closeout_intent import closeout_on_disk, read_terminal_closeout

        current = request_report.payload
        if capability_closeout is not None and current.get("capability_closeout") is None:
            current = {**current, "capability_closeout": capability_closeout}
        proof = _validated_capability_closeout(current, paths=paths)
        retained = read_terminal_closeout(paths, current)
        for sealed in (proof["terminal_response"] if proof is not None else None, current.get("terminal_response"),
                       retained[1] if retained is not None else None):
            if sealed is not None and not _same_terminal_response(paths, turn_id, sealed, terminal_response):
                raise DataCorruptionError(f"gateway terminal response conflicts with the frozen answer: {turn_id}")
        if request_report.load_error is not None:
            terminal_response.setdefault(
                "final_request_load_error",
                request_report.load_error,
            )
        terminal_payload = _terminal_gateway_request_payload(
            turn_id,
            current,
            terminal_response,
        )
        # Seal the full provider result in the hot record before any
        # cross-ledger settlement. Startup recovery recognizes this schema
        # and can finish the commit without invoking the model again.
        # 原结果已单独落盘时，恢复车道照它补终态，热记录不必再抄一份。
        if retained is None or not closeout_on_disk(paths, current):
            write_json_file_atomic(path, terminal_payload, durability="state")
    else:
        assert request_report is not None
        if request_report.load_error is not None or not request_report.payload:
            raise RuntimeError(f"gateway terminal request is unreadable: {turn_id}")
        terminal_payload = dict(request_report.payload)
    frozen = retained is not None or terminal_payload.get("capability_closeout") is not None
    if conversation_store is not None and _settle_terminal_guidance(
        conversation_store, turn_id, terminal_response, terminal_response is not None and path_exists and not frozen,
        settlement_observation=settlement,
    ):
        # 结算改动了答复：重新封存，后面任何一步没做完都按改后的答复补交。
        terminal_payload = _terminal_gateway_request_payload(turn_id, terminal_payload, terminal_response)
        write_json_file_atomic(path, terminal_payload, durability="state")
    _finish_gateway_conversation_claim(terminal_payload, turn_id, conversation_store)
    archived = _commit_gateway_terminal_request(
        paths,
        path if path_exists else canonical,
        target_dir,
        turn_id,
        terminal_payload,
    )
    return archived, all(settlement)


def _revalidate_model_wait_source(paths, request_id, snapshot, report) -> None:
    """在原回合锁内复核执行者、预写证据和原终态，避免给别代提交推断结果。"""
    from .terminal_closeout_intent import read_terminal_closeout

    if report is None:
        raise InterruptedError("model_wait_processing_request_moved")
    if report.load_error is not None:
        raise _ModelWaitRecoveryUnconfirmed("current_processing_record_unreadable")
    fresh = report.payload
    fields = (
        "id", "request_id", "request_fingerprint", "execution_attempt_id", "lease_epoch", "lease_owner",
        "lease_process", "lease_process_identity", "lease_heartbeat_at", "model_wait_closeout",
        "status", "status_phase", "turn_phase", "cancel_requested", "cancel_requested_at", "tool_stop_fence",
        "owner_id", REQUEST_OWNER_KEY, "runtime_authority", "execution_outcome",
    )
    if (fresh.get("id") != request_id
            or any(type(fresh.get(k)) is not type(snapshot.get(k)) or fresh.get(k) != snapshot.get(k) for k in fields)
            or validated_gateway_request_fingerprint(fresh, request_id)
            != validated_gateway_request_fingerprint(snapshot, request_id)
            or fresh.get("terminal_response") is not None or fresh.get("capability_closeout") is not None
            or gateway_terminal_exists(paths, f"{request_id}.json") or read_terminal_closeout(paths, fresh) is not None):
        raise InterruptedError("model_wait_recovery_source_changed")
    _model_wait_recovery_proof(fresh)


# LLM: 只认终态答复的结构化错误码：TURN_RESUME_LIMIT_EXCEEDED 只在启动恢复（提交插话的进程已证明死亡）里产生，所以只有它
#   允许把“已提交、没有确认批次”的插话也收成终态（GuidanceRecovery.settle_dead_turn）。
# 函数用途: 判断这次收口是不是续跑上限收口。
def _limit_closeout(response: object) -> bool:
    return isinstance(response, dict) and response.get("error_code") == TURN_RESUME_LIMIT_ERROR_CODE


# LLM: 运输回合只能收口原 request 邮箱；task 邮箱由精确 task 生命周期对账，不能因同名请求结束而被拒。
#   续跑上限只对原 request 的死亡提交收口，terminalize 和已封存热记录的补交都经这里。
# 函数用途: 按运输回合结束原因结算原请求插话，保留尚在后台工作的持久任务邮箱。
def _settle_turn_guidance(conversation_store: object, turn_id: str, response: object) -> dict:
    recovery = conversation_store.guidance.recovery
    if _limit_closeout(response):
        return recovery.settle_dead_turn(turn_id, target=("request", turn_id))
    return recovery.reject_pending(turn_id, reject_reserved=True, target=("request", turn_id))


# LLM: 续跑上限收口时把插话结算的结构化计数写进答复（guidance_settlement），并按计数换提示句（turn_resume_limit_notice），
#   user_error 和 error 同步改，TUI、IM 公开结果和管理员完整结果三处仍是同一句；不是上限收口时不动答复。调用方负责重新封存。
# 函数用途: 按插话怎么收口，给续跑上限的失败答复配上对应提示和计数，返回答复是否被改动。
def _apply_limit_settlement(response: dict, summary: dict) -> bool:
    if not _limit_closeout(response):
        return False
    # steer_replay_queued / steer_replay_unavailable 是没有入口回执的插话在收口时的两级结局计数：
    #   前者已排成备用下一轮（内容不丢），后者已给用户“请重新发送”的宿主提示。写进答复供 TUI/IM 与测试核对。
    counts = {key: int(summary.get(key) or 0) for key in ("rejected", "released", "consumed", "submitted",
                                                         "dead_submissions", "recorded_in_transcript", "backup_turns", "errors",
                                                         "steer_replay_queued", "steer_replay_unavailable")}
    notice = turn_resume_limit_notice(backup_turns=counts["backup_turns"],
                                      recorded_in_transcript=counts["recorded_in_transcript"])
    response.update({"user_error": notice, "error": notice, "guidance_settlement": counts})
    return True


# LLM: terminalize 在回合锁内、热记录封存之后调用的插话收口（分流见 _settle_turn_guidance）。mutable（有新答复且热记录还在）时把结算失败、坏账数和上限计数写进答复，调用方据返回值重新封存；
#   不可改时只结算、吞掉异常（终态归档才是完成权威，收口失败留给入口对账重试）。
# 函数用途: 结算原插话并保留原改答复语义，供恢复记录实际结算欠账。
def _settle_terminal_guidance(conversation_store: object, turn_id: str, response: dict | None, mutable: bool, *, settlement_observation: list | None = None) -> bool:
    try:
        summary = _settle_turn_guidance(conversation_store, turn_id, response)
    except Exception as exc:
        if settlement_observation is not None:
            settlement_observation.append(False)
        if not mutable:
            return False
        response["input_settlement_error"] = runtime_error_report(exc, context="gateway.terminalize.guidance_settlement")
        return True
    if settlement_observation is not None:
        settlement_observation.append(not summary.get("errors"))
    if not mutable:
        return False
    changed = _apply_limit_settlement(response, summary)
    if summary.get("errors"):
        response["input_settlement_errors"] = int(summary.get("errors") or 0)
        changed = True
    return changed


# LLM: request_id is reused across recovery attempts, so terminal commit must compare the
# immutable attempt id and monotonic epoch observed by the worker that produced the response.
# 函数用途: 在封存答复前确认当前 processing 文件仍属于产出该答复的执行代次。
def _require_expected_gateway_execution_attempt(
    payload: dict,
    request_id: str,
    *,
    expected_execution_attempt_id: str,
    expected_lease_epoch: int,
    expected_lease_heartbeat_at: float | None,
    expected_request_status: str,
    expected_turn_phase: str,
    expected_cancel_requested: bool | None,
) -> None:
    expected_attempt = str(expected_execution_attempt_id or "").strip()
    if expected_attempt and str(payload.get("execution_attempt_id") or "").strip() != expected_attempt:
        raise InterruptedError(
            f"stale gateway execution attempt cannot terminalize request: {request_id}"
        )
    expected_epoch = max(0, int(expected_lease_epoch or 0))
    if expected_epoch and _gateway_lease_epoch(payload) != expected_epoch:
        raise InterruptedError(
            f"stale gateway lease epoch cannot terminalize request: {request_id}"
        )
    if (
        expected_lease_heartbeat_at is not None
        and _gateway_lease_heartbeat(payload) != float(expected_lease_heartbeat_at)
    ):
        raise InterruptedError(
            f"gateway lease changed before terminal recovery: {request_id}"
        )
    expected_status = str(expected_request_status or "").strip()
    if expected_status and str(payload.get("status") or "").strip() != expected_status:
        raise InterruptedError(
            f"gateway request state changed before terminal recovery: {request_id}"
        )
    expected_phase = str(expected_turn_phase or "").strip()
    if expected_phase and str(payload.get("turn_phase") or "open").strip() != expected_phase:
        raise InterruptedError(
            f"gateway turn phase changed before terminal recovery: {request_id}"
        )
    if (
        expected_cancel_requested is not None
        and (payload.get("cancel_requested") is True) is not expected_cancel_requested
    ):
        raise InterruptedError(
            f"gateway cancellation changed before terminal recovery: {request_id}"
        )


# LLM: Chunk data is a repairable terminal projection. The intended stable destination is embedded
# before the canonical terminal commit, while the actual rename happens only after that commit.
# 函数用途: 在封存最终答复前登记流式记录的稳定归档位置，但不提前移动文件。
def _terminal_lease_matches(left, right) -> bool:
    return (
        type(left.get("lease_epoch")) is int and left["lease_epoch"] > 0
        and all(type(left.get(key)) is str and left[key] for key in ("execution_attempt_id", "lease_owner"))
        and all(type(right.get(key)) is type(left[key]) and right[key] == left[key]
                for key in ("execution_attempt_id", "lease_epoch", "lease_owner"))
    )


def _terminal_chunk_target(paths: GatewayPaths, request_id: str, response: dict) -> Path:
    return gateway_terminal_projection_folder(paths, response) / gateway_chunk_path(paths, request_id).name


def _legacy_terminal_diagnostics(paths, request_id, observed, frozen) -> dict:
    """旧终态可以追加已核实的宿主诊断，冻结正文及已有字段仍精确一致。"""
    if paths is None or not isinstance(observed, dict) or not isinstance(frozen, dict):
        return {}
    if observed.get("id") != request_id or frozen.get("id") != request_id:
        return {}
    added = observed.keys() - frozen.keys()
    if not added or not added <= {"chunk_stream_path", "input_settlement_errors"}:
        return {}
    if "chunk_stream_path" in observed:
        target = _terminal_chunk_target(paths, request_id, frozen)
        if observed["chunk_stream_path"] != str(target) or target.is_symlink() or target.parent.is_symlink():
            return {}
    if "input_settlement_errors" in added:
        count = observed["input_settlement_errors"]
        if type(count) is not int or count < 0:
            return {}
    if json.dumps({key: value for key, value in observed.items() if key not in added}, sort_keys=True) != json.dumps(
        frozen, sort_keys=True
    ):
        return {}
    return {key: observed[key] for key in sorted(added)}


def _same_terminal_response(paths, request_id, left, right) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if left == right and json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True):
        return True
    return bool(_legacy_terminal_diagnostics(paths, request_id, left, right)
                or _legacy_terminal_diagnostics(paths, request_id, right, left))


def gateway_terminal_response_projection(paths, request_id, response):
    """流文件位置是由请求和终态目录推导的展示字段。"""
    projection = dict(response)
    projection.pop("chunk_stream_path", None)
    target = _terminal_chunk_target(paths, request_id, response)
    if gateway_record_exists(target):
        projection["chunk_stream_path"] = str(target)
    return projection


def _validated_terminal_chunk_target(paths: GatewayPaths, request_id: str, response: dict) -> Path:
    target = _terminal_chunk_target(paths, request_id, response)
    if "chunk_stream_path" in response and response["chunk_stream_path"] != str(target):
        raise _TerminalAuthorityCorruption("gateway terminal_response.chunk_stream_path has an incorrect target")
    return target


def _unlink_source_chunk_after_commit(source: Path, version) -> None:
    try:
        # 提交期间恢复线程可能又追加了中断事件，只清掉已经入库的那一版。
        if (current := _chunk_path_version(source)) == version:
            source.unlink(missing_ok=True)
        elif current is not None:
            raise BlockingIOError("gateway chunk stream changed before retirement")
    except (OSError, DataCorruptionError) as exc:
        _report_gateway_side_effect_error("retire_gateway_chunk", source.stem, exc)
    release_moved_lock_sidecar(source)


def repair_gateway_chunk_projection(
    paths: GatewayPaths,
    request_id: str,
    terminal_response: dict,
    *,
    turn_locked: bool = False,
) -> Path | None:
    from .stream_writer import close_chunk_stream

    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    source = gateway_chunk_path(paths, request_id)
    target = _validated_terminal_chunk_target(paths, request_id, terminal_response)
    if kept_files.active_ref(target) is not None:
        close_chunk_stream(source)
        if (version := _chunk_path_version(source)) is None:
            return target if kept_files.exists(target) else None
        with _open_chunk_for_compare(source) as handle:
            _require_chunk_descriptor_version(handle, version[1])
            raw = handle.read()
            _require_chunk_descriptor_version(handle, version[1])
        check_io_deadline(deadline)
        existing = kept_files.read_with_stat(target)
        if existing is not None:
            if existing[0] != raw:
                raise DataCorruptionError("gateway chunk projection conflicts with source stream")
        else:
            kept_files.write(target, raw, durable=True)
        kept_files.after_commit(paths.root, lambda: _unlink_source_chunk_after_commit(source, version))
        return target
    source_version, target_version = versions = (_chunk_path_version(source), _chunk_path_version(target))
    if source_version is None:
        _forget_chunk_comparison(source, target)
        if target_version is None:
            return None
        release_moved_lock_sidecar(source)
        return target
    if target_version is not None and not _same_gateway_chunk_file(source, target, versions, deadline):
        raise DataCorruptionError("gateway chunk projection conflicts with source stream")
    # 删除双副本须同时防迟到追加和归档清理；普通移动只与原追加串行。
    check_io_deadline(deadline)
    transition = (gateway_turn_transition(paths, request_id, blocking=deadline is None)
                  if target_version is not None and not turn_locked else nullcontext())
    with transition, locked_json_path(source, blocking=deadline is None):
        _require_chunk_path_versions(source, target, versions)
        check_io_deadline(deadline)
        if target_version is not None:
            source.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
    _forget_chunk_comparison(source, target)
    release_moved_lock_sidecar(source)
    return target


@dataclass(frozen=True, slots=True)
class _ChunkFileVersion:
    identity: tuple[int, int, int, int]
    size: int
    modified: int
    changed: int


def _chunk_file_version(info, changed) -> _ChunkFileVersion:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DataCorruptionError("gateway chunk projection requires a single-link regular file")
    if changed is None:
        raise BlockingIOError("gateway chunk projection file change time is unavailable")
    return _ChunkFileVersion(
        (info.st_dev, info.st_ino, info.st_mode, info.st_nlink), info.st_size, info.st_mtime_ns, changed,
    )


def _chunk_path_version(path: Path) -> tuple[tuple[int, int], _ChunkFileVersion] | None:
    try:
        parent = path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or getattr(parent, "st_file_attributes", 0) & 0x400:
            raise DataCorruptionError("gateway chunk projection requires an ordinary parent directory")
        info, changed = file_identity_snapshot(path)
    except FileNotFoundError:
        return None
    return (parent.st_dev, parent.st_ino), _chunk_file_version(info, changed)


def _require_chunk_path_versions(source, target, versions) -> None:
    if (_chunk_path_version(source), _chunk_path_version(target)) != versions:
        raise BlockingIOError("gateway chunk projection source or destination changed during comparison")


def _require_chunk_descriptor_version(handle, expected) -> None:
    descriptor = handle.fileno()
    info = os.fstat(descriptor)
    if _chunk_file_version(info, file_descriptor_change_ns(descriptor, info)) != expected:
        raise BlockingIOError("gateway chunk projection opened a different file version")


def _open_chunk_for_compare(path):
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    return open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags))


def _forget_chunk_comparison(source, target) -> None:
    with _CHUNK_COMPARE_GATE:
        _CHUNK_COMPARE_PROGRESS.pop((source, target), None)


def _same_gateway_chunk_file(source: Path, target: Path, versions, deadline: float | None) -> bool:
    left_version, right_version = (version[1] for version in versions)
    if left_version.size != right_version.size:
        _forget_chunk_comparison(source, target)
        return False
    key = source, target
    with _CHUNK_COMPARE_GATE:
        cached = _CHUNK_COMPARE_PROGRESS.get(key)
        offset = cached[1] if cached is not None and cached[0] == versions else 0
    matches = True
    deferred = None
    with _open_chunk_for_compare(source) as left, _open_chunk_for_compare(target) as right:
        _require_chunk_descriptor_version(left, left_version)
        _require_chunk_descriptor_version(right, right_version)
        left.seek(offset)
        right.seek(offset)
        try:
            while offset < left_version.size:
                check_io_deadline(deadline)
                length = min(_CHUNK_COMPARE_BLOCK_BYTES, left_version.size - offset)
                block = left.read(length)
                check_io_deadline(deadline)
                if len(block) != length or block != right.read(length):
                    matches = False
                    break
                offset += length
        except BlockingIOError as error:
            deferred = error
        _require_chunk_descriptor_version(left, left_version)
        _require_chunk_descriptor_version(right, right_version)
        _require_chunk_path_versions(source, target, versions)
    if matches and offset and deadline is not None:
        with _CHUNK_COMPARE_GATE:
            current = _CHUNK_COMPARE_PROGRESS.get(key)
            if current is None or current[0] != versions or current[1] < offset:
                _CHUNK_COMPARE_PROGRESS[key] = versions, offset
            _CHUNK_COMPARE_PROGRESS.move_to_end(key)
            if len(_CHUNK_COMPARE_PROGRESS) > _CHUNK_COMPARE_CACHE_MAX_COUNT:
                _CHUNK_COMPARE_PROGRESS.popitem(last=False)
    elif not matches:
        _forget_chunk_comparison(source, target)
    if deferred is not None:
        raise deferred
    return matches


# LLM: This helper is the sole schema builder for a terminal request archive. The complete response
# is embedded as authority; /responses and history are repairable projections after a crash.
# Observed lease failures and total dispatch attempts stay separate in terminal projections.
# 函数用途: 把锁内读取到的最新请求状态和完整最终答复合并成可恢复的终态归档。
def _terminal_gateway_request_payload(
    request_id: str,
    current_payload: dict,
    terminal_response: dict,
) -> dict:
    from .response_renderer import project_gateway_terminal_display

    payload = dict(current_payload) if isinstance(current_payload, dict) else {}
    request_fingerprint = validated_gateway_request_fingerprint(payload, request_id)
    response_id = str(terminal_response.get("id") or "").strip()
    if response_id != request_id:
        raise DataCorruptionError(
            f"gateway terminal response identity conflicts with request: {request_id}"
        )
    if not str(payload.get("request_fingerprint") or "").strip():
        payload["request_fingerprint_migration"] = {
            "schema_version": "gateway_request_fingerprint_migration.v1",
            "decision": "materialized_from_canonical_request_fields",
        }
    status = str(
        terminal_response.get("status")
        or ("done" if terminal_response.get("ok") else "failed")
    )
    payload.update(
        {
            "schema_version": "gateway_terminal_request.v1",
            "id": request_id,
            "request_fingerprint_schema": GATEWAY_REQUEST_FINGERPRINT_SCHEMA,
            "request_fingerprint": request_fingerprint,
            "status": status,
            "turn_phase": "closed",
            "attempts": terminal_response.get("attempts", payload.get("attempts", 0)),
            "processing_failure_count": terminal_response.get(
                "processing_failure_count", _gateway_processing_failure_count(payload)
            ),
            "lease_owner": terminal_response.get(
                "lease_owner", payload.get("lease_owner", "")
            ),
            "lease_started_at": terminal_response.get(
                "lease_started_at", payload.get("lease_started_at", 0)
            ),
            "lease_heartbeat_at": terminal_response.get(
                "lease_heartbeat_at", payload.get("lease_heartbeat_at", 0)
            ),
            "completed_at": terminal_response.get("ended_at", time.time()),
            "ok": bool(terminal_response.get("ok")),
            "error_code": str(terminal_response.get("error_code") or ""),
            "error": str(terminal_response.get("error") or ""),
            "terminal_response": dict(terminal_response),
        }
    )
    if "request_id" in payload:
        payload["request_id"] = request_id
    return project_gateway_terminal_display(payload)


# 函数用途: 从原冻结owner取得会话账，未知保留欠账，不跨用户回落。
def _recovery_conversation_store(agent: SimpleAgent | None, payload: dict, paths, leases) -> object | None:
    from .request_worker import _conversation_store_for_request

    return _conversation_store_for_request(agent, payload, paths, leases)


def _same_managed_recovery_scope(left: dict, right: dict) -> bool:
    return (left.get(MANAGED_BUSINESS_INGRESS_KEY) == right.get(MANAGED_BUSINESS_INGRESS_KEY)
            and frozen_request_owner(left) == frozen_request_owner(right))


# 只有当前执行者能让出本请求；回合锁及精确租约 CAS 保护 processing 到 pending 的移动。
# 函数用途: 将已经让出执行的原请求按结构化到期时间回到同一队列，不把陈旧回执当恢复许可。
_HISTORY_PREPARATION_EPISODE_SCHEMA = "gateway_history_preparation_episode.v1"
# 领取对话请求前整理历史失败后允许尝试的次数上限。
_HISTORY_PREPARATION_RETRY_LIMIT = 16
# 该对话请求的历史准备阶段发生暂时故障时允许继续重试的总时间。
_HISTORY_PREPARATION_RETRY_SECONDS = 30.0


def history_preparation_waiting(payload) -> bool:
    episode = payload.get("history_preparation_episode")
    return isinstance(episode, dict) and episode.get("status") == "waiting"


def _history_revision_valid(revision) -> bool:
    return (
        isinstance(revision, list) and len(revision) == 2
        and all(part is None or (isinstance(part, list) and len(part) == 6
                                and all(type(value) is int for value in part)) for part in revision)
    )


def _history_preparation_episode(fresh, claim, current, progress):
    from uuid import uuid4

    thread_id = progress.get("thread_id")
    binding = fresh.get("conversation_claim")
    bound_thread_id = binding.get("thread_id") if isinstance(binding, dict) else None
    if thread_id is None:
        thread_id = bound_thread_id
    if (not isinstance(thread_id, str) or not thread_id.strip()
            or bound_thread_id is not None and thread_id != bound_thread_id):
        raise DataCorruptionError("history preparation observation thread differs from conversation claim")
    current = {} if current is None else current
    if (not isinstance(current, dict) or (current and (
            current.get("schema_version") != _HISTORY_PREPARATION_EPISODE_SCHEMA
            or current.get("request_id") != claim.request_id or current.get("thread_id") not in (None, thread_id)))):
        raise DataCorruptionError("history preparation observation changed request or thread identity")
    required = progress.get("required_revision")
    if required is None:
        required = current.get("required_revision")
    if required is not None and not _history_revision_valid(required):
        raise DataCorruptionError("invalid history preparation required_revision")
    wait_generation = current.get("wait_generation", 0)
    if type(wait_generation) is not int or wait_generation < 0:
        raise DataCorruptionError("invalid history preparation wait_generation")
    return {"schema_version": _HISTORY_PREPARATION_EPISODE_SCHEMA, "request_id": claim.request_id,
            "episode_id": current.get("episode_id") or uuid4().hex, "thread_id": thread_id,
            "status": "waiting", "required_revision": required,
            "wait_generation": wait_generation + 1, "error_code": progress.get("error_code")}


def _freeze_history_preparation_owner(payload, progress) -> dict:
    """以当前已认证的原执行 owner 固定旧文件入口的冷恢复归属。"""
    from ..user_space.owner_resolver import owner_identity_from_owner_id
    from .request_owner_binding import REQUEST_OWNER_KEY, frozen_request_owner

    owner_id = progress.get("owner_id")
    if owner_id is None:
        return payload
    try:
        owner = owner_identity_from_owner_id(owner_id)
    except (TypeError, ValueError) as error:
        raise DataCorruptionError("history preparation owner_id is not a canonical owner identity") from error
    frozen = frozen_request_owner(payload)
    metadata = payload.get("metadata")
    ingress = metadata.get(REQUEST_OWNER_KEY) if isinstance(metadata, dict) else None
    encoded = asdict(owner)
    if ((frozen is not None and frozen != owner) or (ingress is not None and ingress != encoded)
            or payload.get("owner_id") not in (None, "", owner_id)):
        raise DataCorruptionError("history preparation owner differs from original request owner")
    return dict(payload, **{REQUEST_OWNER_KEY: encoded, "owner_id": owner_id})


def rearm_history_preparation(paths, pending_path, *, episode_id, proof) -> bool:
    """只有同一等待代次的已核历史覆盖或确定失败可重新排入原请求。"""
    from ..user_space.owner_resolver import owner_identity_from_owner_id
    from .request_owner_binding import frozen_request_owner

    request_id = pending_path.stem
    if (pending_path != paths.inbox / f"{request_id}.json" or not isinstance(episode_id, str)
            or not episode_id or not isinstance(proof, dict) or proof.get("episode_id") != episode_id):
        return False
    status = proof.get("status")
    required = proof.get("required_revision")
    covered = proof.get("covered_revision")
    code = proof.get("error_code")
    if status == "ready":
        if not _history_revision_valid(required) or not _history_revision_valid(covered) or covered != required:
            return False
    elif status != "failed" or not isinstance(code, str) or not code or len(code) > 128:
        return False
    owner_id = proof.get("owner_id")
    try:
        proven_owner = owner_identity_from_owner_id(owner_id)
    except (TypeError, ValueError):
        return False
    generation = proof.get("wait_generation")
    waiting_revision = proof.get("waiting_required_revision")
    if (type(generation) is not int or generation <= 0 or "waiting_required_revision" not in proof
            or (waiting_revision is not None and not _history_revision_valid(waiting_revision))
            or not proof.get("thread_id")):
        return False
    try:
        with gateway_turn_transition(paths, request_id, blocking=False):
            report = read_json_file_report(pending_path, blocking=False, context="gateway.history_preparation.rearm")
            current = report.payload
            if (report.load_error is not None or report.lock_busy or current.get("id") != request_id
                    or current.get("status") != "pending" or current.get("cancel_requested")
                    or not history_preparation_waiting(current)
                    or gateway_record_exists(paths.processing / pending_path.name)
                    or gateway_terminal_exists(paths, pending_path.name)):
                return False
            require_standalone_request(current)
            episode = current["history_preparation_episode"]
            if (episode.get("schema_version") != _HISTORY_PREPARATION_EPISODE_SCHEMA
                    or episode.get("request_id") != request_id or episode.get("episode_id") != episode_id
                    or episode.get("thread_id") != proof["thread_id"] or episode.get("wait_generation") != generation
                    or episode.get("required_revision") != waiting_revision
                    or current.get("owner_id") != owner_id or frozen_request_owner(current) != proven_owner):
                return False
            validated_gateway_request_fingerprint(current, request_id)
            observation = {"status": status, "wait_generation": generation}
            if status == "failed":
                observation["error_code"] = code
            else:
                observation["covered_revision"] = covered
            updated = dict(episode, status="active", last_observation=observation)
            if status == "ready":
                updated["required_revision"] = required
            write_json_file_atomic(pending_path, dict(current, history_preparation_episode=updated,
                                                      not_before_at=time.time()),
                                   blocking=False, durability="state")
    except BlockingIOError:
        return False
    from .request_event_hub import notify_request_written

    notify_request_written(paths, pending_path)
    return True


def acknowledge_history_preparation(paths, claim, *, proof) -> bool:
    """会话 lane 内已验证的历史覆盖可结束原请求的准备期。"""
    from .request_binding import GatewayActiveTurnTransition

    if (claim.path != paths.processing / f"{claim.request_id}.json" or not isinstance(proof, dict)
            or proof.get("status") != "ready" or not _history_revision_valid(proof.get("required_revision"))
            or not _history_revision_valid(proof.get("covered_revision"))
            or proof["required_revision"] != proof["covered_revision"]):
        return False
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    try:
        with transition.scope("acknowledge") as current:
            if current.get("lease_epoch") != claim.lease_epoch or current.get("lease_owner") != claim.lease_owner:
                return False
            episode = current.get("history_preparation_episode")
            binding = current.get("conversation_claim")
            thread_id = proof.get("thread_id")
            if (not isinstance(thread_id, str) or not thread_id or not isinstance(binding, dict)
                    or binding.get("thread_id") != thread_id or (episode is not None and (
                        not isinstance(episode, dict) or episode.get("request_id") != claim.request_id
                        or episode.get("thread_id") not in (None, thread_id)))):
                return False
            updated = dict(current)
            for field in ("history_preparation_episode", "history_preparation_retry_count",
                          "history_preparation_first_deferred_at"):
                updated.pop(field, None)
            if updated != current:
                write_json_file_atomic(claim.path, updated, durability="state")
            return True
    except InterruptedError:
        return False


def requeue_current_processing_request(paths, claim, transition, *, not_before_at=None, preserve_priority=False,
                                       deferred_reason="", conversation_store=None, preserve_pin_identity=False,
                                       history_retry_limit=0, lane_deferred=False, history_preparation=None):
    from .queue_service import GatewayClaim
    from .request_binding import GatewayActiveTurnTransition

    if (type(claim) is not GatewayClaim or type(transition) is not GatewayActiveTurnTransition
            or claim.path != paths.processing / (claim.request_id + ".json")
            or transition.request_path != claim.path or transition.request_id != claim.request_id
            or transition.execution_attempt_id != claim.execution_attempt_id
            or (not_before_at is None and history_preparation is None)
            or (not_before_at is not None and (type(not_before_at) not in (int, float)
                or not math.isfinite(not_before_at) or not_before_at < time.time()))
            or type(preserve_priority) is not bool
            or not isinstance(deferred_reason, str) or len(deferred_reason) > 128
            or type(history_retry_limit) is not int or history_retry_limit < 0):
        raise DataCorruptionError("current processing requeue identity is invalid")
    if history_preparation is not None and not history_retry_limit:
        history_retry_limit = _HISTORY_PREPARATION_RETRY_LIMIT
    return transition("requeue", lambda: _requeue_current_processing_locked(paths, claim, not_before_at,
        preserve_priority=preserve_priority, deferred_reason=deferred_reason, conversation_store=conversation_store,
        preserve_pin_identity=preserve_pin_identity, history_retry_limit=history_retry_limit, lane_deferred=lane_deferred, history_preparation=history_preparation))



# 回合锁内再次核对完整租约，防止覆盖 pending 或已归档的请求。
# 函数用途: 在精确执行代次仍一致时更新原运输状态并移动回pending。
def _requeue_current_processing_locked(paths, claim, not_before_at, *, preserve_priority=False, deferred_reason="", conversation_store=None, preserve_pin_identity=False, history_retry_limit=0, lane_deferred=False, history_preparation=None):
    report = read_json_file_report(claim.path, context="gateway.recovery.current_requeue.read")
    fresh = report.payload
    if (report.load_error is not None or fresh.get("id") != claim.request_id
            or fresh.get("status") != "processing" or fresh.get("execution_attempt_id") != claim.execution_attempt_id
            or fresh.get("lease_epoch") != claim.lease_epoch or fresh.get("lease_owner") != claim.lease_owner):
        raise DataCorruptionError("current processing requeue lease changed")
    require_standalone_request(fresh)
    outcome = fresh.get("execution_outcome")
    if isinstance(outcome, dict) and outcome.get("status") == "unknown":
        return False
    target = paths.inbox / claim.path.name
    # 终态未知沿原异常路径保留当前执行记录，不能重排同一请求。
    if gateway_record_exists(target) or gateway_terminal_exists(paths, claim.path.name):
        raise DataCorruptionError("current processing requeue target already exists")
    history_count = fresh.get("history_preparation_retry_count", 0)
    history_episode = fresh.get("history_preparation_episode")
    if history_retry_limit:
        if type(history_count) is not int or history_count < 0:
            raise DataCorruptionError("invalid history_preparation_retry_count")
        history_first = fresh.get("history_preparation_first_deferred_at", time.time())
        if type(history_first) not in (int, float) or not math.isfinite(history_first) or history_first <= 0:
            raise DataCorruptionError("invalid history_preparation_first_deferred_at")
        if history_preparation is not None and not isinstance(history_preparation, dict):
            raise DataCorruptionError("invalid history preparation observation")
        if history_preparation is not None and history_preparation.get("status") == "failed":
            return False
        if history_preparation is None:
            if (history_count >= history_retry_limit
                    or not_before_at >= history_first + _HISTORY_PREPARATION_RETRY_SECONDS):
                return False
        else:
            # 有明确依赖时第一片就停放，不靠反复认领来探测进度。只有原代次的覆盖证明可重发。
            history_episode = _history_preparation_episode(fresh, claim, history_episode, history_preparation)
            fresh = _freeze_history_preparation_owner(fresh, history_preparation)
            not_before_at = 0.0
    retain_recovery_authority = False
    recovery = fresh.get("active_turn_recovery")
    if ((history_retry_limit or lane_deferred) and isinstance(recovery, dict)
            and recovery.get("cause") in ("provider_transient_resume", "gateway_restart",
                                         GATEWAY_SAFE_RESTART_CAUSE, "processing_lease_expired")
            and fresh.get("runtime_authority") is not None):
        from .request_binding import gateway_runtime_authority, gateway_runtime_recovery_predecessor
        from .request_errors import (
            ConversationPersistenceError,
            GatewayHistoryRecoveryProofUnavailable,
        )

        try:
            authority = gateway_runtime_authority(fresh, claim.request_id)
        except ConversationPersistenceError as error:
            raise GatewayHistoryRecoveryProofUnavailable(str(error)) from error
        predecessor = gateway_runtime_recovery_predecessor(fresh, claim.request_id)
        binding = fresh.get("conversation_claim")
        if (not predecessor or predecessor["lease_epoch"] >= claim.lease_epoch
                or authority["gateway_execution_attempt_id"] != predecessor["execution_attempt_id"]
                or (conversation_store is None and not lane_deferred) or not isinstance(binding, dict)
                or binding.get("schema_version") != "gateway_conversation_claim.v1"
                or binding.get("request_id") != claim.request_id or binding.get("task_id") != f"gateway:{claim.request_id}"
                or not isinstance(binding.get("thread_id"), str) or not binding["thread_id"].strip()):
            raise GatewayHistoryRecoveryProofUnavailable("原回合的执行代次、运行身份或会话绑定无法核对。")
        # 历史准备尚未创建新的 RuntimeDB 执行，只更换运输租约。保留原运行和原线程见证。
        retain_recovery_authority = True
        preserve_pin_identity = preserve_pin_identity or bool(history_retry_limit)
    if conversation_store is not None:
        # ask 的 pinned lane 原由终态收尾；准备回队先按原thread/task绑定释放，不能只删引用让下一片等待TTL。
        _finish_gateway_conversation_claim(fresh, claim.request_id, conversation_store, release_pin=False)
    requeued = dict(fresh, status="pending", not_before_at=not_before_at)
    if history_retry_limit:
        requeued["history_preparation_retry_count"] = min(history_count + 1, history_retry_limit)
        requeued["history_preparation_first_deferred_at"] = history_first
        if history_episode is not None:
            requeued["history_preparation_episode"] = history_episode
    if not preserve_priority:
        requeued.update(priority="background", requeued_at=time.time())
    else:
        requeued["deferred_at"] = time.time()
    if deferred_reason:
        requeued["deferred_reason"] = deferred_reason
    if preserve_pin_identity:
        # 未开工的让槽只保留准入代次，不授予已接收用户输入的恢复语义。
        requeued["pending_admission_attempt"] = {
            "request_id": claim.request_id, "execution_attempt_id": claim.execution_attempt_id,
            "lease_epoch": claim.lease_epoch,
        }
    else:
        requeued.pop("pending_admission_attempt", None)
    _clear_processing_lease(requeued)
    requeued.pop("turn_phase", None)
    if not retain_recovery_authority:
        requeued.pop("runtime_authority", None)
        binding = fresh.get("conversation_claim")
        observed_thread = history_episode.get("thread_id") if history_episode is not None else None
        if not observed_thread or binding != {
            "schema_version": "gateway_conversation_claim.v1",
            "request_id": claim.request_id, "task_id": f"gateway:{claim.request_id}",
            "thread_id": observed_thread,
        }:
            requeued.pop("conversation_claim", None)
    _publish_pending_retry(paths, claim.path, target, requeued)
    from .request_worker import pin_gateway_conversation, release_gateway_conversation_pin

    # 与入队发表共用原 T。排队停止只能在看见这份确切身份后解除钉住。
    if preserve_pin_identity:
        thread_id = fresh["conversation_claim"]["thread_id"] if retain_recovery_authority else ""
        pin_gateway_conversation(requeued, claim.request_id, thread_id=thread_id)
    elif conversation_store is not None:
        release_gateway_conversation_pin(fresh, claim.request_id)
    return True



# 回合锁内核对 attempt、epoch 与心跳，先释放旧 guidance，再写请求并归队。
def _requeue_stale_processing_locked(paths, request_path, payload, context, leases, managed_store):
    request_id = request_path.stem
    fresh = _fresh_matching_stale_payload(request_path, payload, context)
    if fresh is None:
        return ""
    if _processing_terminal_exists(paths, request_path, fresh):
        if context.startup and not context.wait_for_terminal_turn:
            raise BlockingIOError("原回合已发表终态，留给同一启动恢复核对")
        return ""
    if (fresh.get("cancel_requested") is True or fresh.get("tool_stop_fence")
            or any(fresh.get(k) != payload.get(k) for k in (
                "model_wait_closeout", "runtime_authority", "conversation_claim", "turn_phase",
                "lease_owner", "lease_process_identity", "owner_id", REQUEST_OWNER_KEY,
            )) or validated_gateway_request_fingerprint(fresh, request_id)
            != validated_gateway_request_fingerprint(payload, request_id)):
        # 取消或更换车道与预检交错，不得把旧判断带给新记录。
        return ""
    dead_attempt_id = str(fresh.get("execution_attempt_id") or "").strip()
    if MANAGED_BUSINESS_INGRESS_KEY in fresh or MANAGED_BUSINESS_INGRESS_KEY in payload:
        conversation_store = managed_store if _same_managed_recovery_scope(fresh, payload) else None
    else:
        conversation_store = _recovery_conversation_store(context.agent, fresh, paths, leases)
    if context.startup and conversation_store is not None:
        conversation_store.guidance.recovery.release_dead_turn(request_id)
    else:
        _release_dead_attempt_guidance(conversation_store, request_id, dead_attempt_id=dead_attempt_id)
    requeued = dict(fresh)
    had_wait = requeued.pop("model_wait_closeout", None) is not None
    # 恢复标志只证明同一请求的交接；原有委托、工作区和插件授权另走正常核验。
    requeued.pop("restart_read_only", None)
    if (had_wait or requeued.get("interruption_reason") == "gateway_shutdown") and requeued.get("status_phase") == "closing":
        # 停机中断时写下的“正在关闭”展示随原等待检查点一并撤下，续跑请求不再显示关闭中。
        requeued.pop("status_phase", None)
        requeued.pop("status_message", None)
    if context.startup and not context.planned_restart:
        due = max(context.now + 10, _valid_provider_retry_time(fresh.get("not_before_at")))
        _, deadline_at = provider_retry_recovery_times(fresh)
        requeued["not_before_at"] = min(due, deadline_at) if deadline_at else due
    requeued.update(
        {
            "status": "pending",
            "priority": "recovery",
            "requeued_at": context.now,
            "processing_failure_count": (
                _gateway_processing_failure_count(fresh) + (0 if context.startup else 1)
            ),
            "active_turn_recovery": _active_turn_recovery_marker(request_id, dead_attempt_id, fresh, context),
            "last_error": (
                "gateway restarted before request completed"
                if context.startup
                else f"gateway processing timeout after {context.timeout_seconds}s"
            ),
        }
    )
    _remember_restart_lane(fresh, requeued["active_turn_recovery"], conversation_store)
    _clear_processing_lease(requeued)
    _publish_pending_retry(paths, request_path, paths.inbox / request_path.name, requeued)
    return "requeued"



def _settle_committed_terminal(paths, path, payload, context):
    options = {} if context.projection_version is None else {"projection_version": context.projection_version}
    return _recover_committed_terminal_processing(
        paths, path, path.stem, payload=payload, agent=context.agent, wait_for_turn=context.wait_for_terminal_turn,
        **options,
    )



# 函数用途: 退出原回合锁后结算原非空输入回执，返回是否全部结清；不重放模型或改canonical答复。
def _settle_terminal_inputs(paths, turn_id, conversation_store, settlement_ok) -> bool:
    from .input_delivery_service import settle_gateway_inputs_for_turn

    try:
        summary = settle_gateway_inputs_for_turn(
            paths, target_turn_id=turn_id, conversation_store=conversation_store,
        )
    except DERIVED_RECORD_ERRORS:  # keep: 回合答复已经落定，没结清的输入回执记为欠账，由恢复车道补结
        return False
    return settlement_ok and not summary.get("errors")


# LLM: 原投影marker只保存补交欠账提示，不创建第二完成/执行权威。后续展示写入不得清掉它。
# 函数用途: 后面没有紧接着写完成标记的入口，单独把输入结算结果记进投影marker。
def _record_terminal_settlement(paths, turn_id, settlement_ok) -> None:
    marker = _terminal_projection_marker_path(paths, turn_id)
    try:
        _update_terminal_marker(marker, lambda current: {**current, "settlement_pending": not settlement_ok},
                                deadline=gateway_cleanup_deadline())
    except (json.JSONDecodeError, UnicodeDecodeError):  # keep: 标记半写时不在输入车道重签凭证，规范终态恢复后重新结算
        return



# 只读规范答复重建展示，投影不改变终态权威。
#   S5-1c：本段之前原owner已试过能力收口，marker带 closeout_retry，未确认时按次数停放而不是每拍重结算。
# 函数用途: 在真实metadata区间补齐chunk/response/history和幂等投影marker。
def _project_recovered_terminal_response(paths, turn_id, settlement_ok):
    report = read_json_file_report(paths.terminal / (turn_id + ".json"), context="gateway.recovery.post.canonical")
    response = report.payload.get("terminal_response")
    if report.load_error is not None or not isinstance(response, dict):
        raise DataCorruptionError("canonical recovery response is unavailable")
    repair_gateway_chunk_projection(paths, turn_id, response, turn_locked=True)
    projection = gateway_terminal_response_projection(paths, turn_id, response)
    publish_terminal_response_projection(paths, turn_id, projection)
    append_gateway_history_once(paths, projection)
    mark_gateway_terminal_projection_complete(paths, turn_id, response, settlement_pending=not settlement_ok,
                                              closeout_retry=True)



# 函数用途: 返回原结算实际结果供投影记欠账，失败不重做模型或更换owner。
def _settle_recovered_guidance(request_id, terminal_payload, terminal_response, conversation_store, canonical_committed,
                               *, retained=False):
    settlement_ok = True
    immutable_response = retained or canonical_committed or terminal_payload.get("capability_closeout") is not None
    if conversation_store is not None:
        try:
            mailbox_summary = _settle_turn_guidance(conversation_store, request_id, terminal_response)
            settlement_ok = not mailbox_summary.get("errors")
            if not immutable_response:
                _apply_limit_settlement(terminal_response, mailbox_summary)
            if mailbox_summary.get("errors") and not immutable_response:
                terminal_response["input_settlement_errors"] = int(
                    mailbox_summary.get("errors") or 0
                )
                terminal_payload = _terminal_gateway_request_payload(
                    request_id,
                    terminal_payload,
                    terminal_response,
                )
        except Exception as exc:
            if gateway_cleanup_deadline() is not None and _retryable_recovery_io(exc):
                raise
            settlement_ok = False
            if immutable_response:
                _report_gateway_side_effect_error(
                    "gateway_recovery_guidance_settlement",
                    request_id,
                    exc,
                )
            else:
                terminal_response["input_settlement_error"] = runtime_error_report(
                    exc,
                    context="gateway.recovery.guidance_settlement",
                )
                terminal_payload = _terminal_gateway_request_payload(
                    request_id,
                    terminal_payload,
                    terminal_response,
                )
    return terminal_payload, settlement_ok


# 核对原终态的请求指纹及答复身份，展示投影不能证明提交。
# 函数用途: 原终态已提交但后段补交失败时，保留故障和欠账并准确计数，避免假称没有完成任何提交。
def _recovery_failure_observation(paths, request_path, payload, error):
    report = runtime_error_report(error, context="gateway.recovery.request")
    report["path"] = str(request_path)
    if isinstance(error, (StandaloneSourceUnproven, _TerminalAuthorityCorruption)):
        return "", report
    try:
        canonical_path = paths.terminal / request_path.name
        # 终态未知只保留原错误报告，不据此重排或推断已经完成。
        if not gateway_terminal_exists(paths, canonical_path.name):
            return "", report
        canonical = read_json_file_report(canonical_path, context="gateway.recovery.failure.canonical")
        row = canonical.payload
        response = row.get("terminal_response")
        if (
            canonical.load_error is not None
            or row.get("schema_version") != "gateway_terminal_request.v1"
            or row.get("turn_phase") != "closed"
            or not isinstance(response, dict)
            or response.get("id") != request_path.stem
            or type(response.get("ok")) is not bool
            or row.get("ok") is not response["ok"]
            or not _same_gateway_request_identity(payload, row, request_id=request_path.stem)
        ):
            return "", report
        _validated_terminal_chunk_target(paths, request_path.stem, response)
        _validated_capability_closeout(row, paths=paths)
        marker_path = _terminal_projection_marker_path(paths, request_path.stem)
        marker = (
            read_json_file_report(marker_path, context="gateway.recovery.failure.marker")
            if gateway_record_exists(marker_path)
            else None
        )
        report["terminal_committed"] = True
        pending = marker.payload.get("settlement_pending") if marker is not None and marker.load_error is None else None
        # 旧 marker 可以保留待结提示；只有当前三份文件的完成标记能报告已结算。
        report["settlement_pending"] = None
        if pending is True:
            report["settlement_pending"] = True
        elif pending is False and _terminal_projection_marker_matches(paths, canonical_path, marker_report=marker):
            report["settlement_pending"] = False
        return (
            "failed" if row.get("status") == "failed" and response["ok"] is False else "archived"
        ), report
    except (OSError, DataCorruptionError):
        # 观测读取失败不替换原故障，也不能据不完整事实计数、结算或释放资源。
        return "", report
