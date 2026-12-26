# LLM: 原审批债务及其真实outer异常链只同对象运输和严格核收；finish在原native活except内执行，普通同码不升级，物理未知优先，不以清理完成签发终态或释放资源。
# LLM: 本模块负责 Gateway 请求入队、claim 和 worker 调度；文件 payload 的会话身份与客户端能力必须保持结构化且可审计。
#   pending缓存仅复用原字节确认过的读取副本，不授claim/更新权；terminal等待按单调钟预算退避，不缓存时间决策。
# 原runner Thread只凭native异常/Context原锚点观察同claim未知，无Call id；失活后只保留既存诊断，不新增终态或释放。
#   owner 解析另认已用管理员密码绑定的 IM 私聊，判据只有结构化渠道身份与绑定表的精确匹配。
#   SQLite复用仅在已解析owner的请求范围内启用，结束时回收，不改变独立事务和终态提交。
#   Call/心跳停止未知只在活原claim记录既有unknown；退出后保留原P3，不从marker/晚到异常签发新来源或终态。
#   普通owner解析原子取得租用；仅业务前瞬时容量不足沿同T/P5及claim CAS回队，业务后异常不重放。
# 模块用途: 接收 Gateway 请求、写入队列并驱动后台 worker 可靠处理。

from __future__ import annotations

"""Request execution and handling for gateway.

Only normalized ordinary prompts and typed task-command payloads may enter the
file queue. Any slash command that bypasses HTTP/CLI dispatch fails closed before
the worker creates a model turn.
"""

import copy
import hashlib
import json
import logging
import math
import os
import stat
import threading
import time
import uuid
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from itertools import chain, repeat
from pathlib import Path
from sqlite3 import Error as SQLiteError
from types import SimpleNamespace
from typing import TYPE_CHECKING

from .. import owner_scoped_pool
from ..common import owner_write_errors
from ..common.continuation import finish_immediate_steps
from ..common.fast_dataclass import fast_frozen, fast_replace
from ..common.memory_headroom import memory_gate_for_new_work, refresh_memory_admission_gate
from ..concurrency.interrupt import register_interruptible
from ..concurrency.work_item_pool import MODEL_CALL_POOL, TOOL_WAIT_POOL, ParkedFutureGroup
from ..conversation import agent_activity, agent_tool_approval, conversation_actor, run_claim
from ..conversation.agent_tool_approval import (
    ApprovalRetirementUnconfirmedError,
    approval_retirement_request_observation,
)
from ..conversation.background_shutdown import SHUTDOWN_WAIT_SECONDS
from ..conversation.control_commands import (
    conversation_request_interrupt_name,
)
from ..conversation.conversation_actor import ActorCurrency, Admit, TurnFinished
from ..conversation.run_claim import ConversationLaneDeferred
from ..io.sqlite_scope import (
    sqlite_connection_reuse,
    sqlite_connection_scope,
    sqlite_lane_read_scope,
    sqlite_request_scope,
)
from ..io.verified_read_cache import registry_directory_key
from ..observability import health_metrics
from ..observability.concurrency_metrics import (
    gateway_admission_blocked_set,
    gateway_inflight,
    gateway_worker_busy,
    record_gateway_queue_wait,
)
from ..owner_scoped_pool import PoolCapacityExceededError
from ..plugin_host import errors as worker_errors
from ..runtime_db.recovery_guard import sqlite_wakeup
from ..runtime_db.repository import request_stage_timing_scope
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..settings.defaults import config_value_or_default, default_config_int
from ..user_space import (
    admin_channel_identity,
    admin_password,
    approval_mode,
    kept_files,
    managed_owner_generation,
    owner_access,
    owner_resolver,
)
from ..user_space import owner_epoch as worker_owner_epoch
from ..user_space.owner_epoch import request_epoch_scope, require_current
from ..user_space.owner_resolver import (
    OwnerIdentity,
    owner_identity_from_config,
    owner_identity_from_owner_id,
)
from ..user_space.storage_migration import foreground_activity
from . import (
    input_delivery_service,
    io,
    managed_owner_runtime,
    managed_portal,
    queue_service,
    queued_steer_expiry,
    recovery,
    recovery_pending_index,
    request_binding,
    request_context,
    request_errors,
    request_event_hub,
    request_execution,
    request_timeline,
    terminal_closeout_due,
    terminal_closeout_intent,
)
from . import logging as side_effect_logging
from .gateway_history_index import GatewayHistoryIndex
from .inbox_fairness import GatewayLaneFairness, gateway_inbox_owner
from .io import (
    GatewayLockDeadlineExpired,
    append_gateway_history_once,
    gateway_cleanup_deadline,
    gateway_record_exists,
    gateway_record_mtime,
    gateway_request_deadline_scope,
    gateway_request_fingerprint,
    read_json_file_report,
    try_gateway_turn_transition,
    update_json_file_atomic,
    write_json_file_atomic,
)
from .owner_retention import gateway_terminal_exists
from .paths import GatewayPaths, gateway_paths_from_root
from .queue_service import (
    GatewayClaim,
    archive_request,
    claim_request,
    ensure_gateway_folders,
)
from .recovery import (
    GATEWAY_SAFE_RESTART_CAUSE,
    _recovery_first_eligible_at,
    gateway_request_attempts,
    gateway_terminal_projection_folder,
)
from .request_binding import (
    flush_gateway_request_stages,
    gateway_turn_transition,
    note_gateway_request_stage,
)
from .request_client import GatewayAskParams as GatewayAskParams
from .request_client import submit_gateway_ask as submit_gateway_ask
from .request_context import MANAGED_BUSINESS_INGRESS_KEY
from .request_errors import (
    GatewayHistoryPreparationPending,
    GatewayHistoryRecoveryProofUnavailable,
    gateway_owner_scope_error_response,
    gateway_request_identity_error_response,
    gateway_request_load_error_response,
    gateway_request_processing_state_error_response,
    gateway_unhandled_worker_error_response,
)
from .request_execution import (
    GatewayProjectionReadDeferred,
    _apply_cancelled_gateway_response,
    _build_gateway_response_base,
    _GatewayResponseBaseContext,
    _handle_gateway_request,
    _handle_gateway_request_steps,
)
from .request_owner_binding import (
    _BASE_OWNER_CHANNELS,
    REQUEST_OWNER_KEY,
    _admin_channel_identity_enabled_for_config,
    _admin_channel_identity_from_config,
    frozen_request_owner,
    private_channel_identity,
)
from .request_owner_binding import (
    admin_channel_identity_for_request as admin_channel_identity_for_request,
)
from .request_ready_index import (
    READY_HINT_LIMIT,
    PendingReadyRecheck,
    ReadyConversationPin,
    ReadySelection,
    is_inbox_managed_clean,
    is_inbox_writer_active,
    move_pending_request,
    note_external_inbox_change,
    payload_provider_backoff_fields,
    reconcile_ready_slice,
    select_ready_requests,
)
from .response_renderer import read_gateway_terminal_response_file
from .restart_service import RESTART_DRAIN_HOLD_REASON, restart_draining
from .standalone_sources import StandaloneSourceUnproven, require_standalone_request

if TYPE_CHECKING:
    from ..core import SimpleAgent


# 旧扫描缓存已移除，以下三个预算随共享常量目录统一退役。
# 同时限制条目和保留的原JSON字节，避免多个队列或文件版本使缓存无界增长。
_PENDING_SCAN_CACHE_MAX_ENTRIES = 1024
# pending队列扫描缓存允许占用的最大总字节数
_PENDING_SCAN_CACHE_MAX_BYTES = 4 * 1024 * 1024
# 单个pending请求文件允许进入扫描缓存的最大字节数
_PENDING_SCAN_CACHE_MAX_FILE_BYTES = 65536
_WAIT_POLL_STEPS_SECONDS: tuple[float, ...] = (0.02, 0.05, 0.1, 0.2)
# 派发线程对单个候选记录首把锁的最长等待秒数（L02：记录忙就延后到下一轮，不挡其他 owner）。
GATEWAY_DISPATCH_LOCK_WAIT_SECONDS = 0.01
# 到期可运行的恢复请求等待超过该秒数后按原进队时间与新请求同级竞争（L04 老化）。
GATEWAY_RECOVERY_AGING_SECONDS = 30.0
# 每轮派发扫描每个 owner 最多提升的到期恢复请求数（L04 owner 公平份额）。
GATEWAY_RECOVERY_SHARE_PER_OWNER_COUNT = 1
# 取得车道前让出的请求回队后最早再派发的延迟秒数（L01）；同会话由钉住保序，这里只避免空转重领。
GATEWAY_LANE_DEFER_SECONDS = 1.0


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class _ClaimedGatewayRequestContext:
    agent: SimpleAgent
    processing_path: Path
    request_payload: dict
    request_id: str
    worker_id: str
    owner_epoch: int = 0


_CONVERSATION_CONTEXT_LOCK = threading.Lock()
_CONVERSATION_CONTEXTS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_CLAIM_EPOCH_LOCK = threading.Lock()
_CLAIM_EPOCHS: dict[tuple, tuple] = {}


@dataclass(eq=False)
class _GatewayConversationContext:
    scheduler: object
    config: object


def gateway_conversation_scheduler(paths, agent=None):
    """同一 Gateway 根只在组合时读一次worker数，弱注册表不延长宿主寿命。"""
    key = (os.getpid(), str(registry_directory_key(paths.root)))
    with _CONVERSATION_CONTEXT_LOCK:
        context = _CONVERSATION_CONTEXTS.get(key)
        if context is None and agent is not None:

            config = getattr(agent, "config", None)
            workers = int(getattr(config, "conversation_actor_workers", 0) or 0)
            scheduler = conversation_actor.ActorScheduler(workers=workers) if workers > 0 else None
            context = _GatewayConversationContext(scheduler, config)
            contexts = getattr(agent, "_gateway_conversation_contexts", None)
            if contexts is None:
                contexts = agent._gateway_conversation_contexts = {}
            contexts[key] = context
            _CONVERSATION_CONTEXTS[key] = context
            if scheduler is not None:
                weakref.finalize(context, scheduler.close)
        return context.scheduler if context is not None else None


def _claim_epoch_key(path, request_id, attempt_id):
    return os.getpid(), str(path.absolute()), request_id, attempt_id


def _stamp_claim_owner_epoch(agent, processing_path, payload, attempt_id):
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if repo is None:
        return None
    stamp = worker_owner_epoch.ensure_process_owner_epoch_activated(repo)
    config = getattr(agent, "config", None)
    storage = getattr(getattr(agent, "conversation_store", None), "storage", None)
    if storage is not None:
        storage.owner_epoch_repository, storage.owner_epoch_config = repo, config
    binding = (repo, stamp, config)
    with _CLAIM_EPOCH_LOCK:
        _CLAIM_EPOCHS[_claim_epoch_key(processing_path, str(payload.get("id") or processing_path.stem), attempt_id)] = binding
    return binding


def _finish_epoch_binding(path, request_id, attempt_id):
    current = worker_owner_epoch.current_request_epoch()
    if current is not None:
        return current
    with _CLAIM_EPOCH_LOCK:
        return _CLAIM_EPOCHS.get(_claim_epoch_key(path, request_id, attempt_id))


def _observe_stale_owner_epoch(binding, path, request_id, attempt_id, error):
    """只向原运行attempt追加观察，绝不结束请求或把拒绝当作退出证明。"""
    payload = read_json_file_report(path).payload
    authority = payload.get("runtime_authority", {})
    if (payload.get("execution_attempt_id", "") != attempt_id or not isinstance(authority, dict)
            or not all(authority.get(key) for key in ("attempt_id", "agent_run_id", "run_id"))):
        return
    binding[0].append_event(event_type="STALE_OWNER_EPOCH", attempt_id=authority["attempt_id"],
        agent_run_id=authority["agent_run_id"], task_run_id=authority["run_id"],
        payload={"code": error.code, "request_id": request_id, "expected_owner_epoch": error.expected,
                 "current_owner_epoch": error.current, "execution_attempt_id": attempt_id})


def _archive_epoch_fenced(paths, path, folder, request_id, response, store, binding, attempt_id, lease_epoch,
                          capability_closeout=None):
    """复用原终态锁内writer及锁外投影；不嵌套原来的非重入 T 锁。"""
    expected = dict(expected_execution_attempt_id=attempt_id, expected_lease_epoch=lease_epoch,
        expected_lease_heartbeat_at=None, expected_request_status="", expected_turn_phase="",
        expected_cancel_requested=None)
    with gateway_turn_transition(paths, request_id):
        # 原scope在这里已经持T；开关在末提交点再读，不能缓存首次finish预检的值。
        if getattr(binding[2], "owner_epoch_fence_enabled", False):
            worker_owner_epoch.require_current(binding[0], binding[1])
        archived, settled = recovery._terminalize_gateway_request_locked(
            paths, path, folder, request_id, store, response, expected, capability_closeout=capability_closeout)
    settled = recovery._settle_terminal_inputs(paths, request_id, store, settled)
    return queue_service.GatewayArchiveResult(queue_service.GatewayArchiveDisposition.COMMITTED, terminal_path=archived,
                                              settlement_pending=not settled)


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class _PendingGatewayRequest:
    path: Path
    payload: dict
    # 扫描时记录锁忙（L02）：本轮不准入、不改写，留到下一轮重读。
    busy: bool = False


# LLM: L01 会话钉住只是调度提示，权威仍是持久 claim 文件；记录原请求、代次与会话线程，供准入在授槽前核对。
# 类用途: 保存某会话车道当前钉给哪条原请求。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ConversationPin:
    request_id: str
    lease_epoch: int = 0
    thread_id: str = ""
    execution_attempt_id: str = ""


@dataclass(slots=True)
class _DispatchPage:
    rows: deque[tuple[int, tuple[str, str, str], _PendingGatewayRequest, float]]
    outstanding: int = 0
    blocked: int = 0


@dataclass(slots=True)
class _DispatchWork:
    operation: Callable
    submitted: float = field(default=0.0, init=False)
    started: float = field(default=0.0, init=False)
    future: Future | None = field(default=None, init=False)

    @sqlite_wakeup()
    @sqlite_lane_read_scope()
    def run(self):
        self.started = time.monotonic()
        return self.operation()

    def ready(self, cutoff: float) -> bool:
        future = self.future
        if future is None or future.done():
            return True
        # 工位空闲数只是提示。提交后被别的执行片抢先时，仅撤回仍在排队的任务，再由派发线程接手。
        if not self.started and self.submitted <= cutoff and future.cancel():
            self.future = None
            return True
        return False

    def result(self):
        return self.run() if self.future is None else self.future.result()


@dataclass(slots=True, kw_only=True)
class _ClaimWork(_DispatchWork):
    page: _DispatchPage
    rank: int
    owner: tuple[str, str, str]
    conversation: str
    occupies_slot: bool


class GatewayClaimContinuations:
    """派发线程独占页尾和在途表。单个读页任务推进游标，每个候选独立核准和移交。

    在途认领数受派发线程独占的整数窗口约束（AIMD）：以就绪池规模起步并为上限；认领途中遇到忙信号
    （索引回退搬运、记录锁截止、入箱归还推迟、序列器试锁忙）每拍减半到不低于 1，干净认领逐条 +1。
    新 ask 另按执行位余量计入（executor_capacity），认领不会把执行池扇出到执行位上限。"""

    def __init__(self, executor, capacity: int, future_gate, running_bodies: Callable[[], int],
                 fairness: GatewayLaneFairness, *, ready_executor, exec_stall_watch=None,
                 poll_seconds: float, window: int | None = None):
        self._ready_executor = ready_executor
        self._executor = executor
        self._capacity = capacity
        self._window_max = max(1, min(capacity, capacity if window is None else window))
        self._window = self._window_max
        self._gate = future_gate
        self._running_bodies = running_bodies
        self._watch = exec_stall_watch
        self._fairness = fairness
        self._poll_seconds = poll_seconds
        self._reading: _DispatchWork | None = None
        self._busy = False
        self._initial_window = self._window
        self._hold_page = False
        self._page = _DispatchPage(deque())
        self._history_hints = OrderedDict()
        self._history_refresh = False
        self._history_prefix = 0
        self._pending: dict[str, _ClaimWork] = {}
        self._conversations: set[str] = set()
        # 本派发者认领时投影锁忙、索引未同步登记的请求名（有界，先进先出）；读页据此免除自己留下的陈旧提示。
        self._moved: OrderedDict[str, None] = OrderedDict()
        self._reserved = 0
        self._failure: Exception | None = None
        self._closing = False
        # 普通字段，只由派发线程写：本拍是否真正收取了一页（或目录取样证明无变化），最老未完成认领的单调起点（0 为无）。
        self.scanned = False
        self._claim_settled = False
        self.claim_started = 0.0
        self.wake: Callable[[], None] | None = None

    @property
    def page_read_started(self) -> float:
        """未收取读页任务的单调起点，0 表示没有在途读页。"""
        return self._reading.started if self._reading is not None else 0.0

    @property
    def page_submitted(self) -> float:
        return self._reading.submitted if self._reading is not None else 0.0

    def _run_claim(self, item) -> str:
        gateway_worker_busy(1)
        try:
            with self._watch.worker() if self._watch is not None else nullcontext():
                return item.run()
        finally:
            gateway_worker_busy(-1)

    def _wake(self, _done=None) -> None:
        # 内部完成只唤醒，不伪造索引变更；空闲读页不会反复触发另一次读页。
        wake = self.wake
        if wake is not None:
            wake()

    def _page_done(self, scan_gate, done) -> None:
        # 发布唤醒可能已被读页期间的一拍消耗。只有没有新发布的空页才等常规轮询。
        if (done.cancelled() or done.exception() is not None or done.result()
                or (not self._hold_page and scan_gate._ready_index_changed.is_set())):
            self._wake()

    def blockers_locked(self) -> tuple[str, ...]:
        return tuple(key for key, item in self._pending.items()
                     if (future := item.future) is None or not future.done() or future.cancelled())

    def _finish(self, key, item, *, draining=False) -> int:
        try:
            result = item.result()
            self._claim_settled = True
        except Exception as error:
            side_effect_logging._report_gateway_side_effect_error("dispatch_claim", key, error)
            if not draining and self._failure is None:
                self._failure = error
            return 0
        finally:
            with self._gate:
                del self._pending[key]
            item.page.outstanding -= 1
            self._reserved -= int(item.occupies_slot)
            if item.conversation:
                self._conversations.remove(item.conversation)
        if result == "blocked":
            item.page.blocked += 1
        if not item.page.rows and not item.page.outstanding:
            gateway_admission_blocked_set(item.page.blocked)
        if result == "contended":
            name = f"{key}.json"
            self._moved[name] = None
            self._moved.move_to_end(name)
            if len(self._moved) > max(self._capacity, READY_HINT_LIMIT):
                self._moved.popitem(last=False)
        if item.occupies_slot and result in ("contended", "busy"):
            # 工位结果与内联认领按同一拍初值减半，忙信号优先于本拍的干净认领。
            self._busy = True
            self._window = max(1, self._initial_window // 2)
        if result in ("claimed", "contended"):
            self._fairness.served(item.rank, item.owner)
            if not self._busy:
                self._window = min(self._window_max, self._window + 1)
            return 1
        return 0

    def _collect(self, *, draining=False) -> int:
        claimed = 0
        oldest = 0.0
        now = time.monotonic()
        cutoff = now - self._poll_seconds
        deadline = now + GATEWAY_DISPATCH_LOCK_WAIT_SECONDS
        for key, item in tuple(self._pending.items()):
            if item.ready(cutoff):
                claimed += self._finish(key, item, draining=draining)
                if item.future is None and time.monotonic() >= deadline:
                    cutoff = 0.0
            elif item.started and (not oldest or item.started < oldest):
                oldest = item.started
        self.claim_started = oldest
        return claimed

    def _start(self, paths, lane, row, hold_reason: str) -> int:
        rank, owner, request, wait = row
        key = request.path.stem
        conversation = request_conversation_key(request.payload)
        if conversation and conversation in self._conversations:
            hold_reason = hold_reason or "conversation_busy"
        elif not hold_reason and self._reserved + self._running_bodies() >= self._capacity and _memory_gated_request(
            request.payload, gateway_conversation_execution_identity(request.payload),
        ):
            hold_reason = "executor_capacity"
        item = _ClaimWork(partial(self._attempt, paths, request, lane, wait, hold_reason),
                          page=self._page, rank=rank, owner=owner, conversation="" if hold_reason else conversation,
                          occupies_slot=not hold_reason)
        with self._gate:
            self._pending[key] = item
        try:
            # 物理工位可能已被续片占满。短认领和等待写入均可由派发线程接手，正文仍只在执行池运行。
            pool = self._ready_executor if hold_reason else self._executor
            future = None
            if not pool.saturated():
                item.submitted = time.monotonic()
                future = pool.submit(item.run) if hold_reason else pool.submit(self._run_claim, item)
        except BaseException:
            with self._gate:
                del self._pending[key]
            raise
        with self._gate:
            item.future = future
        item.page.outstanding += 1
        self._reserved += int(item.occupies_slot)
        if item.conversation:
            self._conversations.add(item.conversation)

        if future is None:
            return self._finish(key, item)

        # 阻塞回执不能自触发下一次无进展的读页；按常规轮询重试。
        full = bool(self._page.rows) and (len(self._pending) >= self._capacity or self._reserved >= self._window)

        def completed(done):
            if full or done.cancelled() or done.exception() is not None or done.result() in ("claimed", "contended"):
                self._wake()

        future.add_done_callback(completed)
        return 0

    def _attempt(self, paths, request, lane, wait, hold_reason) -> str:
        if self._closing:
            return "deferred"
        if restart_draining():
            hold_reason = RESTART_DRAIN_HOLD_REASON
        return _dispatch_candidate(paths, request, lane, wait, hold_reason, self)

    def advance(self, paths, lane, scan_gate, hold_reason) -> int:
        self.scanned = False
        self._claim_settled = False
        self._failure = None
        self._busy, self._initial_window = False, self._window
        claimed = self._advance(paths, lane, scan_gate, hold_reason)
        failure, self._failure = self._failure, None
        if failure is not None:
            # 单条异常已逐条记账，本拍其余收取和新认领已完成；只把这一拍记为失败。
            raise failure
        # 无关会话的轮转只在真实交接/受阻之后，或确定空闲时做。读页完成、提交给
        # 认领工位都不等于已交给执行器；历史补页也不能抢占这次维护机会。
        idle = self.scanned and not self._page.rows and not self._pending
        if not self._closing and not hold_reason and (self._claim_settled or idle):
            _maintain_conversation_pins(paths, lane[0], scan_gate)
        return claimed

    def note_history_ready(self, path, payload):
        """只接收本派发者已核验并成功重发的原件提示，不接收它作为认领候选。"""
        ticket = _history_ready_ticket(payload)
        with self._gate:
            self._history_hints[path] = ticket
            if len(self._history_hints) > request_context.HISTORY_WAIT_SIGNAL_PAGE:
                self._history_hints.popitem(last=False)
        self._wake()

    def _merge_history_ready(self, refreshed):
        # 新页只补入有代次证明且不在途的行。原页按原序穿插，穿插区耗尽前不再抢占。
        fresh = {row[2].path: row for row in refreshed if row[2].path.stem not in self._pending}
        if not fresh:
            return
        ordinary = deque(row for row in self._page.rows if row[2].path not in fresh)
        merged = deque()
        for row in fresh.values():
            merged.append(row)
            if ordinary:
                merged.append(ordinary.popleft())
        self._history_prefix = len(merged)
        merged.extend(ordinary)
        self._page.rows = merged

    def _refresh_history_ready(self, paths, lane, scan_gate, hold_reason):
        if self._history_refresh:
            reading = self._reading
            if not reading.ready(time.monotonic() - self._poll_seconds):
                return
            self._reading = None
            self._history_refresh = False
            refreshed = reading.result()
            if not hold_reason:
                self._merge_history_ready(refreshed)
            return
        if self._reading is not None or not self._page.rows or hold_reason or self._history_prefix:
            return
        with self._gate:
            if not self._history_hints:
                return
            hints, self._history_hints = self._history_hints, OrderedDict()
        # 仍只有一个读页工位；读完前原页照常推进。原窗口、工位和每条候选的核准一律不变。
        scan_gate.moved_names = frozenset(self._moved)
        reading = _DispatchWork(partial(_history_ready_rows, paths, lane[0], scan_gate, hints))
        if self._ready_executor.saturated():
            self._merge_history_ready(reading.run())
            return
        reading.submitted = time.monotonic()
        reading.future = self._ready_executor.submit(reading.run)
        self._reading = reading
        self._history_refresh = True
        reading.future.add_done_callback(partial(self._page_done, scan_gate))

    def _advance(self, paths, lane, scan_gate, hold_reason) -> int:
        deadline = time.monotonic() + GATEWAY_DISPATCH_LOCK_WAIT_SECONDS
        claimed = self._collect()
        if self._closing:
            return claimed
        # 停领页没有调和会话钉住或排序；重启取消后只从正式就绪页重新开始。
        if self._hold_page and not hold_reason and self._reading is None:
            self._page.rows.clear()
            self._history_prefix = 0
        self._refresh_history_ready(paths, lane, scan_gate, hold_reason)
        if not self._page.rows and self._history_refresh:
            return claimed
        if not self._page.rows and self._reading is not None:
            if not self._reading.ready(time.monotonic() - self._poll_seconds):
                return claimed
            reading, self._reading = self._reading, None
            self._page = _DispatchPage(reading.result())
            self.scanned = True
            if self._hold_page and not hold_reason:
                self._page.rows.clear()
                scan_gate.mark_ready_index_changed()
            # 读页期间收到的变更可能已被本拍的唤醒消费；空页由下面的目录取样直接接手。
            if self._page.rows and not hold_reason and scan_gate._ready_index_changed.is_set():
                self._wake()
        if not self._page.rows:
            # 先在派发线程取一次目录样本：没有变化就不投读页任务，空闲间隔只剩这一次 stat。
            if not hold_reason and not scan_gate.should_scan(paths.inbox):
                _recheck_idle_folders(paths, scan_gate)
                self.scanned = True
                return claimed
            self._hold_page = bool(hold_reason)
            scan_gate.moved_names = frozenset(self._moved)
            reading = _DispatchWork(partial(_dispatch_page, paths, lane[0], scan_gate, hold_reason, checked=True))
            if not self._ready_executor.saturated():
                reading.submitted = time.monotonic()
                reading.future = self._ready_executor.submit(reading.run)
                self._reading = reading
                reading.future.add_done_callback(partial(self._page_done, scan_gate))
                return claimed
            self._page = _DispatchPage(reading.run())
            self.scanned = True
            if not self._page.rows:
                return claimed
        while self._page.rows and len(self._pending) < self._capacity and self._reserved < self._window:
            row = self._page.rows.popleft()
            if self._history_prefix:
                self._history_prefix -= 1
            request = row[2]
            if not request.busy and request.path.stem not in self._pending:
                claimed += self._start(paths, lane, row, hold_reason)
            if time.monotonic() >= deadline:
                if self._page.rows:
                    self._wake()
                break
        if not self._page.outstanding:
            gateway_admission_blocked_set(self._page.blocked)
        return claimed

    def drain(self) -> None:
        self._closing = True
        self.wake = None
        deadline = time.monotonic() + SHUTDOWN_WAIT_SECONDS
        # 全批共用一个停机预算；超时不撤销认领、不释放未决名额，也不重复派工。
        while True:
            self._collect(draining=True)
            if self._reading is not None and self._reading.future.done():
                reading, self._reading = self._reading, None
                try:
                    reading.result()
                except Exception as error:
                    side_effect_logging._report_gateway_side_effect_error("dispatch_page", "", error)
            if not self._pending and self._reading is None:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, GATEWAY_DISPATCH_LOCK_WAIT_SECONDS))
        unresolved = list(self._pending)
        if self._reading is not None:
            unresolved.append("ready_page")
        for key in unresolved:
            side_effect_logging._report_gateway_side_effect_error(
                "dispatch_claim_drain", key, TimeoutError("派发未在排空期限内返回，保留未决状态等待核对。"),
            )


# LLM: mtime 在扫描**之前**取样（should_scan 里），record_scan 记的就是这份扫描前的值。请求先写 .tmp 再 rename，
#   rename 若落在 glob 之后、record_scan 之前，目录 mtime 已晚于扫描前取样，下一轮 should_scan 一比对就重扫；
#   扫描后取样会把这次 rename 记成"已见过"，一轮超过 2 秒粗粒度保护窗口时该文件被永久跳过（2026-09-28 生产事故的
#   第二个隐患）。扫描前后取样不一致也强制下一轮重扫。改动须同步 test_gateway_dispatcher_resilience.py 与
#   test_gateway_two_tier_admission.py。
# 类用途: inbox 空闲扫描门，目录没变且上轮为空时跳过 glob，省掉空闲时的目录遍历。
class GatewayInboxScanGate:
    """inbox 空闲扫描门：目录 mtime 没变且上轮扫描为空时跳过 glob。

    粗粒度文件系统（mtime 秒级）保护：mtime 距今不足 2 秒时不跳过，
    避免同一秒内新写入的请求被漏掉。上轮存在 deferred（not_before_at）
    请求时也不跳过，保证延迟请求到点被处理。"""

    _COARSE_MTIME_GUARD_SECONDS = 2.0
    # S4-5e：空闲拍（本拍不扫描）补建 Gateway 目录的有界复查间隔秒数，与空载退避封顶同为 30 秒；扫描拍每次照旧先补建。
    _FOLDER_RECHECK_SECONDS = 30.0

    # LLM: 三个字段的唯一定义处：_last_mtime_ns 是"已见过"基线，_scan_started_mtime_ns 是本轮扫描前样本，
    #   _scan_required 初始为 True 保证新门第一轮必扫。每个派发者一份，只由当前读页任务推进。
    # 函数用途: 建一个新门，第一轮一定扫描。
    def __init__(self, *, aged_after_seconds: float = 0.0, aged_lock_timeout_ms: int = 0) -> None:
        self._last_mtime_ns: int | None = None
        self._scan_started_mtime_ns: int | None = None
        self._scan_required = True
        self._ready_cursor = None
        self._ready_recheck = PendingReadyRecheck()
        self._aged_after_seconds = aged_after_seconds
        self._aged_lock_wait_seconds = aged_lock_timeout_ms / 1000
        self._aged_claim_after: tuple[float, str] | None = None
        self._fairness = GatewayLaneFairness()
        self.claims: GatewayClaimContinuations | None = None
        # 驻留派发在投读页任务前写入：本派发者移走而索引未登记的请求名，补核按已核对处理。
        self.moved_names: frozenset[str] = frozenset()
        self._next_due: float | None = None
        self.ready_reconcile_in_background = False
        self.note_ready_stale: Callable[[tuple[str, ...]], None] | None = None
        # S4-5d：待派发目录有增删时的提示（后台就绪索引车道空载退避中才会被它唤醒）。
        self.note_inbox_changed: Callable[[], None] | None = None
        self._ready_index_changed = threading.Event()
        self._folders_checked_at: float | None = None
        self._next_pin_maintenance_at = 0.0

    # LLM: S4-5e：只供派发空闲拍使用；单调钟，新门首个调用即到期，到期即记下本次时刻（失败也按此节拍重试）。
    # 函数用途: 判断空闲拍是否到了补建 Gateway 目录的有界复查时刻。
    def folders_recheck_due(self) -> bool:
        now = time.monotonic()
        if self._folders_checked_at is not None and now - self._folders_checked_at < self._FOLDER_RECHECK_SECONDS:
            return False
        self._folders_checked_at = now
        return True

    # 函数用途: 记下扫描拍刚补建过 Gateway 目录，空闲复查从此刻重新计时。
    def note_folders_ensured(self) -> None:
        self._folders_checked_at = time.monotonic()

    def mark_ready_index_changed(self) -> None:
        self._ready_index_changed.set()

    # LLM: 每次调用都先取样并保存（哪怕这轮不扫），record_scan 只认这份样本；返回 True 的三种情况按顺序：上轮要求重扫、
    #   目录不可读、mtime 变了；都不满足才看粗粒度保护窗口。取样不能挪到 glob 之后。
    #   S4-5d：样本与“已见过”基线不同且就绪索引在后台车道维护时，先发目录变化提示（只置事件，不读投影）。
    # 函数用途: 判断这一轮要不要 glob；总是先把当前 mtime 记为"本轮扫描前的样本"。
    def should_scan(self, inbox: Path) -> bool:
        mtime_ns = self._inbox_mtime_ns(inbox)
        self._scan_started_mtime_ns = mtime_ns
        managed_clean = is_inbox_managed_clean(inbox, mtime_ns)
        notify = self.note_inbox_changed
        if mtime_ns != self._last_mtime_ns and not managed_clean and not is_inbox_writer_active(inbox):
            note_external_inbox_change(inbox)
            if self.ready_reconcile_in_background and notify is not None:
                # S4-5d：仅对非本进程受管提交的目录变化提示就绪索引车道。
                notify()
        if self._ready_index_changed.is_set():
            # 只在读取投影前消费，扫描期间后到的发布由下一轮处理。
            self._ready_index_changed.clear()
            return True
        if (self._scan_required or mtime_ns is None or mtime_ns != self._last_mtime_ns
                or (self._next_due is not None and time.time() >= self._next_due)):
            return True
        return False if managed_clean else (time.time() - mtime_ns / 1e9) < self._COARSE_MTIME_GUARD_SECONDS

    # LLM: 基线是 should_scan 存的扫描前样本，不是现在的 mtime；这里再 stat 一次只为判"扫描期间变过"。没取过样
    #   （None）按需要重扫处理，宁多扫不漏扫。processed/deferred_present 语义不变：有活或有延迟请求下轮必扫。
    # 函数用途: 记录本轮结果；以扫描前样本为"已见过"的基线，扫描期间目录又变了就强制下一轮重扫。
    def record_scan(self, inbox: Path, *, processed: int, deferred_present: bool) -> None:
        self._last_mtime_ns = self._scan_started_mtime_ns
        changed_during_scan = self._inbox_mtime_ns(inbox) != self._last_mtime_ns
        self._scan_required = bool(
            processed or deferred_present or changed_during_scan or self._last_mtime_ns is None
        )

    @staticmethod
    def _inbox_mtime_ns(inbox: Path) -> int | None:
        if kept_files.active_dir(inbox) is not None:
            return kept_files.change_token(inbox)
        try:
            return inbox.stat().st_mtime_ns
        except OSError:  # absent: missing inbox directory yields None mtime
            return None


def _decrement_admission_counter(counters: dict[str, int], key: str) -> None:
    remaining = counters.get(key, 0) - 1
    if remaining > 0:
        counters[key] = remaining
    else:
        counters.pop(key, None)


# LLM: Admission precedes claim; distinct-user capacity is backpressure, not execution or owner-routing authority.
# 类用途: 在会话、用户、全局及活跃用户容量上做非阻塞准入记账。
class GatewayAdmission:
    """三层在飞记账:同会话顺序执行 + 每用户小坑 + 全局大坑。

    admission 在认领(claim)之前判:超限的请求留在 pending 排队(文件队列天然
    背压,不拒不崩),坑一空下轮派发扫描立即补位。单用户小坑防独吞饿死别人,
    全局大坑是总天花板。同一会话只放行一条,保证后一轮一定能看见前一轮已落库
    的 user/assistant 历史；同一用户的不同会话仍可并行。计数只在本进程网关
    派发路径动,claim 的原子性保证不会双记。"""

    # LLM: Zero preserves existing callers; dispatch can supply the configured owner-pool limit per scan.
    #   _pins 是 L01 会话钉住表（只在内存，由 claim 领取/拒绝/收尾与派发扫描维护），锁内只读写字典，不碰文件。
    # 函数用途: 初始化线程安全的在途计数及可选owner容量。
    def __init__(self, owner_limit: int = 0) -> None:
        self._lock = threading.Lock()
        self._owner_limit = max(0, int(owner_limit))
        self._per_user: dict[str, int] = {}
        # H17C-09：owner 容量按冻结的规范 owner 计数，与按发送者计的单用户小坑分开记；每次占位记下所属 owner，归还时按原占位扣回。
        self._per_owner: dict[str, int] = {}
        self._owner_of: dict[tuple[str, str], list[str]] = {}
        self._per_conversation: dict[str, int] = {}
        self._total = 0
        self._pins: OrderedDict[str, ConversationPin] = OrderedDict()

    def try_acquire(
        self,
        user_key: str,
        user_limit: int,
        global_limit: int,
        *,
        conversation_key: str = "",
        owner_key: str = "",
    ) -> bool:
        return self.try_acquire_report(
            user_key,
            user_limit,
            global_limit,
            conversation_key=conversation_key,
            owner_key=owner_key,
        ) == ""

    # LLM: 准入失败必须给出**结构化原因**(哪一层限流),排队等待信号与诊断都只认这个原因码,
    # 不从文案或调用顺序推断。返回空串=已获取；pre_acquire仅为旧调用方保留，派发路径在锁外读事实（L02）。
    #   L01：会话已钉给另一条原请求（或同请求的更旧代次快照）时回 conversation_pinned，不占任何名额；
    #   request_id 为空的旧调用方不参与钉住核对。
    #   S5-9：new_work_gate 只由派发路径给受内存闸约束的新请求（_memory_gated_request）传入，其余各层都放行后最后判（锁内 O(1)，不采样），
    #   恢复期额度只在真能占到名额时消耗；返回的内存原因码同样留在 pending 排队，不拒绝。
    #   H17C-09：owner_capacity 数的是在飞的不同 owner（owner_key，派发路径传冻结的规范 owner 身份），不是不同发送者；
    #   未传 owner_key 的旧调用方沿用发送者键，行为不变。
    # 函数用途: 尝试获取准入并返回容量、会话忙或内存余量原因，不在池内等待。
    def try_acquire_report(
        self,
        user_key: str,
        user_limit: int,
        global_limit: int,
        *,
        conversation_key: str = "",
        owner_key: str = "",
        owner_limit: int | None = None,
        pool_can_acquire: Callable[[], bool] | None = None,
        pre_acquire: Callable[[], str] | None = None,
        request_id: str = "",
        lease_epoch: int = 0,
        execution_attempt_id: str = "",
        overflow_workers: int = 0,
        new_work_gate: Callable[[], str] | None = None,
    ) -> str:
        if pre_acquire is not None:
            rejection = pre_acquire()
            if rejection:
                return rejection
        pool_available = pool_can_acquire is None or pool_can_acquire()
        owner = owner_key or user_key
        with self._lock:
            if self._pin_blocks(conversation_key, request_id, execution_attempt_id, lease_epoch):
                return "conversation_pinned"
            if self._total >= max(1, global_limit):
                return "global_inflight"
            if self._per_user.get(user_key, 0) >= max(1, user_limit):
                return "user_inflight"
            capacity = self._owner_limit if owner_limit is None else owner_limit
            if capacity > 0 and not self._per_owner.get(owner, 0) and len(self._per_owner) >= capacity:
                return "owner_capacity"
            if not pool_available:
                return "owner_capacity"
            if conversation_key and self._per_conversation.get(conversation_key, 0) >= 1:
                return "conversation_busy"
            if overflow_workers and self._total + overflow_workers >= max(1, global_limit):
                return "executor_overflow"
            held = new_work_gate() if new_work_gate is not None else ""
            if held:
                return held
            self._per_user[user_key] = self._per_user.get(user_key, 0) + 1
            self._per_owner[owner] = self._per_owner.get(owner, 0) + 1
            self._owner_of.setdefault((user_key, conversation_key), []).append(owner)
            if conversation_key:
                self._per_conversation[conversation_key] = (
                    self._per_conversation.get(conversation_key, 0) + 1
                )
            self._total += 1
        gateway_inflight(1)
        return ""

    def _pin_blocks(self, conversation_key: str, request_id: str, execution_attempt_id: str, lease_epoch: int) -> bool:
        pin = self._pins.get(conversation_key) if conversation_key and request_id else None
        return pin is not None and (
            pin.request_id, pin.execution_attempt_id, pin.lease_epoch
        ) != (request_id, execution_attempt_id, lease_epoch)

    def pin_blocks(self, conversation_key: str, request_id: str, *, execution_attempt_id: str, lease_epoch: int) -> bool:
        with self._lock:
            return self._pin_blocks(conversation_key, request_id, execution_attempt_id, lease_epoch)

    def release(self, user_key: str, *, conversation_key: str = "") -> None:
        with self._lock:
            if self._per_user.get(user_key, 0) <= 0:
                return
            if conversation_key and self._per_conversation.get(conversation_key, 0) <= 0:
                return
            _decrement_admission_counter(self._per_user, user_key)
            owners = self._owner_of.get((user_key, conversation_key))
            _decrement_admission_counter(self._per_owner, owners.pop(0) if owners else user_key)
            if owners is not None and not owners:
                del self._owner_of[(user_key, conversation_key)]
            if conversation_key:
                _decrement_admission_counter(self._per_conversation, conversation_key)
            self._total = max(0, self._total - 1)
        gateway_inflight(-1)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "total": self._total,
                "per_user": dict(self._per_user),
                "per_conversation": dict(self._per_conversation),
            }

    # LLM: replace=True 只给权威来源（claim 领取成功、claim 拒绝时读到的持有者）；扫描推断只在空位时补登，不覆盖权威记录。
    # 函数用途: 登记某会话车道钉给哪条原请求，返回登记后生效的钉住记录。
    def pin_conversation(self, conversation_key: str, pin: ConversationPin, *, replace: bool = True) -> ConversationPin | None:
        if not conversation_key or not pin.request_id:
            return None
        with self._lock:
            current = self._pins.get(conversation_key)
            if current is None or (
                replace and current.request_id == pin.request_id
                and (pin.lease_epoch > current.lease_epoch or (
                    pin.lease_epoch == current.lease_epoch and current.execution_attempt_id == pin.execution_attempt_id
                ))
            ):
                self._pins[conversation_key] = current = pin
            return current

    # LLM: 只解除仍属同一原请求的钉住；迟到的旧收尾不能解掉后来者的钉住。
    # 函数用途: 原请求 claim 结束（终态、回队释放、孤儿关闭）后解除会话钉住。
    def release_conversation_pin(
        self, conversation_key: str, request_id: str, *,
        expected_attempt_id: str = "", expected_lease_epoch: int = 0,
    ) -> bool:
        with self._lock:
            current = self._pins.get(conversation_key)
            if current is None or (
                current.request_id, current.execution_attempt_id, current.lease_epoch
            ) != (request_id, expected_attempt_id, expected_lease_epoch):
                return False
            del self._pins[conversation_key]
            return True

    def conversation_pins(self, conversations: set[str] | None = None) -> dict[str, ConversationPin]:
        with self._lock:
            if conversations is None:
                return dict(self._pins)
            return {key: self._pins[key] for key in conversations if key in self._pins}

    def pin_maintenance_count(self) -> int:
        with self._lock:
            return len(self._pins)

    def next_pin_for_maintenance(self) -> tuple[str, ConversationPin] | None:
        with self._lock:
            if not self._pins:
                return None
            key = next(iter(self._pins))
            self._pins.move_to_end(key)
            return key, self._pins[key]

    # LLM: 锁外判定的过期钉住只有在仍是同一记录时才删除（版本复核），期间被重新登记的新钉住保留。
    # 函数用途: 删除锁外确认原请求已不在 inbox/processing 的钉住，返回删除条数。
    def drop_stale_pins(self, stale: list[tuple[str, ConversationPin]]) -> int:
        dropped = 0
        with self._lock:
            for conversation_key, pin in stale:
                if self._pins.get(conversation_key) is pin:
                    del self._pins[conversation_key]
                    dropped += 1
        return dropped


admission = GatewayAdmission()


# LLM: 迟导入避免 request_binding/recovery 与本模块循环；读取模块属性，测试替换 admission 后同样生效。
#   replace=False 只用于“排位”类钉住（等普通持有者超时回队），不覆盖 claim 领取/拒绝得来的权威钉住。
# 函数用途: 供其它模块按权威 claim 事实登记会话钉住。
def pin_gateway_conversation(
    payload: dict, request_id: str, *, lease_epoch: int | None = None, thread_id: str = "",
    execution_attempt_id: str | None = None, replace: bool = True,
) -> None:
    conversation_key = request_conversation_key(payload)
    if conversation_key and request_id:
        identity = gateway_conversation_execution_identity(payload) if payload.get("id") == request_id else {
            "execution_attempt_id": "", "lease_epoch": 0,
        }
        admission.pin_conversation(
            conversation_key,
            ConversationPin(
                request_id, identity["lease_epoch"] if lease_epoch is None else lease_epoch, thread_id,
                identity["execution_attempt_id"] if execution_attempt_id is None else execution_attempt_id,
            ),
            replace=replace,
        )


def release_gateway_conversation_pin(
    payload: dict, request_id: str, *,
    expected_attempt_id: str | None = None, expected_lease_epoch: int | None = None,
) -> bool:
    conversation_key = request_conversation_key(payload)
    if not conversation_key or not request_id:
        return False
    identity = gateway_conversation_execution_identity(payload) if payload.get("id") == request_id else {
        "execution_attempt_id": "", "lease_epoch": 0,
    }
    return admission.release_conversation_pin(
        conversation_key, request_id,
        expected_attempt_id=identity["execution_attempt_id"] if expected_attempt_id is None else expected_attempt_id,
        expected_lease_epoch=identity["lease_epoch"] if expected_lease_epoch is None else expected_lease_epoch,
    )


def request_user_key(payload: dict) -> str:
    """限流记账用的用户键:顶层 user_id → conversation.canonical_user_id → anonymous。
    与 /ask 写入路径(http_handlers._build_ask_request)的字段对齐。"""
    user_id = str((payload or {}).get("user_id") or "").strip()
    if user_id:
        return user_id
    conversation = (payload or {}).get("conversation")
    if isinstance(conversation, dict):
        canonical = str(conversation.get("canonical_user_id") or "").strip()
        if canonical:
            return canonical
    return "anonymous"


# LLM: H17C-09：owner 容量的记账键取入口冻结的规范 owner（host_request_owner.v1）：同一飞书群的多名发言人是一个 owner，
#   不同渠道同名的发送者是不同 owner。只有旧载荷没有冻结字段时才沿用发送者键；冻结字段损坏不在准入裁决（执行入口照旧
#   失败关闭），这里同样按发送者键记账。前缀与分隔符让 owner 键不会撞上任何发送者键。
# 函数用途: 返回 owner 容量记账用的 owner 键。
def request_owner_key(payload: dict) -> str:
    try:
        owner = frozen_request_owner(payload or {})
    except DataCorruptionError:
        owner = None
    if owner is None:
        return request_user_key(payload)
    return "\x1f".join(("owner", owner.provider, owner.owner_kind, owner.owner_id))


# LLM: 顺序键与准入会话投影共用原三元组，保持既有分隔符和strip/回退字节，不读线程或物化owner。
# 函数用途: 返回原会话顺序键，无外部会话时保持空键。
def request_conversation_key(payload: dict) -> str:
    return "\x1f".join(request_conversation_parts(payload))


# LLM: 仅从当前结构化会话提取原顺序键边界；准入不得拆已拼接的字符串，也不得加载远端线程补身份。
# 函数用途: 让顺序调度与新准入摘要复用同一套用户、渠道和外部会话字段。
def request_conversation_parts(payload: dict) -> tuple[str, ...]:
    conversation = (payload or {}).get("conversation")
    if not isinstance(conversation, dict):
        return ()
    channel_conversation_id = str(conversation.get("channel_conversation_id") or "").strip()
    if not channel_conversation_id:
        return ()
    channel = str(conversation.get("channel") or "gateway").strip() or "gateway"
    canonical_user_id = str(conversation.get("canonical_user_id") or "").strip()
    channel_user_id = str(conversation.get("channel_user_id") or "").strip()
    user_key = canonical_user_id or channel_user_id or request_user_key(payload)
    return user_key, channel, channel_conversation_id


# LLM: 合法排队的结构化信号。请求因为准入限流(或恢复退避)留在 inbox 时,worker 每次扫描都
# 会在**请求文件本身**写一次 admission_wait_at,证明"这个队列条目此刻仍在合法等待准入"。
# 它只写等待事实:不写 status/lease_heartbeat_at/lease_started_at/模型字段,因此不会被任何
# 消费方误读成"已经认领/模型在推进"。
#
# 这里**没有**累计等待上限:健康网关只要还在证明"仍在合法等待",等待就不该因为总时长被判失败
# (慢模型/长回合占用车道是正常工作状态)。收口只来自权威事实:网关停写→客户端按自己的空闲窗口
# 收口;取消→队列条目消失→同样收口;权威终态→读到终态记录;崩溃恢复→新网关继续写,真死则停写。
# 写入只做节流(见 _ADMISSION_WAIT_REFRESH_SECONDS),不做"到点停止续期"——那会把前台报失败与
# 后台照常执行同时留在系统里。
_ADMISSION_WAIT_REFRESH_SECONDS = 30.0
# 手工构造准入上限时片维护的默认条数与毫秒；进程内首次构造时解析，未解析为 None。
_admission_pin_entries_default: int | None = None
_admission_pin_ms_default: int | None = None


# LLM: 仍以 default_config_int 为唯一来源，只在进程内首次构造时解析一次后复用；并发首次解析得到同值，重复写入无害。
#   3.14t 关闭 GIL 时 default_agent_config 的 lru_cache 每次调用都取同一对象锁，128 线程构造吞吐塌到 16 线程的约 0.1。
# 函数用途: 返回手工构造准入上限时片维护的默认条数。
def _admission_pin_entries() -> int:
    global _admission_pin_entries_default
    value = _admission_pin_entries_default
    if value is None:
        value = _admission_pin_entries_default = default_config_int("retention_scan_slice_entries")
    return value


# LLM: 同上，进程内首次构造时解析片维护的默认毫秒，此后构造不再进入共享 lru_cache。
# 函数用途: 返回手工构造准入上限时片维护的默认毫秒。
def _admission_pin_ms() -> int:
    global _admission_pin_ms_default
    value = _admission_pin_ms_default
    if value is None:
        value = _admission_pin_ms_default = default_config_int("retention_scan_slice_ms")
    return value


# 手工构造时的 owner 零值表示不单独限制 owner 数。
# 类用途: 保存当前扫描使用的准入上限，不新增用户配置键。
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class AdmissionLimits:
    user_inflight: int
    global_inflight: int
    owner_inflight: int = 0
    pool_can_acquire: Callable[[dict], bool] | None = field(default=None, compare=False, repr=False)
    pin_maintenance_entries: int = field(default_factory=_admission_pin_entries)
    pin_maintenance_ms: int = field(default_factory=_admission_pin_ms)

    @classmethod
    def from_config(cls, config: object, *, agent: object | None = None) -> AdmissionLimits:
        """显式 owner 上限优先，零值沿用 owner 池的容量。"""
        def limit(key: str) -> int:
            value = _positive_int(config_value_or_default(config, key), 0)
            return value or default_config_int(key)

        owner_inflight = _positive_int(config_value_or_default(config, "gateway_owner_inflight_limit"), 0)
        return cls(
            user_inflight=limit("gateway_user_inflight_limit"),
            global_inflight=limit("gateway_global_inflight_limit"),
            owner_inflight=owner_inflight or limit("owner_agent_pool_max_agents"),
            pool_can_acquire=partial(_request_pool_has_capacity, agent) if agent is not None else None,
            pin_maintenance_entries=limit("retention_scan_slice_entries"),
            pin_maintenance_ms=limit("retention_scan_slice_ms"),
        )


# LLM: This is a read-only hint, never owner/auth authority; actual construction still rechecks canonical owner and reserves pool capacity.
# 函数用途: 使用当前请求的原owner解析器检查真实共享池，基础Agent不占作用域池预算。
def _request_pool_has_capacity(agent, payload: dict) -> bool:
    pool = getattr(agent, "_owner_pool", None)
    if pool is None:
        return True

    try:
        owner = _resolve_request_owner_identity(agent, payload)
    except (OwnerScopeUnavailableError, PermissionError, ValueError):
        # 身份错误继续交原处理入口拒绝，不把它变成容量等待或执行许可。
        return True
    if owner == owner_resolver.owner_identity_from_config(agent.config) or pool.can_acquire(owner):
        return True

    # 共享池中的受管名额已计入上限，但普通池看不到该实例的 owner。这里只提示复用本代，
    # 不初始化受管池、不借用新名额；实际认领仍复核原收件并取得原受限租约。
    managed_pool = getattr(agent, "_managed_owner_pool", None)
    if managed_pool is None:
        return False

    try:
        return managed_portal.managed_ingress_owner(payload) == owner and managed_pool.peek(owner) is not None
    except ValueError:
        return False


def _positive_int(value: object, fallback: int) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed > 0 else fallback


# LLM: hold_reason 非空时（Gateway 安全重启排空）整轮只给每个待处理请求记一次结构化等待事实、不认领，
# 请求留给接班进程；等待事实让客户端按活动续期，不把长时间排空误判为超时。改动须同步 test_gateway_safe_restart.py。
#   S4-5e：扫描拍（含重启排空拍）先补建 Gateway 目录，与原来一致；扫描门判定本拍不扫时只按 30 s 有界复查补建，
#   空闲时不再每拍 stat/mkdir。无扫描门的调用方每次扫描都补建。
# 函数用途: 按两层限流派发；已提交过期输入先补交不认领，排空时仍只记录等待。
def dispatch_pending_requests(
    paths: GatewayPaths,
    limits: AdmissionLimits,
    submit: Callable[[GatewayClaim, str, str], None],
    scan_gate: GatewayInboxScanGate | None = None,
    hold_reason: str = "",
) -> int:
    """驻留派发按窗口异步认领，工位饱和时接手短操作；独立同步调用者在本线程完成整页。"""
    lane = limits, submit
    if scan_gate is not None and scan_gate.claims is not None:
        return scan_gate.claims.advance(paths, lane, scan_gate, hold_reason)
    rows = _dispatch_page(paths, limits, scan_gate, hold_reason)
    claimed = blocked = 0
    for rank, owner, request, wait in rows:
        if request.busy:
            continue
        outcome = _dispatch_candidate(paths, request, lane, wait, hold_reason)
        if outcome == "claimed":
            if scan_gate is not None:
                scan_gate._fairness.served(rank, owner)
            claimed += 1
        blocked += int(outcome == "blocked")
    gateway_admission_blocked_set(blocked)
    if not hold_reason:
        _maintain_conversation_pins(paths, limits, scan_gate)
    return claimed


def _dispatch_candidate(paths, request, lane, wait, hold_reason, claims=None) -> str:
    try:
        with gateway_request_deadline_scope(wait):
            if hold_reason:
                _record_admission_wait(request, reason=hold_reason)
                return "blocked"
            return _dispatch_pending_request(paths, request, lane, claims=claims)
    except StandaloneSourceUnproven as error:
        _report_unsupported_request(request.path, error)
        return "unsupported"
    except GatewayLockDeadlineExpired:
        return "busy"


# 函数用途: 空闲拍到期补建目录；页外钉住由派发者在处理候选之后维护。
def _recheck_idle_folders(paths, scan_gate) -> None:
    if scan_gate.folders_recheck_due():
        ensure_gateway_folders(paths)
        scan_gate.note_folders_ensured()


def _dispatch_page(paths, limits, scan_gate, hold_reason, *, checked=False):
    if hold_reason:
        ensure_gateway_folders(paths)
        if scan_gate is not None:
            scan_gate.note_folders_ensured()
        requests, _, _ = _ready_dispatch_page(paths, scan_gate)
        return deque((0, gateway_inbox_owner(r.payload), r, GATEWAY_DISPATCH_LOCK_WAIT_SECONDS) for r in requests if not r.busy)
    # checked：驻留派发已在派发线程取过目录样本并决定扫描，这里不再重复取样。
    if scan_gate is not None and not checked and not scan_gate.should_scan(paths.inbox):
        _recheck_idle_folders(paths, scan_gate)
        return deque()
    ensure_gateway_folders(paths)
    if scan_gate is not None:
        scan_gate.note_folders_ensured()
    refresh_memory_admission_gate()
    requests, deferred, durable_pins = _ready_dispatch_page(paths, scan_gate, include_pins=True)
    pins = _reconcile_conversation_pins(paths, requests, durable_pins=durable_pins)
    fairness = scan_gate._fairness if scan_gate is not None else GatewayLaneFairness()
    rows = deque(_dispatch_order(requests, pins, fairness, scan_gate))
    if scan_gate is not None:
        # 页内候选在本次扫描后才执行，结果未知时必须保留下轮补扫义务。
        scan_gate.record_scan(paths.inbox, processed=0, deferred_present=deferred or bool(rows))
    return rows


def _history_ready_ticket(payload):
    episode = payload.get("history_preparation_episode") or {}
    return (payload.get("id"), payload.get("owner_id"), payload.get("lease_epoch"),
            payload.get("request_fingerprint"), episode.get("thread_id"),
            episode.get("episode_id"), episode.get("wait_generation"))


def _history_ready_rows(paths, limits, scan_gate, hints):
    # 只借原就绪页重查，不让这次有界补读跳过普通页。投影滞后或未在本页命中时仍走原游标。
    cursor = scan_gate._ready_cursor
    try:
        scan_gate._ready_cursor = None
        rows = _dispatch_page(paths, limits, scan_gate, "", checked=True)
    finally:
        scan_gate._ready_cursor = cursor
        scan_gate._scan_required = True
    result = []
    for row in rows:
        request = row[2]
        payload = request.payload
        if request.path not in hints or request.busy or not payload or payload.get("cancel_requested"):
            continue
        episode = payload.get("history_preparation_episode")
        if not isinstance(episode, dict) or episode.get("status") != "active":
            continue
        proof = episode.get("last_observation")
        if (isinstance(proof, dict) and proof.get("status") == "ready"
                and proof.get("wait_generation") == episode.get("wait_generation")
                and _history_ready_ticket(payload) == hints[request.path]):
            result.append(row)
    return result


def _dispatch_order(requests, pins, fairness, scan_gate):
    now = time.time()
    promoted = _promoted_recovery_names(requests, pins, now)
    ordered = _fair_dispatch_order(requests, pins, now, promoted=promoted)
    aged_path = None
    if scan_gate is not None and scan_gate._aged_lock_wait_seconds > GATEWAY_DISPATCH_LOCK_WAIT_SECONDS:
        aged = []
        for request in ordered:
            if request.busy:
                continue
            since = _admission_wait_since(request.payload, request.path)
            if since > 0 and now - since >= scan_gate._aged_after_seconds:
                aged.append((since, request.path.name))
        if aged:
            after = scan_gate._aged_claim_after
            # 锁长期繁忙的旧请求不会连续占用本轮唯一的加长预算。
            scan_gate._aged_claim_after = min((item for item in aged if after is None or item > after), default=min(aged))
            _, aged_path = scan_gate._aged_claim_after
    lanes = {}
    for request in ordered:
        rank = 1 if request.path.stem in promoted else _pending_request_entry_sort_key(request)[0]
        owner = gateway_inbox_owner(request.payload)
        lanes.setdefault(rank, {}).setdefault(owner, []).append((owner, request))
    scheduled = ((rank, owner, request) for rank, by_owner in sorted(lanes.items())
                 for owner, request in fairness.ordered(rank, by_owner))
    for rank, owner, request in scheduled:
        wait = (scan_gate._aged_lock_wait_seconds if request.path.name == aged_path
                else GATEWAY_DISPATCH_LOCK_WAIT_SECONDS)
        yield rank, owner, request, wait


# LLM: 单条候选的原派发顺序不变：先偿还封存补交，再看退避，最后准入；整段在候选自己的请求截止作用域内，
#   首把锁有争用时按截止延后（返回 busy），不阻塞派发线程。
# 函数用途: 派发一条待处理请求，返回 claimed/blocked/deferred/busy/expired/raced 之一。
def _dispatch_pending_request(
    paths: GatewayPaths, request: _PendingGatewayRequest, lane: tuple, *,
    claims: GatewayClaimContinuations | None = None,
) -> str:
    # 读不出正文的照旧先核对，不能当成普通消息放过去。
    resumed = (queued_steer_expiry.resume_expired_steer(paths, request.path)
               if not request.payload or queued_steer_expiry.names_target_turn(request.payload) else None)
    if resumed is not None:
        return "blocked" if resumed == "blocked" else "resumed"
    if _request_deferred_until_later(request):
        # 恢复退避也是合法排队:同样发结构化等待信号(原因码区分),客户端不按超时误判。
        _record_admission_wait(request, reason="retry_backoff")
        return "deferred"
    return _admit_and_submit(paths, request, lane, claims=claims)


def _reconcile_conversation_pins(paths: GatewayPaths, requests: list[_PendingGatewayRequest], *,
                                durable_pins: tuple[ReadyConversationPin, ...] = ()) -> dict[str, ConversationPin]:
    conversations = {key for request in requests if (key := request_conversation_key(request.payload))}
    pending_ids = {request.path.stem for request in requests}
    for key, pin in admission.conversation_pins(conversations).items():
        if pin.request_id not in pending_ids:
            _prune_conversation_pin(paths, key, pin)
    for pin in durable_pins:
        admission.pin_conversation(
            pin.conversation, ConversationPin(pin.request_id, pin.lease_epoch, pin.thread_id, pin.execution_attempt_id),
            replace=False,
        )
    for request in requests:
        binding = request.payload.get("conversation_claim") if request.payload else None
        request_id = request.path.stem
        if (isinstance(binding, dict) and binding.get("schema_version") == "gateway_conversation_claim.v1"
                and binding.get("request_id") == request_id and binding.get("task_id") == f"gateway:{request_id}"):
            pin_gateway_conversation(request.payload, request_id, thread_id=str(binding.get("thread_id") or ""), replace=False)
        elif request.payload.get("id") == request_id and _pending_admission_attempt_id(request.payload):
            pin_gateway_conversation(request.payload, request_id, replace=False)
    return admission.conversation_pins(conversations)


def _maintain_conversation_pins(paths: GatewayPaths, limits: AdmissionLimits, scan_gate: GatewayInboxScanGate | None) -> None:
    now = time.monotonic()
    if scan_gate is not None:
        if now < scan_gate._next_pin_maintenance_at:
            return
        scan_gate._next_pin_maintenance_at = now + GATEWAY_LANE_DEFER_SECONDS
    deadline = now + limits.pin_maintenance_ms / 1000
    for _ in range(min(admission.pin_maintenance_count(), limits.pin_maintenance_entries)):
        if time.monotonic() >= deadline:
            break
        item = admission.next_pin_for_maintenance()
        if item is None:
            break
        _prune_conversation_pin(paths, *item)


def _prune_conversation_pin(paths: GatewayPaths, key: str, pin: ConversationPin) -> None:
    name = f"{pin.request_id}.json"

    def present() -> bool:
        return any(gateway_record_exists(directory / name) for directory in (paths.processing, paths.inbox))

    try:
        if present():
            return
        # 原回合锁内确认双处缺失，再按内存版本删除，避免搬运或重登期间误清钉住。
        with try_gateway_turn_transition(paths, pin.request_id) as acquired:
            if acquired and not present():
                admission.drop_stale_pins([(key, pin)])
    except OSError:
        return


# LLM: L04 只调整扫描内顺序，不改准入上限：到期、可运行、从未因处理租约失败（processing_failure_count==0，
#   保留失败上限与坏请求隔离）的恢复请求，在持有会话钉住或等待满 GATEWAY_RECOVERY_AGING_SECONDS 后，
#   每个 owner 每轮至多提升 GATEWAY_RECOVERY_SHARE_PER_OWNER_COUNT 条，按原 created_at 与新请求同级竞争；
#   年龄取持久的 requeued_at/not_before_at，跨回队和重启保留。其余顺序与 _pending_request_entry_sort_key 一致。
# 函数用途: 给本轮派发生成带老化与 owner 公平份额的顺序。
def _promoted_recovery_names(
    requests: list[_PendingGatewayRequest], pins: dict[str, ConversationPin], now: float,
) -> set[str]:
    shares: dict[tuple[str, str, str], int] = {}
    promoted: set[str] = set()
    for request in requests:
        if not _recovery_promotable(request, pins, now):
            continue
        owner = gateway_inbox_owner(request.payload)
        if shares.get(owner, 0) >= GATEWAY_RECOVERY_SHARE_PER_OWNER_COUNT:
            continue
        shares[owner] = shares.get(owner, 0) + 1
        promoted.add(request.path.stem)
    return promoted


def _fair_dispatch_order(
    requests: list[_PendingGatewayRequest], pins: dict[str, ConversationPin], now: float, *,
    promoted: set[str] | None = None,
) -> list[_PendingGatewayRequest]:
    if promoted is None:
        promoted = _promoted_recovery_names(requests, pins, now)
    if not promoted:
        return requests

    def order(request: _PendingGatewayRequest) -> tuple[int, float, str]:
        rank, created_at, name = _pending_request_entry_sort_key(request)
        return (1 if request.path.stem in promoted else rank, created_at, name)

    return sorted(requests, key=order)


# LLM: 只认结构化字段；坏计数按不可提升处理（不重置失败预算）。安全重启续跑本就排第一，不在此提升。
# 函数用途: 判断一条恢复请求本轮是否可以按老化/钉住提升。
def _recovery_promotable(request: _PendingGatewayRequest, pins: dict[str, ConversationPin], now: float) -> bool:
    payload = request.payload
    if request.busy or not payload or _pending_request_entry_sort_key(request)[0] != 2:
        return False
    if _request_deferred_until_later(request):
        return False
    failures = payload.get("processing_failure_count", 0)
    if isinstance(failures, bool) or not isinstance(failures, int) or failures != 0:
        return False
    pin = pins.get(request_conversation_key(payload))
    if pin is not None:
        identity = gateway_conversation_execution_identity(payload)
        return (
            pin.request_id == request.path.stem
            and pin.execution_attempt_id == identity["execution_attempt_id"]
            and pin.lease_epoch == identity["lease_epoch"]
        )
    ready_since = 0.0
    for key in ("requeued_at", "not_before_at"):
        try:
            ready_since = max(ready_since, float(payload.get(key) or 0.0))
        except (TypeError, ValueError):
            return False
    ready_since = ready_since or _request_created_at(payload, request.path)
    return now - _recovery_first_eligible_at(payload, ready_since) >= GATEWAY_RECOVERY_AGING_SECONDS



# 提交成功后转交执行器归还名额，认领或提交失败则由当前调用者释放。
def _admit_and_submit(
    paths: GatewayPaths,
    request: _PendingGatewayRequest,
    lane: tuple[AdmissionLimits, Callable[[GatewayClaim, str, str], None]],
    *,
    claims: GatewayClaimContinuations | None = None,
) -> str:
    limits, submit = lane
    user_key = request_user_key(request.payload)
    conversation_key = request_conversation_key(request.payload)

    # L02：结束目标/封存终态等记录事实在准入互斥之外读（受候选截止约束，锁忙按 target_turn_unavailable 排队）。
    blocked_reason = queued_steer_expiry.queued_steer_pre_acquire(paths, request.payload)
    if not blocked_reason:
        execution_identity = gateway_conversation_execution_identity(request.payload)
        overflow_workers = 0
        new_work = _deferrable_new_request(request.payload, execution_identity)
        if new_work:
            # 只给可延后的新请求计入本进程实占的一次性线程，停机和续片沿原责任收口。
            overflow_workers = sum(pool.overflow_active() for pool in (MODEL_CALL_POOL, TOOL_WAIT_POOL))
        blocked_reason = admission.try_acquire_report(
            user_key,
            limits.user_inflight,
            limits.global_inflight,
            conversation_key=conversation_key,
            owner_key=request_owner_key(request.payload),
            owner_limit=limits.owner_inflight or None,
            pool_can_acquire=partial(limits.pool_can_acquire, request.payload) if limits.pool_can_acquire is not None else None,
            request_id=request.path.stem,
            overflow_workers=overflow_workers,
            new_work_gate=memory_gate_for_new_work() if _memory_gated_request(request.payload, execution_identity) else None,
            **execution_identity,
        )
        if not blocked_reason and _steer_targets_turn(request.payload):
            # 目标回合可能在锁外读之后、占到会话名额之前结束；持名额复核一次，结束则归还名额走原过期收口。
            try:
                blocked_reason = queued_steer_expiry.queued_steer_pre_acquire(paths, request.payload)
            except BaseException:
                admission.release(user_key, conversation_key=conversation_key)
                raise
            if blocked_reason:
                admission.release(user_key, conversation_key=conversation_key)
    if blocked_reason == "expired_target_turn":
        try:
            with gateway_turn_transition(paths, request.path.stem):
                expired = queued_steer_expiry.expire_queued_steer_locked(paths, request.path, request.payload, retain_inbox=True, blocking=False)
            if expired is not None:
                return "expired" if queued_steer_expiry.project_expired_steer(paths, request.path.stem) else "blocked"
            return "raced"
        except (OSError, ValueError, RuntimeError, DataCorruptionError):
            # 原提交器的投影冲突也是单条欠账；保留inbox和冲突文件，让扫描继续。
            return "blocked"
    if blocked_reason:
        # 合法排队:把"仍在等准入"这一事实写成结构化字段,客户端据此续期而不是误判超时。
        _record_admission_wait(request, reason=blocked_reason)
        return "blocked"
    handed_off = False
    reserved = None
    try:
        scheduler = gateway_conversation_scheduler(paths)
        if scheduler is not None:

            candidate = Admit(user_key, conversation_key or request.path.stem, request.path.stem)
            action = scheduler.sequencer.decide(candidate).action
            if action == "retry":
                # 序列器试锁忙只是并行认领间的争用：不写等待原因，本条按忙延后（与记录锁截止同义）。
                return "busy"
            if action != "admit":
                _record_admission_wait(request, reason="conversation_busy")
                return "blocked"
            reserved = candidate
        # 工位可能在重启开始前入队。拿到名额后再核停领，已移动的请求始终移交。
        if claims is not None and (claims._closing or restart_draining()):
            if not claims._closing:
                _record_admission_wait(request, reason=RESTART_DRAIN_HOLD_REASON)
            return "deferred"
        claim = claim_request(paths, request.path, admission_snapshot=request.payload)
        if claim is None:
            return "raced"
        try:
            submit(claim, user_key, conversation_key)
        except Exception:
            _requeue_unsubmitted(paths, claim)
            raise
        handed_off = True
    finally:
        if not handed_off:
            # 移交前任何出口都归还名额。
            admission.release(user_key, conversation_key=conversation_key)
            if reserved is not None:

                scheduler.post(TurnFinished(reserved.owner_key, reserved.conversation_key, reserved.request_id))
    # 认领成功但途中遇到投影锁或入箱账本忙：仍已移交，只供驻留派发窗口收缩。
    return "contended" if claims is not None and getattr(claim, "contended", False) else "claimed"



# LLM: submit 抛错说明执行池没有收下（例如进程数到顶、起不来新线程），业务一步也没跑。处理租约跟着本进程走，进程活着它就不
#   过期，恢复流程不会来接；不放回待办，用户的这条消息就永远停在 processing。沿原代次短事务回队，保留优先级与会话顺序。
# 函数用途: 把已认领、但执行池没有收下的请求放回待办。
def _requeue_unsubmitted(paths: GatewayPaths, claim: GatewayClaim) -> None:
    transition = request_binding.GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    recovery.requeue_current_processing_request(
        paths, claim, transition, not_before_at=time.time() + GATEWAY_LANE_DEFER_SECONDS, preserve_priority=True,
        deferred_reason="executor_unavailable", preserve_pin_identity=True, lane_deferred=True,
    )


# LLM: 与 executor_overflow 计数同一口径：只有从未执行过、可以安全延后的新 ask 才算“新工作”；恢复、续跑、回队、
#   优先级 recovery 与指向某回合的插话都不算，它们承担既有责任，不被容量闸或内存闸延后。
# 函数用途: 判断一条待处理请求是不是可延后的新工作。
def _deferrable_new_request(payload: dict, execution_identity: dict) -> bool:
    return (payload.get("kind", "ask") == "ask" and not execution_identity["execution_attempt_id"]
            and execution_identity["lease_epoch"] == 0 and not payload.get("requeued_at")
            and str(payload.get("priority") or "").strip().lower() != "recovery"
            and not _steer_targets_turn(payload))


# LLM: S5-9 内存闸只拦可延后的新工作；已带取消标记的排队请求要靠认领走收口（取消即收口车道），不算新工作，永不延后。
# 函数用途: 判断一条待处理请求是否受内存余量闸约束。
def _memory_gated_request(payload: dict, execution_identity: dict) -> bool:
    return not payload.get("cancel_requested") and _deferrable_new_request(payload, execution_identity)


def _admission_record_identity(payload: dict) -> tuple:
    metadata = payload.get("metadata")
    target = metadata.get("expected_turn_id") if isinstance(metadata, dict) else None
    return (
        payload.get("id"), payload.get("kind"), request_user_key(payload), request_conversation_key(payload),
        payload.get(REQUEST_OWNER_KEY), payload.get("owner_id"), gateway_conversation_execution_identity(payload), target,
    )


def gateway_admission_snapshot_matches(path: Path, expected: dict, current: dict) -> bool:
    if _admission_record_identity(expected) != _admission_record_identity(current):
        return False
    if _request_deferred_until_later(_PendingGatewayRequest(path, current)):
        return False
    return not admission.pin_blocks(
        request_conversation_key(current), path.stem, **gateway_conversation_execution_identity(current),
    )


# LLM: 只看结构化 metadata.expected_turn_id；是否真能过期仍由 queued_steer_pre_acquire 按原合同判定。
# 函数用途: 判断请求是否是指向某个目标回合的排队插话，需要在占到会话名额后复核目标。
def _steer_targets_turn(payload: dict) -> bool:
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    target = metadata.get("expected_turn_id") if isinstance(metadata, dict) else None
    return isinstance(target, str) and bool(target.strip())


# LLM: 内存快照只可省略同原因节流写；真正写入仍沿原T→JSON重读/CAS，不能用扫描正文覆盖当前身份。
# 只按节流窗口决定是否再写一次,不按累计等待时长停止:停止续期等价于"前台报失败、后台照常执行",
# 那是隐式语义。权威收口由取消/终态/真实失活负责。
# 函数用途: 在被准入限流的排队请求上记录一次结构化"合法等待"信号(只做节流,不做累计上限)。
def _record_admission_wait(request: _PendingGatewayRequest, *, reason: str, deadline: float | None = None) -> None:
    fields = {
        "admission_wait_at": time.time(),
        "admission_wait_reason": str(reason or ""),
    }
    if isinstance(request.payload, dict) and request.payload and not _current_admission_wait_fields(request.payload, request.path, fields):
        return
    _write_admission_wait_field(request.path, fields, expected_payload=request.payload,
                                deadline=deadline)



# 函数用途: 判断请求是否已经带有进队顺序时间戳(created_at/submitted_at/requeued_at)。
def _has_queue_order_timestamp(payload: dict) -> bool:
    for key in ("created_at", "submitted_at", "requeued_at"):
        try:
            if float(payload.get(key) or 0.0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


# 函数用途: 等待起点=首次记录的时刻,缺失时回退请求进队时刻(created_at/submitted_at)。
def mark_pending_retry_wait(payload: dict, path: Path) -> None:
    """退避发表时记录等待事实，以后未到期无需再打开正文。"""
    if recovery.history_preparation_waiting(payload):
        reason = "history_preparation_waiting"
    elif _request_deferred_until_later(_PendingGatewayRequest(path, payload)):
        reason = "retry_backoff"
    else:
        return
    fields = {"admission_wait_at": time.time(), "admission_wait_reason": reason}
    payload.update(_current_admission_wait_fields(payload, path, fields))


def _admission_wait_since(payload: dict, request_path: Path) -> float:
    for key in ("admission_wait_since", "created_at", "submitted_at"):
        try:
            value = float(payload.get(key) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    try:
        return gateway_record_mtime(request_path)
    except OSError:
        return 0.0


# LLM: 排队路径统一持原T后再进JSON；C仍在原T内经过controller与lease。processing容量回队已持原T。
# 函数用途: 锁内复读当前排队记录再写等待，失败仅放弃信号，不产生执行许可。
def _write_admission_wait_field(request_path: Path, fields: dict[str, object], *,
                                expected_payload: dict | None = None, deadline: float | None = None) -> bool:
    identity_keys = ("id", "request_id", "kind", "user_id", REQUEST_OWNER_KEY, "owner_id", "metadata", "route", "execution_attempt_id", "lease", "cancel_requested")
    # LLM: 原JSON锁内再次核完整归属和claim未动；只增等候投影，不能借旧扫描覆盖新身份或复活取消。
    # 函数用途: 从当前同一排队记录计算节流后等待事实。
    def apply(current: dict) -> dict:
        require_standalone_request(current)
        if not current or current.get("cancel_requested") or current.get("execution_attempt_id"):
            raise ValueError("queue request is unreadable or cancelled")
        if expected_payload is not None and any(current.get(key) != expected_payload.get(key) for key in identity_keys):
            raise ValueError("queue request identity or claim changed")
        signal = {key: fields[key] for key in ("admission_wait_at", "admission_wait_reason", "admission_wait_error_code") if key in fields}
        return {**current, **_current_admission_wait_fields(current, request_path, signal)}

    try:
        if request_path.parent.name == "pending" and request_path.parent.parent.name == "requests":
            paths = gateway_paths_from_root(request_path.parent.parent.parent)
            with gateway_turn_transition(paths, request_path.stem):
                update_json_file_atomic(request_path, apply, require_existing=True)
        else:
            update_json_file_atomic(request_path, apply, require_existing=True)
        return True
    except BlockingIOError:
        if deadline is not None:
            raise
        return False
    except (OSError, ValueError, DataCorruptionError, StandaloneSourceUnproven):
        return False



# LLM: 一次等待只选一次时钟，优先monotonic；旧测试的SimpleNamespace缺该属性或为None时保持time回退。
# 函数用途: 返回本次终态等待使用的时钟函数，避免循环中混用时钟。
def _wait_clock() -> Callable[[], float]:
    return getattr(time, "monotonic", None) or time.time


# LLM: 只读canonical终态，projection不能结束等待；首次先读、每轮睡眠截到剩余预算，步长封顶200ms。
# 函数用途: 按20/50/100/200ms退避等待唯一终态，读到即返回，预算耗尽返回空。
def wait_for_gateway_response(paths: GatewayPaths, request_id: str, timeout: float) -> dict:
    hub = request_event_hub.hub_for_paths(paths)
    signal = hub.signal(("request", request_id)) if hub is not None else None
    path = paths.terminal / f"{request_id}.json"
    clock = _wait_clock()
    deadline = clock() + max(0.0, float(timeout))
    step = 0
    try:
        while True:
            payload = read_gateway_terminal_response_file(
                path, request_id=request_id, context="gateway.worker.terminal.read",
            )
            if payload:
                return payload
            remaining = deadline - clock()
            if remaining <= 0.0:
                return {}
            delay = _WAIT_POLL_STEPS_SECONDS[min(step, len(_WAIT_POLL_STEPS_SECONDS) - 1)]
            step += 1
            if signal is None:
                time.sleep(min(delay, remaining))
            else:
                signal.wait(min(hub.fallback_poll_seconds or delay, remaining))
    finally:
        if signal is not None:
            signal.close()


def _process_gateway_requests(
    agent: SimpleAgent,
    paths: GatewayPaths,
    *,
    worker_id: str = "gw-worker",
    scan_gate: GatewayInboxScanGate | None = None,
) -> int:
    ensure_gateway_folders(paths)
    if scan_gate is not None and not scan_gate.should_scan(paths.inbox):
        return 0
    processed = 0
    requests, deferred_present, _ = _ready_dispatch_page(paths, scan_gate)
    for request in requests:
        if request.busy or _request_deferred_until_later(request):
            deferred_present = True
            continue
        try:
            claimed = _process_gateway_request_path(agent, paths, request.path, worker_id, admission_snapshot=request.payload)
        except StandaloneSourceUnproven as error:
            _report_unsupported_request(request.path, error)
            continue
        except GatewayLockDeadlineExpired:
            deferred_present = True
            continue
        if claimed:
            processed += 1
    if scan_gate is not None:
        scan_gate.record_scan(paths.inbox, processed=processed, deferred_present=deferred_present)
    return processed


def record_discovered_ready_retry(paths: GatewayPaths, path: Path, payload: dict, *,
                                  deadline: float | None = None) -> None:
    """给发现的旧退避请求登记原准入等待事实，后台车道沿用原片剩余预算。"""
    started = time.monotonic()
    budget = GATEWAY_DISPATCH_LOCK_WAIT_SECONDS
    if deadline is not None:
        budget = min(budget, deadline - started)
        if budget <= 0:
            raise GatewayLockDeadlineExpired()
    with gateway_request_deadline_scope(budget, enqueued_at=started, cleanup=deadline is not None):
        _record_admission_wait(_PendingGatewayRequest(path, payload), reason="retry_backoff",
                               deadline=deadline)


def _ready_dispatch_page(paths: GatewayPaths, scan_gate: GatewayInboxScanGate | None, *,
                         include_pins: bool = False) -> tuple[list[_PendingGatewayRequest], bool, tuple[ReadyConversationPin, ...]]:

    background = scan_gate is not None and scan_gate.ready_reconcile_in_background
    notify_stale = scan_gate.note_ready_stale if background else None
    incomplete = False
    if not background:
        discovered = partial(record_discovered_ready_retry, paths)
        try:
            incomplete = reconcile_ready_slice(paths.inbox, discovered_future=discovered)
        except (OSError, ValueError, SQLiteError) as exc:
            logging.getLogger(__name__).debug("Gateway ready reconciliation deferred (%s): %s", type(exc).__name__, exc)
            incomplete = True
    after = scan_gate._ready_cursor if scan_gate else None
    now = time.time()
    try:
        page = select_ready_requests(paths.inbox, now=now, after=after, include_pins=include_pins and not background,
                                     include_dirty=background)
        if page.stale_names:
            if background:
                if notify_stale is not None:
                    notify_stale(page.stale_names)
            else:
                incomplete = reconcile_ready_slice(paths.inbox, stale_names=page.stale_names) or incomplete
                page = select_ready_requests(paths.inbox, now=now, after=after, include_pins=include_pins)
    except (OSError, ValueError, SQLiteError) as exc:
        if notify_stale is not None:
            notify_stale(())
        logging.getLogger(__name__).debug("Gateway ready page unavailable (%s): %s", type(exc).__name__, exc)
        page = ReadySelection((), True, None, after)
    checked = page
    if background:
        try:
            checked = scan_gate._ready_recheck.step(
                paths.inbox, page, now=now, include_pins=include_pins, moved=scan_gate.moved_names,
            )
        except (OSError, ValueError, SQLiteError) as exc:
            logging.getLogger(__name__).debug("Gateway pending IDs unavailable (%s): %s", type(exc).__name__, exc)
            if include_pins:
                checked = ReadySelection(tuple((path, payload) for path, payload in page.candidates
                                               if not request_conversation_key(payload)), True, None)
    if scan_gate is not None:
        scan_gate._ready_cursor = page.cursor
        scan_gate._next_due = min((due for due in (page.next_due, checked.next_due) if due is not None), default=None)
    requests = []
    for path, payload in checked.candidates:
        if not _lock_sidecar_is_safe(path):
            continue
        try:
            require_standalone_request(payload)
        except StandaloneSourceUnproven as error:
            _report_unsupported_request(path, error)
            continue
        requests.append(_PendingGatewayRequest(path, payload))
    requests.sort(key=_pending_request_entry_sort_key)
    return requests, incomplete or page.more or checked.more, checked.pins


def _report_unsupported_request(path, error):
    side_effect_logging._report_gateway_side_effect_error("request_admission", path.stem, error)


# LLM: 仅只读lstat检查伴随.lock是否为常规文件（或不存在），不创建文件、不阻塞FIFO、不跟随符号链接。
# 函数用途: 校验请求伴随锁文件未被替换为符号链接或管道。
def _lock_sidecar_is_safe(request_path: Path) -> bool:
    lock_path = request_path.with_name(f"{request_path.name}.lock")
    try:
        return stat.S_ISREG(os.lstat(lock_path).st_mode)
    except FileNotFoundError:
        return True
    except OSError:
        return False


# LLM: 排序只读结构化字段：安全重启接班的续跑回合最先（它们在重启前已在跑，且同会话后来的消息必须排在它后面），
# 其次新请求，最后普通崩溃恢复（防止毒请求挡住新工作）。改动须同步 test_gateway_safe_restart.py。
# 函数用途: 给待派发请求排序，决定下一轮先认领谁。
def _pending_request_entry_sort_key(request: _PendingGatewayRequest) -> tuple[int, float, str]:
    payload = request.payload or {}
    priority = str(payload.get("priority") or "").strip().lower()
    is_recovery = priority == "recovery" or bool(payload.get("requeued_at"))
    marker = payload.get("active_turn_recovery")
    cause = str(marker.get("cause") or "") if isinstance(marker, dict) else ""
    rank = 0 if is_recovery and cause == GATEWAY_SAFE_RESTART_CAUSE else (2 if is_recovery else 1)
    created_at = _request_created_at(payload, request.path)
    return (rank, created_at, request.path.name)


def _request_created_at(payload: dict, request_path: Path) -> float:
    for key in ("created_at", "submitted_at", "requeued_at"):
        try:
            value = float(payload.get(key) or 0.0)
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        if value:
            return value
    try:
        return gateway_record_mtime(request_path)
    except OSError:
        return 0.0


def _request_deferred_until_later(request: _PendingGatewayRequest) -> bool:
    payload = request.payload
    if not payload or payload.get("cancel_requested") is True:
        return False
    try:
        not_before = float(payload.get("not_before_at") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return False
    _key, _generation, _deferred, retry_deadline = payload_provider_backoff_fields(payload)
    if retry_deadline > 0:
        not_before = min(not_before, retry_deadline)
    return bool(not_before and time.time() < not_before)


_OWNER_POOL_LOCK = threading.Lock()
_LOCAL_MAIN_USER_IDS = frozenset({"local-agent"})


class OwnerScopeUnavailableError(RuntimeError):
    """远程用户请求无法建立隔离 owner 时 fail-closed，禁止回退到共享 main agent。"""

    error_code = "OWNER_SCOPE_UNAVAILABLE"


def _resolve_request_agent(agent, request_payload: dict, lease_stack: ExitStack | None = None, *,
                           managed_paths=None, managed_ready_only: bool = False):
    """按请求 owner 取作用域 agent(多用户飞书 per-用户隔离)。

    本机/单 owner 请求没有远程 channel 身份时走基础 agent。开启后:飞书用户 A/B 各跑在自己
    owner 作用域的 agent 上,home/记忆/数据/成本/审计天然隔离；远程身份缺失或 owner agent
    建立失败必须 fail-closed，绝不回退到共享 main agent 串户。
    """
    owner = _resolve_request_owner_identity(agent, request_payload)
    if isinstance(lease_stack, _ClaimOwnerLeases) and lease_stack.previous is not None:
        if lease_stack.previous.owner != owner or MANAGED_BUSINESS_INGRESS_KEY in request_payload:
            raise OwnerScopeUnavailableError("等待构造期间请求归属已变化，请核对原请求身份。")
    if MANAGED_BUSINESS_INGRESS_KEY in request_payload:
        if managed_paths is None or lease_stack is None:
            raise OwnerScopeUnavailableError("受管请求需要同一原受理路径和 owner 租用。")
        try:
            managed = managed_portal.managed_ingress_owner(request_payload)
            read_options = {"blocking": False} if managed_ready_only else {}
            if managed != owner or not input_delivery_service.require_gateway_prepared_identity(
                    managed_paths, request_payload, **read_options):
                raise worker_errors.HostAPIError("GATEWAY_WORKSPACE_INVALID", 403, message="受管执行缺少匹配的原受理回执。")
            if managed_ready_only:
                pool = getattr(agent, "_managed_owner_pool", None)
                pinned = lease_stack.enter_context(pool.acquire_pinned(managed, resident_only=True)) if pool else None
            else:
                pool = managed_owner_runtime.managed_owner_pool_for_agent(agent)
                pinned = lease_stack.enter_context(pool.acquire_pinned(managed))
            if pinned is not None:
                lease_stack.enter_context(managed_owner_generation.bind_managed_owner_generation(pinned._managed_owner_generation))
            return pinned
        except worker_errors.HostAPIError as error:
            rejected = OwnerScopeUnavailableError(error.message)
            rejected.error_code = error.code
            raise rejected from error
    return _resolve_request_agent_for_owner(agent, owner, lease_stack)


# LLM: Agent与无业务Agent的C共用下方唯一解析实现；已落盘host owner先于热配置和绑定查询，不能因重放换归属。
# 函数用途: 按当前可信请求事实解析本次实际使用的唯一 owner 身份，但不创建作用域 Agent。
def _resolve_request_owner_identity(agent, request_payload: dict):
    return _resolve_request_owner_from_config(
        getattr(agent, "config", None), request_payload,
        getattr(getattr(agent, "home_paths", None), "root", None),
    )


# LLM: 首次认证入口与原C控制面共用当前main规则；冻结owner优先，C可传同次原安全读快照，默认查询不新增读取。
# 函数用途: 用可信配置和数据根解析owner，不创建业务Agent、用户目录或会话。
def _resolve_request_owner_from_config(config, request_payload: dict, home_root=None, *, binding_snapshot=None):

    fixed = frozen_request_owner(request_payload)
    if fixed is not None:
        return fixed

    base_owner = owner_identity_from_config(config)
    if not bool(getattr(config, "gateway_per_user_owner_scoping", False)):
        return base_owner
    if _admin_channel_identity_from_config(config, home_root, request_payload, binding_snapshot=binding_snapshot) is not None:
        # 已用管理员密码绑定的 IM 私聊按本机主用户运行；精确匹配只在 base owner 为 local/main 时成立。
        return base_owner
    owner = _owner_from_request(None, request_payload)
    if owner is None:
        if _is_remote_channel_request(request_payload):
            raise OwnerScopeUnavailableError(
                "远程通道请求缺少可信 user_id/channel，已拒绝共享 owner 回退"
            )
        return base_owner
    return owner


def _is_transient_owner_resolution_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if isinstance(
            current,
            (
                PoolCapacityExceededError,
                BlockingIOError,
                TimeoutError,
            ),
        ):
            return True
        if isinstance(current, SQLiteError):
            code = getattr(current, "sqlite_errorcode", None)
            if type(code) is int and (code & 0xFF) in {5, 6}:
                return True
            msg = str(current).lower()
            if "database is locked" in msg or "database table is locked" in msg or "busy" in msg:
                return True
        err_code = str(getattr(current, "error_code", "") or "").strip()
        if err_code in {
            "OWNER_CAPACITY_UNAVAILABLE",
            "SUBAGENT_RUN_INDEX_UNAVAILABLE",
            "RUNTIME_DB_RECOVERY_DEFERRED",
            "RUNTIME_DATABASE_BUSY",
        }:
            return True
        # 只沿着显式原因链（__cause__）追踪，不把隐式异常上下文（__context__）误判成瞬态。
        current = getattr(current, "__cause__", None)
    return False


class _ClaimOwnerLeases(ExitStack):
    """仅可停泊的请求使用，重入仍走原身份解析及原子租用。"""

    def __init__(self, previous):
        ExitStack.__init__(self)
        self.previous = previous


# LLM: Persisted owner identity remains authoritative; transient pool/SQLite/index errors keep their transient type so workers can requeue.
# 函数用途: 取得唯一owner实例，可将原子租用交给调用方栈；瞬时容量/锁冲突不误判成永久身份错误。
def _resolve_request_agent_for_owner(agent, owner, lease_stack: ExitStack | None = None):

    base_owner = owner_identity_from_config(getattr(agent, "config", None))
    if owner == base_owner:
        return agent
    _record_active_owner(agent, owner)  # 登记进共享活跃表,让后台主代理循环能逐 owner tick 叫回
    try:
        if isinstance(lease_stack, _ClaimOwnerLeases):
            if lease_stack.previous is not None:
                lease_stack.previous.future.result()  # 只传播构造错误，旧代可能已经退役。
                lease_stack.previous = None
            return lease_stack.enter_context(_owner_pool(agent).acquire_pinned(owner, foreground=True))
        if lease_stack is not None:
            return lease_stack.enter_context(_owner_pool(agent).acquire_pinned(owner))
        return _owner_pool(agent).get(owner)
    except owner_scoped_pool.OwnerBuildPending:
        raise
    except Exception as exc:
        if _is_transient_owner_resolution_error(exc):
            raise
        raise OwnerScopeUnavailableError(
            f"无法建立 owner 隔离 agent(provider={owner.provider}, kind={owner.owner_kind})"
        ) from exc


# LLM: Passive projections may reuse an already resident owner Agent, but must
# not create one or record a hard active-owner fact. Mutation and model work must
# continue through _resolve_request_agent_for_owner so security state is loaded.
# 函数用途: 给空闲状态查询复用已加载的用户 Agent；冷用户直接返回空，不触发完整初始化。
def _resolve_loaded_request_agent_for_owner(agent, owner):

    base_owner = owner_identity_from_config(getattr(agent, "config", None))
    if owner == base_owner:
        return agent
    pool = getattr(agent, "_owner_pool", None)
    if pool is None:
        return None
    return pool.peek(owner)


def _is_remote_channel_request(request_payload: dict) -> bool:
    metadata = request_payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    channel = str(metadata.get("channel") or "").strip().lower()
    if not channel:
        return False
    return channel not in _BASE_OWNER_CHANNELS


def _record_active_owner(agent, owner) -> None:
    """把解析出的 scoped owner 记进共享活跃登记表(best-effort,永不因登记失败影响请求处理)。

    登记表由网关后台循环启动时挂到共享 context.agent 上并同步到各 worker agent(见 gateway_loops);
    没挂(单元测试/未接线)则静默跳过。"""
    registry = getattr(agent, "_active_owner_registry", None)
    if registry is None:
        return
    try:
        registry.record(owner)
    except Exception:
        pass


def _note_completed_owner_turn(agent, request_agent):
    """从已绑定实例取规范身份，不重读请求、不物化 owner、不延长租期。"""
    registry = getattr(agent, "_active_owner_registry", None)
    if registry is None:
        return
    try:
        home = request_agent.home_paths
        owner_id = home.owner_id or home.owner_home_dir.relative_to(home.owners_dir).as_posix()
        registry.note_completed_turn(owner_identity_from_owner_id(owner_id))
    except Exception:  # noqa: BLE001 维护提示不能改写业务提交或遮住原异常。
        pass


def _owner_from_request(agent, request_payload: dict):
    """从结构化通道身份构造 per-user 或 per-group owner；匿名/缺字段返回 None。

    p2p/private 使用发件 user_id；群聊使用通道提供的 chat_id。决策只认 adapter 传来的结构化
    chat_type/chat_id，不从 conversation_id 或自然语言猜测。本机 thin TUI 也可以显式携带
    ``local/user/<id>``；只有固定的 ``local-agent`` 才代表基础 ``local/main``。
    """
    meta = (
        request_payload.get("metadata") if isinstance(request_payload.get("metadata"), dict) else {}
    )
    user_id = str(request_payload.get("user_id") or meta.get("user_id") or "").strip()
    channel = str(meta.get("channel") or "").strip()
    if not user_id or user_id == "anonymous" or not channel:
        return None
    normalized_channel = channel.casefold()
    # chat/cli/http 仍是基础 owner 的不同内部入口。local 则同时承担两种结构化身份：
    # local-agent 是基础 local/main；local + 其他显式 user_id 是本机多用户 thin TUI。
    # 两者不能只按 channel 合并，否则客户端虽已投影 owner，服务端仍会把记忆、任务、
    # 会话和子代理全部写回 local/main，形成真实串户。
    if normalized_channel in _BASE_OWNER_CHANNELS and (
        normalized_channel != "local" or user_id.casefold() in _LOCAL_MAIN_USER_IDS
    ):
        return None

    chat_type = str(meta.get("channel_chat_type") or "").strip().lower()
    chat_id = str(meta.get("channel_chat_id") or "").strip()
    if chat_type not in {"", "p2p", "private"} and chat_id:
        return OwnerIdentity.provider_group(normalized_channel, chat_id)
    return OwnerIdentity.provider_user(normalized_channel, user_id)


# LLM: 仅适配Agent的真实配置到同一管理员目标门，不创建Agent或读取绑定文件。
# 函数用途: 判断本 Gateway 是否允许 IM 私聊通过管理员密码成为本机管理员。
def admin_channel_identity_enabled(agent) -> bool:
    return _admin_channel_identity_enabled_for_config(getattr(agent, "config", None))


# LLM: 只认服务端核实的管理员私聊绑定（_admin_channel_identity_from_config，同 /admin 与交互审批的唯一读口）和
#   本机主 owner 的有效访问模式：local/main 的 /permissions 选择先经 permission_config 覆盖 config.access_mode（与回合工具
#   同一映射，默认确认/自主工作不是 full-access），再走 resolve_owner_scope_and_access 对 local/main 的同一规则；
#   读不出绑定或权限配置一律按否（显示 basename）。
#   binding_snapshot 是调用方本次已读的绑定快照（C 受理），给了就不再读文件。不读正文、不建目录、不物化 Agent。
# 函数用途: 判断一条 IM 请求是否来自已绑定管理员私聊、且本机主 owner 处于 full-access（S12 路径展示例外的前提）。
def admin_private_full_access_from_config(config, home_root, request_payload: dict, *, binding_snapshot=None) -> bool:
    try:
        if _admin_channel_identity_from_config(
                config, home_root, request_payload, binding_snapshot=binding_snapshot) is None:
            return False
        main_owner = owner_resolver.resolve_owner_home(home_root, owner_resolver.OwnerIdentity.local_main())
        config = approval_mode.permission_config(config, SimpleNamespace(
            owner_provider="local", owner_kind="main", owner_tool_policy_json=main_owner.tool_policy_json))
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    local_main = SimpleNamespace(owner_provider="local", owner_kind="main", owner_home_dir="")
    return owner_access.resolve_owner_scope_and_access(local_main, config)[1] == "full-access"


# LLM: 只在首次受理时调用（_prepare_http_gateway_input）；重放沿已保存的冻结请求，
#   不再读绑定。只把明确 p2p 的 basename 升为 full，群聊、未知会话类型和其它取值都不动。
# 函数用途: 判断这条待冻结的请求是否应把 host_path_display 从 basename 升为 full（S12）。
def admin_private_host_paths(config, home_root, payload: dict, *, binding_snapshot=None) -> bool:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return (metadata.get("host_path_display") == "basename"
            and str(metadata.get("channel_chat_type") or "").strip().lower() == "p2p"
            and admin_private_full_access_from_config(config, home_root, payload, binding_snapshot=binding_snapshot))


# LLM: 判据全是结构化事实：IM 私聊身份、配置开关 admin_channel_identity_enabled、全局数据根里的管理员密码文件、绑定表；不看正文。
#   调用方可能是按用户隔离的 agent（owner 池把它的 owner 字段改成了该用户），所以这里不做“基础 owner 是 local/main”的判断：
#   密码只能由 local/main 的 CLI 设置，未设密码就不提示。/admin 本就在公开命令帮助里；已绑定、群聊、未设密码或开关关闭都返回空串。
# 函数用途: 给还没绑定管理员的 IM 私聊报错补一句 /admin 指引，让管理员不用排查就知道下一步。
def admin_binding_hint_for_request(agent, request_payload: dict) -> str:
    identity = private_channel_identity(request_payload) if isinstance(request_payload, dict) else None
    if identity is None or not bool(getattr(getattr(agent, "config", None), "admin_channel_identity_enabled", False)):
        return ""
    home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    if not home_root:
        return ""

    if admin_channel_identity.find_admin_channel_identity(home_root, *identity) is not None:
        return ""
    return request_errors.ADMIN_BINDING_HINT if admin_password.admin_password_status(home_root).get("configured") else ""


def _config_without_runtime_paths(agent):
    """克隆基础 config 但把已解析的 owner 运行时路径字段(local_store_path/memory_path 等)清空。

    基础 agent 的 __init__ 把这些字段写成了基础 owner(main)的路径,且 resolve_runtime_paths 把"已有值"
    当 override 不再重解析。若池直接克隆这份已固化的 config,作用域 agent 会沿用 main 的 local_store/记忆
    → 不隔离。清空它们,作用域 agent 才会按各自 owner 的 home 重新解析(真隔离)。my_agent_home 是输入
    不在解析字段里,不动。
    """
    fields = getattr(getattr(agent, "runtime_path_resolution", None), "paths", {}) or {}
    config = agent.config
    declared = config.__dataclass_fields__
    resets = {name: "" for name in fields if name in declared}
    return fast_replace(config, **resets)


def _owner_pool(agent):
    """懒建并缓存挂在基础 agent 上的 owner 池(线程安全双检;多 worker 首次并发只建一个)。"""
    pool = getattr(agent, "_owner_pool", None)
    if pool is not None:
        return pool
    with _OWNER_POOL_LOCK:
        pool = getattr(agent, "_owner_pool", None)
        if pool is None:

            pool = owner_scoped_pool.OwnerScopedAgentPool(
                _config_without_runtime_paths(agent),
                agent.root,
                workspace_roots=getattr(agent, "workspace_roots", None),
                # Adapter daemon 是基础 Gateway 的进程级事实；scoped owner 只继承其只读健康源，
                # 自己的 registry、凭据配置和 conversation binding 仍在独立 agent 内。
                channel_runtime_health_provider=getattr(
                    agent,
                    "_channel_runtime_health_provider",
                    None,
                ),
            )
            agent._owner_pool = pool
        return pool


@sqlite_request_scope()
def _process_gateway_request_path(
    agent: SimpleAgent,
    paths: GatewayPaths,
    request_path: Path,
    worker_id: str,
    *,
    admission_snapshot: dict | None = None,
) -> bool:
    claim = claim_request(paths, request_path, admission_snapshot=admission_snapshot)
    if claim is None:
        return False
    # §6-A 量化探针:worker 忙数 gauge(上限=gateway_global_inflight_limit 两层限流)。贴着这个上限跑
    # =顶层槽位饱和,超出的并发用户只能在 pending 里排队。
    gateway_worker_busy(1)
    try:
        return _process_claimed_gateway_request_path(
            agent,
            paths,
            claim.path,
            worker_id,
            claim=claim,
        )
    finally:
        gateway_worker_busy(-1)


# LLM: 同词法pending槽涵盖handler后收尾；已有cause保持，finish或读回失败不签接收，原Future继续持同outer债务。
# 函数用途: 处理准确claim并固定owner租用；业务前容量不足回队，其余异常保留原终态与清理责任。
@sqlite_request_scope()
def _process_claimed_gateway_request_path(
    agent: SimpleAgent,
    paths: GatewayPaths,
    processing_path: Path,
    worker_id: str,
    *,
    claim: GatewayClaim | None = None,
) -> bool:
    return finish_immediate_steps(_process_claimed_gateway_request_path_steps(agent, paths, processing_path, worker_id, claim=claim, park=False))


def _fail_owner_scope_unavailable(
    paths: GatewayPaths,
    processing_path: Path,
    request_record: dict,
    exc: BaseException,
    *,
    request_id: str,
    expected_attempt_id: str,
    expected_lease_epoch: int,
) -> bool:
    response = gateway_owner_scope_error_response(
        processing_path, request_record, exc, request_id=request_id,
    )
    _finish_claimed_gateway_request(
        paths, processing_path, request_id, response,
        expected_execution_attempt_id=expected_attempt_id,
        expected_lease_epoch=expected_lease_epoch,
    )
    return True


def _transient_owner_resolution_retry_count(request_record: dict) -> int:
    raw = request_record.get("owner_resolution_retry_count")
    if isinstance(raw, bool) or type(raw) is not int or raw <= 0:
        return 0
    return raw


def _requeue_or_fail_transient_owner_resolution(
    agent,
    paths: GatewayPaths,
    processing_path: Path,
    request_record: dict,
    exc: BaseException,
    *,
    request_id: str,
    expected_attempt_id: str,
    expected_lease_epoch: int,
) -> bool:
    retries = _transient_owner_resolution_retry_count(request_record)
    retry_limit = 3
    if retries >= retry_limit:
        scoped_exc = OwnerScopeUnavailableError(
            f"瞬时建立 owner 隔离 agent 连续 {retries + 1} 次失败，已达重试上限: {exc}"
        )
        scoped_exc.__cause__ = exc
        return _fail_owner_scope_unavailable(
            paths,
            processing_path,
            request_record,
            scoped_exc,
            request_id=request_id,
            expected_attempt_id=expected_attempt_id,
            expected_lease_epoch=expected_lease_epoch,
        )
    config = getattr(agent, "config", None)
    base_delay = recovery._provider_transient_resume_delay(retries + 1, config=config)
    delay = recovery._jittered_delay(base_delay, config=config)
    due = time.time() + max(delay, 1.0)
    return _requeue_owner_capacity(
        paths,
        processing_path,
        request_record,
        not_before_at=due,
        owner_resolution_retry_count=retries + 1,
    )


def _process_claimed_gateway_request_path_steps(
    agent: SimpleAgent,
    paths: GatewayPaths,
    processing_path: Path,
    worker_id: str,
    *,
    claim: GatewayClaim | None = None,
    park=True,
):
    previous = None
    while True:
        leases = _ClaimOwnerLeases(previous) if park else ExitStack()
        # 恢复时只让租用栈持有构造 Future，以便查错后立即释放旧代。
        previous = None
        previous = yield from _process_claimed_slice(agent, paths, processing_path, worker_id, claim, park, leases)
        if not isinstance(previous, owner_scoped_pool.OwnerBuildPending):
            return previous
        # 未进业务、未取得 pin。释放工位，醒来重新读取原领取、取消和身份。
        yield ParkedFutureGroup([previous.future])


def _process_claimed_slice(agent, paths, processing_path, worker_id, claim, park, leases):
    if (claim is None or processing_path != claim.path
            or processing_path != paths.processing / f"{claim.request_id}.json"
            or not claim.execution_attempt_id or claim.lease_epoch <= 0):
        return False
    request_id = claim.request_id
    expected_attempt_id, expected_lease_epoch = claim.execution_attempt_id, claim.lease_epoch
    scheduler = gateway_conversation_scheduler(paths, agent)
    retry = _claim_retry_steps(park)
    while True:
        request_report = read_json_file_report(processing_path, context="gateway.worker.request.read", blocking=False)
        if request_report.lock_busy or request_report.transient:
            yield from next(retry)
            continue
        if request_report.load_error is not None:
            settled = _close_unreadable_claim(paths, claim)
            if settled is None:
                yield from next(retry)
                continue
            return settled
        request_payload = request_report.payload
        if not _matches_worker_claim(request_payload, request_id, expected_attempt_id, expected_lease_epoch, claim.lease_owner):
            return False
        break
    require_standalone_request(request_payload)
    identity_error = request_payload.get("request_identity_error")
    if isinstance(identity_error, dict):
        response = gateway_request_identity_error_response(
            processing_path,
            request_payload,
            identity_error,
            request_id=request_id,
        )
        _finish_claimed_gateway_request(
            paths,
            processing_path,
            request_id,
            response,
            expected_execution_attempt_id=expected_attempt_id,
            expected_lease_epoch=expected_lease_epoch,
        )
        return True
    if bool(request_payload.get("cancel_requested")):
        with register_interruptible(conversation_request_interrupt_name(request_id)):
            response = _handle_gateway_request(
                agent,
                processing_path,
                refresh_lease=False,
                worker_id=worker_id,
            )
        with ExitStack() as leases:
            _finish_claimed_gateway_request(
                paths,
                processing_path,
                request_id,
                response,
                conversation_store=_conversation_store_for_request(agent, request_payload, paths, leases),
                expected_execution_attempt_id=expected_attempt_id,
                expected_lease_epoch=expected_lease_epoch,
            )
        return True

    with leases:
        try:
            request_agent = _resolve_request_agent(agent, request_payload, leases, **(
                {"managed_paths": paths} if MANAGED_BUSINESS_INGRESS_KEY in request_payload else {}))
        except owner_scoped_pool.OwnerBuildPending as pending:
            return pending.with_traceback(None)
        except OwnerScopeUnavailableError as exc:
            return _fail_owner_scope_unavailable(
                paths,
                processing_path,
                request_payload,
                exc,
                request_id=request_id,
                expected_attempt_id=expected_attempt_id,
                expected_lease_epoch=expected_lease_epoch,
            )
        except Exception as exc:
            if isinstance(exc, PoolCapacityExceededError):
                return _requeue_owner_capacity(paths, processing_path, request_payload)
            if _is_transient_owner_resolution_error(exc):
                return _requeue_or_fail_transient_owner_resolution(
                    agent,
                    paths,
                    processing_path,
                    request_payload,
                    exc,
                    request_id=request_id,
                    expected_attempt_id=expected_attempt_id,
                    expected_lease_epoch=expected_lease_epoch,
                )
            raise

        epoch_binding = _stamp_claim_owner_epoch(request_agent, processing_path, request_payload, expected_attempt_id)
        captured_epoch = epoch_binding[1] if epoch_binding is not None else 0
        if scheduler is not None:
            candidate = Admit(request_user_key(request_payload), request_conversation_key(request_payload) or request_id,
                              request_id, expected_attempt_id, captured_epoch)
            for delay in (*_WAIT_POLL_STEPS_SECONDS, None):
                decision = scheduler.sequencer.decide(candidate)
                if decision.action != "retry":
                    break
                if delay is None:
                    break
                yield from _wait_claim_retry(delay, park)
            if decision.action == "already_running":
                return False
            if decision.action != "admit":
                provisional = (request_id, "", 0)
                if decision.action in ("defer", "retry"):
                    return (yield from _requeue_actor_deferred(paths, claim, request_payload, provisional, retry))
                # Stop 持有原请求的收尾权，拒绝该回合时不能让它重新进入业务车道。
                _release_claimed_gateway_actor(paths, processing_path, request_payload, expected_attempt_id,
                                               actor_target=provisional)
                return False
        else:
            candidate = None
            decision = None

        actor_target = (request_id, expected_attempt_id, captured_epoch)
        currency = ActorCurrency.LOCK_BUSY
        try:
            for delay in (*_WAIT_POLL_STEPS_SECONDS, None):
                permanent_read_error = False
                try:
                    with gateway_request_deadline_scope(GATEWAY_DISPATCH_LOCK_WAIT_SECONDS), gateway_turn_transition(paths, request_id):
                        current = read_json_file_report(processing_path, context="gateway.worker.actor.claim", blocking=False)
                        if current.load_error is None:
                            same_claim = _matches_worker_claim(current.payload, request_id, expected_attempt_id,
                                                               expected_lease_epoch, claim.lease_owner)
                            if not same_claim:
                                currency = ActorCurrency.SUPERSEDED
                            elif scheduler is not None:
                                currency = scheduler.sequencer.check_currency(
                                    candidate.conversation_key, decision.expected_seq, target=actor_target,
                                )
                            else:
                                currency = ActorCurrency.CURRENT
                            if currency is not ActorCurrency.LOCK_BUSY:
                                if (currency is ActorCurrency.CURRENT and epoch_binding is not None
                                        and getattr(request_agent.config, "owner_epoch_fence_enabled", False)):
                                    require_current(epoch_binding[0], captured_epoch)
                                break
                        else:
                            permanent_read_error = not (current.lock_busy or current.transient)
                except BlockingIOError:
                    currency = ActorCurrency.LOCK_BUSY
                if permanent_read_error:
                    settled = _close_unreadable_claim(paths, claim, actor_target=actor_target)
                    if settled is not None:
                        if not settled:
                            _release_claimed_gateway_actor(paths, processing_path, request_payload, expected_attempt_id,
                                                           actor_target=actor_target)
                        return settled
                if delay is not None:
                    yield from _wait_claim_retry(delay, park)
        except BaseException:
            if candidate is not None:
                scheduler.post(TurnFinished(candidate.owner_key, candidate.conversation_key,
                                             request_id, expected_attempt_id, captured_epoch))
            raise
        if currency in (ActorCurrency.ACTIVE_VERSION_ADVANCED, ActorCurrency.LOCK_BUSY):
            return (yield from _requeue_actor_deferred(paths, claim, request_payload, actor_target, retry))
        if currency is not ActorCurrency.CURRENT:
            _release_claimed_gateway_actor(paths, processing_path, request_payload, expected_attempt_id,
                                           actor_target=actor_target)
            return False

        timing = note_gateway_request_stage(processing_path, request_payload, "dispatched_at",
            at=float(request_payload.get("lease_started_at") or time.time()))
        context = _ClaimedGatewayRequestContext(
            request_agent, processing_path, request_payload, request_id,
            claim.lease_owner or worker_id,
            captured_epoch,
        )
        with (request_epoch_scope(*epoch_binding) if epoch_binding is not None else nullcontext()):
            expected = (expected_attempt_id, expected_lease_epoch)
            try:
                if park:
                    return (yield from _execute_claimed_gateway_request_steps(context, paths, timing, expected))
                return _execute_claimed_gateway_request(context, paths, timing, expected)
            finally:
                # 停泊时不提前通知；退出执行和前台作用域后才补发，受管请求仍沿原受管路径。
                if MANAGED_BUSINESS_INGRESS_KEY not in request_payload:
                    _note_completed_owner_turn(agent, request_agent)


def _close_unreadable_claim(paths, claim, *, actor_target=None):
    """只有仍指向领取原件的永久坏件可由这名 worker 结清。"""
    with try_gateway_turn_transition(paths, claim.request_id) as acquired:
        if not acquired:
            return None
        report = read_json_file_report(claim.path, context="gateway.worker.request.recheck", blocking=False)
        if report.lock_busy or report.transient:
            return None
        if report.load_error is None:
            return None if _matches_worker_claim(report.payload, claim.request_id, claim.execution_attempt_id,
                                                  claim.lease_epoch, claim.lease_owner) else False
        payload = claim.source_payload
        if (payload is None or claim.source_identity is None
                or queue_service.claimed_file_identity(claim.path) != claim.source_identity):
            # 保留原占位直到恢复器处理坏件，旧 Future 无权替恢复器挑选当前代次。
            return None
        if gateway_terminal_exists(paths, claim.path.name):
            return False
        response = gateway_request_load_error_response(claim.path, report.load_error)
        response["final_request_load_error"] = report.load_error
        terminal = recovery._terminal_gateway_request_payload(claim.request_id, payload, response)
        # 先按现有格式封存到原热件。终态发布中断时，恢复器看到的仍是这份确切代次。
        write_json_file_atomic(claim.path, terminal, durability="state")
        with recovery_pending_index.publishing_terminal_projection(paths.root, claim.request_id):
            recovery._commit_gateway_terminal_request(paths, claim.path, paths.failed, claim.request_id, terminal)
            from ..backends.provider_backoff import release_provider_backoff_probe

            release_provider_backoff_probe(claim.request_id, wake=True)
            request_timeline.complete(claim.request_id)
            request_event_hub.notify_committed(paths, claim.request_id, "terminal", ref={"attempt_id": claim.execution_attempt_id})
            _release_claimed_gateway_actor(paths, claim.path, payload, claim.execution_attempt_id, terminal=True,
                                           actor_target=actor_target)
            _publish_claimed_terminal_projections(paths, claim.request_id, response)
    return True


def _matches_worker_claim(payload, request_id, attempt_id, epoch, owner=None) -> bool:
    return bool(attempt_id and epoch and payload.get("status") == "processing" and payload.get("id") == request_id
                and payload.get("execution_attempt_id") == attempt_id and type(payload.get("lease_epoch")) is int
                and payload["lease_epoch"] == epoch
                and (owner is None or payload.get("lease_owner") == owner))


def _claim_retry_steps(park):
    # 保留原 Future 和准入占位。正常派发让出执行工位，由既有续片计时器唤醒。
    for delay in chain(_WAIT_POLL_STEPS_SECONDS, repeat(GATEWAY_LANE_DEFER_SECONDS)):
        yield _wait_claim_retry(delay, park)


def _wait_claim_retry(delay, park):
    if park:
        wait = ParkedFutureGroup([Future()])
        wait.deadline = time.monotonic() + delay
        yield wait
    else:
        time.sleep(delay)


def _requeue_actor_deferred(paths, claim, payload, actor_target, retry):
    transition = request_binding.GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    while True:
        try:
            with gateway_request_deadline_scope(GATEWAY_DISPATCH_LOCK_WAIT_SECONDS):
                requeued = recovery.requeue_current_processing_request(
                    paths, claim, transition, not_before_at=time.time() + GATEWAY_LANE_DEFER_SECONDS,
                    preserve_priority=True, deferred_reason="conversation_busy",
                    preserve_pin_identity=True, lane_deferred=True,
                )
        except (OSError, DataCorruptionError):
            current = read_json_file_report(claim.path, context="gateway.worker.actor.requeue", blocking=False)
            if current.load_error is None:
                row = current.payload
                pending_transport = (row.get("status") == "pending" and row.get("id") == claim.request_id
                                     and row.get("lease_epoch") == claim.lease_epoch
                                     and _pending_admission_attempt_id(row) == claim.execution_attempt_id)
                if not pending_transport and (
                    not _matches_worker_claim(row, claim.request_id, claim.execution_attempt_id,
                                              claim.lease_epoch, claim.lease_owner)
                    or row.get("cancel_requested") is True
                ):
                    _release_claimed_gateway_actor(paths, claim.path, payload, claim.execution_attempt_id,
                                                   actor_target=actor_target)
                    return False
            yield from next(retry)
            continue
        if requeued:
            # 已入邮箱的控制先提交，再释放原领取的精确占位。
            _release_claimed_gateway_actor(paths, claim.path, payload, claim.execution_attempt_id,
                                           actor_target=actor_target)
        return requeued


def _requeue_history_preparation(context, paths, pending):
    """只接收业务前的有进展索引准备；沿原代次短事务回队，不改变优先级或归属。"""
    payload = context.request_payload
    expected = (context.request_id, payload.get('execution_attempt_id'), payload.get('lease_epoch'))
    if (type(pending) is not request_errors.GatewayHistoryPreparationPending or not pending.retryable
            or (pending.request_id, pending.execution_attempt_id, pending.lease_epoch) != expected
            or payload.get('kind') not in {'ask', 'steer_closeout_replay'}):
        raise DataCorruptionError('GATEWAY_HISTORY_PREPARATION_IDENTITY_MISMATCH: original unstarted claim required')
    claim = queue_service.GatewayClaim(context.processing_path, context.request_id, pending.execution_attempt_id,
                         pending.lease_epoch, str(payload.get('lease_owner') or context.worker_id))
    transition = request_binding.GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    store = context.agent.conversation_store
    progress = dict(pending.progress, thread_id=pending.thread_id, owner_id=context.agent.home_paths.owner_id)
    requeued = recovery.requeue_current_processing_request(
        paths, claim, transition, preserve_priority=True, deferred_reason=pending.error_code,
        conversation_store=store, history_preparation=progress,
    )
    if requeued:
        _release_claimed_gateway_actor(paths, context.processing_path, payload, claim.execution_attempt_id)
        _register_deferred_history_wait(paths, claim, store, pending.thread_id)
    return requeued


def _register_deferred_history_wait(paths, claim, store, thread_id):

    # 回队已提交。只登记同一 lease 的依赖等待，后台还能从原待领记录重建通知。
    path = paths.inbox / claim.path.name
    report = io.read_json_snapshot(path, trusted_root=paths.root, context="gateway.history_preparation.wait_registration")
    if report.load_error is not None:
        logging.getLogger(__name__).warning(
            "GATEWAY_HISTORY_WAIT_SNAPSHOT_UNAVAILABLE request_id=%s detail=%s",
            claim.request_id, report.load_error.get("error_code") or report.load_error.get("code"),
        )
        return
    fresh = report.payload
    episode = fresh.get("history_preparation_episode")
    if (fresh.get("id") != claim.request_id or fresh.get("status") != "pending"
            or fresh.get("lease_epoch") != claim.lease_epoch or fresh.get("cancel_requested") is True
            or not recovery.history_preparation_waiting(fresh) or episode.get("schema_version") != "gateway_history_preparation_episode.v1"
            or episode.get("request_id") != claim.request_id or episode.get("thread_id") != thread_id
    ):
        return
    try:
        request_context.register_waiting_history_repair(
            store, thread_id, required_revision=episode.get("required_revision"), pending_path=path,
        )
    except Exception as error:  # noqa: BLE001 原请求已在等待，通知失败由后台从该记录重建。
        side_effect_logging._report_gateway_side_effect_error("register_gateway_history_wait", claim.request_id, error)


def _requeue_projection_read(context, paths, pending):
    payload = context.request_payload
    identity = (context.request_id, payload.get("execution_attempt_id"), payload.get("lease_epoch"))
    if ((pending.request_id, pending.execution_attempt_id, pending.lease_epoch) != identity
            or payload.get("kind") not in {"ask", "steer_closeout_replay"}
            or pending.retryable is not True or pending.effect_scope != "projection_read"
            or pending.effect_outcome != "not_started"):
        raise DataCorruptionError("GATEWAY_PROJECTION_DEFERRAL_IDENTITY_MISMATCH: original unstarted read required")
    claim = GatewayClaim(context.processing_path, *identity, str(payload.get("lease_owner") or context.worker_id))
    transition = request_binding.GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    requeued = recovery.requeue_current_processing_request(
        paths, claim, transition, not_before_at=time.time() + GATEWAY_LANE_DEFER_SECONDS,
        preserve_priority=True, deferred_reason=pending.error_code, conversation_store=context.agent.conversation_store,
        preserve_pin_identity=True, lane_deferred=True,
    )
    if requeued:
        _release_claimed_gateway_actor(paths, context.processing_path, payload, claim.execution_attempt_id)
    return requeued


# LLM: L01 车道让出只发生在取得 claim 之前（未调模型/工具，effect=not_started）：沿原代次短事务回队，保留优先级与
#   原 created_at（排位/年龄不丢），worker 返回后由原 executor 归还内存准入名额。
#   - 挡路的是另一条 Gateway 钉住请求：会话已钉给它（_gateway_lane_refused），本请求留 inbox 不占名额，等它终态；
#   - 等自己仍被别处持有的钉住 claim 到期：不碰 claim（conversation_store=None），钉住保持给本请求；
#   - 等普通后台持有者到期：把会话钉给本请求，后到的同会话请求不能趁回队空档插到它前面。
# 函数用途: 将等车道超时或被钉住挡住的已认领请求放回 inbox，并维持会话内顺序。
def _requeue_lane_deferred(context, paths, deferred):
    payload = context.request_payload
    if type(deferred) is not run_claim.ConversationLaneDeferred or payload.get('kind') not in {'ask', 'steer_closeout_replay'}:
        raise DataCorruptionError('GATEWAY_LANE_DEFERRED_IDENTITY_MISMATCH: original unstarted claim required')
    claim = queue_service.GatewayClaim(context.processing_path, context.request_id, str(payload.get('execution_attempt_id') or ''),
                         payload.get('lease_epoch'), str(payload.get('lease_owner') or context.worker_id))
    transition = request_binding.GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    own_holder = deferred.holder_task_id == f"gateway:{context.request_id}"
    requeued = recovery.requeue_current_processing_request(
        paths, claim, transition, not_before_at=time.time() + GATEWAY_LANE_DEFER_SECONDS, preserve_priority=True,
        deferred_reason=f"{deferred.error_code}:{deferred.reason}",
        conversation_store=None if own_holder else context.agent.conversation_store,
        preserve_pin_identity=deferred.reason != "conversation_pinned", lane_deferred=True)
    if requeued:
        _release_claimed_gateway_actor(paths, context.processing_path, payload, claim.execution_attempt_id)
    return requeued


# LLM: Only pre-business acquisition calls this; original turn lock plus JSON lease/fingerprint CAS retain identity and reject pending/terminal collisions.
# 函数用途: 将尚未开始业务的同一claim回到inbox，成功退出原transition后释放内存actor，不生成终态或释放持久P3。
def _requeue_owner_capacity(
    paths: GatewayPaths,
    processing_path: Path,
    request_payload: dict,
    *,
    not_before_at: float | None = None,
    owner_resolution_retry_count: int | None = None,
) -> bool:
    request_id = str(request_payload.get("id") or processing_path.stem)
    transition = request_binding.GatewayActiveTurnTransition(processing_path, request_id, str(request_payload.get("execution_attempt_id") or ""))
    target = paths.inbox / processing_path.name
    with transition.scope("requeue"):
        if processing_path != paths.processing / f"{request_id}.json" or io.gateway_record_exists(target):
            raise DataCorruptionError("owner capacity requeue target conflicts with current claim")

        # LLM: This updater runs under T then the existing JSON lock; never replace a newer claim, changed owner/prompt or concurrent cancellation.
        # 函数用途: 从当前原字节保留请求内容和epoch，只清本次运输租约并恢复pending状态。
        def pending(current: dict) -> dict:
            keys = ("id", "execution_attempt_id", "lease_epoch", "lease_owner", "cancel_requested")
            if (current.get("status") != "processing"
                    or any(current.get(key) != request_payload.get(key) for key in keys)
                    or io.gateway_request_fingerprint(current, request_id) != io.gateway_request_fingerprint(request_payload, request_id)):
                raise DataCorruptionError("owner capacity requeue claim changed")
            requeued = dict(current, status="pending")
            for key in ("execution_attempt_id", "lease_owner", "lease_started_at", "lease_heartbeat_at", "lease_process_identity", "lease_process", "turn_phase"):
                requeued.pop(key, None)
            if not_before_at is not None and math.isfinite(not_before_at) and not_before_at > 0:
                requeued["not_before_at"] = float(not_before_at)
                requeued["requeued_at"] = time.time()
            if owner_resolution_retry_count is not None:
                requeued["owner_resolution_retry_count"] = int(owner_resolution_retry_count)
            return requeued

        requeued = update_json_file_atomic(processing_path, pending, require_existing=True)
        wait_reason = "owner_resolution_backoff" if not_before_at is not None else "owner_capacity"
        _record_admission_wait(_PendingGatewayRequest(processing_path, requeued), reason=wait_reason)
        move_pending_request(processing_path, target, requeued, inbox_paths=paths)
    _release_claimed_gateway_actor(paths, processing_path, request_payload, transition.execution_attempt_id)
    return True


# LLM: Caller holds the atomic owner lease through business and canonical settlement; post-business capacity errors must never trigger requeue/replay.
# 函数用途: 在已固定的owner租用内执行和收尾，保留审批债务、未知结果与SQLite作用域的原边界。
def _execute_claimed_gateway_request(context: _ClaimedGatewayRequestContext, paths: GatewayPaths, timing: dict, expected: tuple) -> bool:
    return finish_immediate_steps(_execute_claimed_gateway_request_steps(context, paths, timing, expected, park=False))


def _parked_history_failure(context):
    """只消费本轮被明确重新唤醒的原历史等待失败。"""
    episode = context.request_payload.get("history_preparation_episode")
    if (not isinstance(episode, dict) or episode.get("schema_version") != "gateway_history_preparation_episode.v1"
            or episode.get("status") != "active" or episode.get("request_id") != context.request_id
            or not episode.get("episode_id") or not episode.get("thread_id")):
        return None
    observation = episode.get("last_observation")
    generation = episode.get("wait_generation")
    if (not isinstance(observation, dict) or observation.get("status") != "failed"
            or type(generation) is not int or generation <= 0 or observation.get("wait_generation") != generation):
        return None
    code = observation.get("error_code")
    if not isinstance(code, str) or not 0 < len(code) <= 128:
        raise DataCorruptionError("history preparation failure observation has no exact error code")

    # 本等待代次已观察到换库或非法成员；新库可读不能反证原库安全。只拒绝本次，不标坏线程。
    if request_context.ledger_identity_failed(code):
        return code
    progress = request_context.history_repair_status(context.agent.conversation_store, episode["thread_id"])
    if progress.get("status") == "ready":
        # 最近一次失败唤醒后修复亦可完成；新正文仍须在同一个会话 lane 核对。
        return None
    return code


def _history_preparation_failure_response(context, code):
    now = time.time()
    response = request_execution._build_gateway_response_base(request_execution._GatewayResponseBaseContext(
        context.request_payload, context.processing_path, context.request_id, context.request_payload["kind"], now,
    ))
    response.update(ok=False, status="failed", error_code=code,
                    error="会话历史修复失败。请核对原线程的历史维护回执后恢复请求。",
                    effect_scope="history_preparation", effect_outcome="not_started", ended_at=now, updated_at=now)
    return response


def _execute_claimed_gateway_request_steps(context: _ClaimedGatewayRequestContext, paths: GatewayPaths, timing: dict, expected: tuple, *, park=True):

    request_agent, processing_path = context.agent, context.processing_path
    request_payload, request_id = context.request_payload, context.request_id
    expected_attempt_id, expected_lease_epoch = expected

    def finish(response: dict) -> None:
        flush_gateway_request_stages(processing_path, request_payload)
        _finish_claimed_gateway_request(
            paths,
            processing_path,
            request_id,
            response,
            conversation_store=request_agent.conversation_store,
            execution_agent=request_agent,
            expected_execution_attempt_id=expected_attempt_id,
            expected_lease_epoch=expected_lease_epoch,
        )

    timing.update(note_gateway_request_stage(processing_path, request_payload, "owner_agent_ready_at"))

    with (request_stage_timing_scope(timing), register_interruptible(conversation_request_interrupt_name(request_id)),
          foreground_activity(request_agent.home_paths.owner_home_dir),
          (nullcontext() if park else sqlite_connection_reuse() if os.name == "posix" else sqlite_connection_scope(True)),
          approval_retirement_request_observation(request_agent, processing_path, request_payload,
              gateway_request_fingerprint(request_payload, request_id), receiver=True) as retirement_observation):
        try:
            history_failure = _parked_history_failure(context)
            if history_failure is not None:
                response = _history_preparation_failure_response(context, history_failure)
            elif park:
                response = yield from _process_claimed_gateway_request_steps(context)
            else:
                response = _process_claimed_gateway_request(context)
        except (GatewayHistoryPreparationPending, ConversationLaneDeferred, GatewayProjectionReadDeferred) as pending:
            if retirement_observation.pending_error is not None:
                _raise_with_pending_approval_retirement(pending, retirement_observation)
            try:
                if type(pending) is ConversationLaneDeferred:
                    return _requeue_lane_deferred(context, paths, pending)
                if type(pending) is GatewayProjectionReadDeferred:
                    return _requeue_projection_read(context, paths, pending)
                if pending.progress.get("status") != "failed":
                    return _requeue_history_preparation(context, paths, pending)
                response = _history_preparation_failure_response(
                    context, pending.progress.get("error_code") or "GATEWAY_HISTORY_REPAIR_FAILED",
                )
            except GatewayHistoryRecoveryProofUnavailable as error:

                now = time.time()
                response = _build_gateway_response_base(_GatewayResponseBaseContext(
                    request_payload, processing_path, request_id, request_payload["kind"], now))
                response.update(ok=False, status="failed", error_code=error.error_code,
                                error=f"{type(error).__name__}: {error}",
                                user_error="旧回合执行证明无法核对，本次未再次调用模型。请核实原请求的执行记录后再恢复。",
                                effect_outcome="unknown", ended_at=now, updated_at=now)
            except InterruptedError:
                # stop 可在准备完成与回队间到达；只有仍是原代次的明确取消才走既有取消收尾。
                fresh = read_json_file_report(processing_path, context='gateway.history_preparation.cancel').payload
                if (fresh.get('cancel_requested') is not True
                        or any(fresh.get(key) != request_payload.get(key)
                               for key in ('id', 'execution_attempt_id', 'lease_epoch', 'lease_owner'))):
                    raise
                now = time.time()
                response = _build_gateway_response_base(_GatewayResponseBaseContext(
                    request_payload, processing_path, request_id, request_payload["kind"], now))
                _apply_cancelled_gateway_response(response)
                response.update(ended_at=now, updated_at=now)
                # 不重入handler。唯一终态提交仍核原attempt/epoch，检查后换代也不能收掉新执行。
        except Exception as error:
            _raise_with_pending_approval_retirement(error, retirement_observation)
        try:
            if retirement_observation.pending_error is not None:
                raise retirement_observation.pending_error
        except ApprovalRetirementUnconfirmedError:
            finish(response)
            agent_tool_approval.accept_approval_retirement_terminal(retirement_observation, response, request_agent.conversation_store)
            # finish与严格读回全部成功才可核收；新的outer仍携原native，交同一Future，不重放旧业务。
            raise
        else:
            finish(response)
    return True


# LLM: 仅原仍current的词法观察可将已有native债务保到同outer；无写入/签收，不改cause、运行旧Context或授执行权。
# 函数用途: 保住handler接收后收尾失败的异常链，物理未知及已有链仍为原实际对象。
def _raise_with_pending_approval_retirement(error, observation):
    pending = observation.pending_error
    if (not observation.current() or agent_tool_approval.approval_retirement_obligation(pending) is None
            or agent_tool_approval.find_approval_retirement_error(error) is not None):
        raise error
    try:
        raise pending
    except agent_tool_approval.ApprovalRetirementUnconfirmedError:
        # 让Python在原native活except里记录context；显式from会覆盖outer已经有的cause。
        raise error  # noqa: B904 - 保留同outer既有cause和自然context。


def _process_claimed_gateway_request(context: _ClaimedGatewayRequestContext) -> dict:
    return finish_immediate_steps(_process_claimed_gateway_request_steps(context, park=False))


def _process_claimed_gateway_request_steps(context: _ClaimedGatewayRequestContext, *, park=True):

    def run_handler():
        if park:
            return (yield from _handle_gateway_request_steps(
                context.agent, context.processing_path, refresh_lease=True, worker_id=context.worker_id,
            ))
        return _handle_gateway_request(
            context.agent, context.processing_path, refresh_lease=True, worker_id=context.worker_id,
        )

    if (
        str(context.request_payload.get("status") or "") == "processing"
        and str(context.request_payload.get("execution_attempt_id") or "").strip()
        and _request_lease_epoch(context.request_payload) > 0
    ):
        return (yield from run_handler())

    def mark_processing(current: dict) -> dict:
        payload = current or dict(context.request_payload)
        _mark_request_processing(payload, context.worker_id)
        return payload

    try:
        updated = update_json_file_atomic(
            context.processing_path,
            mark_processing,
            require_existing=True,
        )
        context.request_payload.clear()
        context.request_payload.update(updated)
    except OSError as exc:
        side_effect_logging._report_gateway_side_effect_error("prepare_gateway_request_lease", context.request_id, exc)
        return gateway_request_processing_state_error_response(
            context.processing_path,
            runtime_error_report(exc, context="gateway.worker.processing_state.write"),
            request_id=context.request_id,
        )
    return (yield from run_handler())


def _mark_request_processing(request_payload: dict, worker_id: str) -> None:
    lease_now = time.time()
    # 记录本代可执行后的等待，退避和旧代执行时间属于请求年龄。
    try:
        ready_at = float(
            request_payload.get("attempt_ready_at") or request_payload.get("not_before_at")
            or request_payload.get("created_at") or request_payload.get("submitted_at") or 0.0
        )
    except (TypeError, ValueError):
        ready_at = 0.0
    if 0 < ready_at <= lease_now:
        record_gateway_queue_wait(lease_now - ready_at)
    try:
        previous_epoch = max(0, int(request_payload.get("lease_epoch") or 0))
    except (TypeError, ValueError):
        previous_epoch = 0
    request_payload.update(
        {
            "status": "processing",
            "attempts": gateway_request_attempts(request_payload) + 1,
            "lease_owner": worker_id,
            "lease_started_at": lease_now,
            "lease_heartbeat_at": lease_now,
            "lease_epoch": previous_epoch + 1,
            "execution_attempt_id": f"gateway-attempt-{uuid.uuid4().hex}",
            "updated_at": lease_now,
        }
    )


# LLM: Persisted lease epochs may come from interrupted recovery and are never inferred from text.
# 函数用途: 安全读取请求的非负执行代次，坏值按零处理。
def _request_lease_epoch(request_payload: dict) -> int:
    try:
        return max(0, int(request_payload.get("lease_epoch") or 0))
    except (TypeError, ValueError):
        return 0


def _pending_admission_attempt_id(payload: dict) -> str:
    pending = payload.get("pending_admission_attempt")
    if (isinstance(pending, dict) and pending.get("request_id") == payload.get("id")
            and type(pending.get("lease_epoch")) is int and pending["lease_epoch"] == _request_lease_epoch(payload)):
        attempt = pending.get("execution_attempt_id")
        if isinstance(attempt, str):
            return attempt
    return ""


def gateway_conversation_execution_identity(payload: dict) -> dict[str, str | int]:
    """投影执行代次，包括已回队请求的准入或恢复身份。"""
    lease_epoch = _request_lease_epoch(payload)
    attempt_id = payload.get("execution_attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        attempt_id = _pending_admission_attempt_id(payload)
        if not attempt_id:
            marker = payload.get("active_turn_recovery")
            attempt_id = (
                marker.get("dead_execution_attempt_id")
                if isinstance(marker, dict) and marker.get("schema_version") == "gateway_active_turn_recovery.v1"
                and marker.get("request_id") == payload.get("id") else ""
            )
    return {
        "execution_attempt_id": attempt_id if isinstance(attempt_id, str) else "",
        "lease_epoch": lease_epoch,
    }


# LLM: 供应商故障重排的统一出口：从响应标记读次数与错误码，调 recovery 写回队列；重排失败返回 False，
#   由调用方照常收失败终态（不让请求卡死）。身份取响应里的请求编号，与 processing 文件同源。
# 函数用途: 把带 provider_transient_resume 标记的请求重排回队列。
def _requeue_provider_transient_resume(paths, processing_path, response, conversation_store, *,
                                       expected_execution_attempt_id, expected_lease_epoch,
                                       config: object | None = None) -> bool:
    marker = response["provider_transient_resume"]
    return recovery.requeue_provider_transient_processing(
        paths,
        processing_path,
        str(response.get("id") or ""),
        recovery.ProviderTransientResume(
            resume_count=int(marker.get("resume_count") or 0),
            error_code=str(marker.get("error_code") or ""),
            conversation_store=conversation_store,
            not_before_at=float(marker.get("not_before_at") or 0.0),
            first_failed_at=float(marker.get("first_failed_at") or 0.0),
            deadline_at=float(marker.get("deadline_at") or 0.0),
            logical_call_id=marker.get("logical_call_id", ""),
            episode_generation=marker.get("episode_generation", 0),
            admission_deferred=marker.get("admission_deferred") is True,
            expected_execution_attempt_id=expected_execution_attempt_id,
            expected_lease_epoch=expected_lease_epoch,
        ),
        config=config,
    )


def _settle_missing_provider_guidance(
    paths, path, request_id, prior, store, response, *, expected_attempt_id, expected_lease_epoch,
):
    """原运输文件消失后，仅结算原请求自己的插话。"""
    if (store is None or prior.get("status") != "processing" or prior.get("id") != request_id
            or not prior.get("execution_attempt_id")
            or (expected_attempt_id and prior.get("execution_attempt_id") != expected_attempt_id)
            or (expected_lease_epoch and prior.get("lease_epoch") != expected_lease_epoch)):
        return
    outcome = prior.get("execution_outcome")
    if isinstance(outcome, dict) and outcome.get("status") == "unknown":
        return


    try:
        with gateway_turn_transition(paths, request_id):
            if not (gateway_record_exists(path) or gateway_record_exists(paths.inbox / path.name) or gateway_terminal_exists(paths, path.name)):
                recovery._settle_turn_guidance(store, request_id, response)
    except Exception as error:  # noqa: BLE001 原答复的归档仍须尝试，单独保留插话结算异常。
        side_effect_logging._report_gateway_side_effect_error("settle_missing_provider_guidance", request_id, error)


# LLM: 仅重试 CG 竞争；operation 异常已展开原短门，退避不持锁，30 秒后原异常上抛，不把 IO/来源失败洗成重试。
# 函数用途: 在释放协调者短门后，有界重跑幂等的孩子申请收口。
def _retry_on_creation_guard_busy(operation):
    deadline = time.monotonic() + 30.0
    if cleanup_deadline := gateway_cleanup_deadline():
        deadline = min(deadline, cleanup_deadline)
    delay = 0.05
    max_delay = 1.0
    while True:
        try:
            return operation()
        except owner_write_errors.SubagentCreationGuardBusy:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, max_delay)


# LLM: 无受管source时先CG再T；受管原release门内CG仅try，竞争展开全部短门再重试，首证明仍在CG内耐久发表。
# 函数用途: 保存原结果和孩子申请清单，在原执行窗口内收口并核对确认。
def _close_claimed_parent_capabilities(
    paths, processing_path, request_id, response, agent, attempt_id, lease_epoch, *,
    allow_deferred=False, answer_on_disk=False,
):
    """收口本轮孩子留下的能力申请。没有要收口的、原结果又已单独落盘时不改热记录，返回证明由终态一起写。"""
    manager = getattr(agent, "subagents", None)
    if manager is None or processing_path.parent != paths.processing:
        return

    def attempt(*, freeze_only: bool):
        preliminary = read_json_file_report(processing_path, blocking=False)
        if preliminary.lock_busy:
            raise owner_write_errors.SubagentCreationGuardBusy(str(processing_path))
        payload = preliminary.payload
        if (preliminary.load_error is not None or payload.get("id") != request_id
                or payload.get("status") != "processing"
                or (attempt_id and payload.get("execution_attempt_id") != attempt_id)
                or (lease_epoch and payload.get("lease_epoch") != lease_epoch)):
            return
        authority = request_binding.gateway_runtime_authority(payload, request_id)
        bound_root = str(authority.get("task_id") or "")
        runtime = payload.get("conversation_runtime")
        observed_parent = bound_root or str((runtime.get("task_id") if isinstance(runtime, dict) else "") or request_id)
        root_guard = getattr(manager, "root_creation_guard", None)
        if (callable(root_guard) and payload.get("capability_closeout") is None
                and callable(getattr(type(manager), "parent_closeout_root_guard", None))):  # absent: only native subagent managers carry this guard; others keep root_creation_guard
            # Native managers can reuse their original workspace barrier when this first
            # observation has no root. All binding, turn, capability and publication checks stay below.
            root_guard = manager.parent_closeout_root_guard
        observed_children = None
        observe_inventory = freeze_only and payload.get("capability_closeout") is None
        observed_owner = payload.get("lease_owner") if observe_inventory else None
        if observe_inventory:
            # 使用同一事务的已提交根库存及 pending 事实，不等待其他根的创建写者。
            try:
                observed_children = agent_activity.parent_capability_request_boundary(
                    agent, observed_parent, agent.home_paths.owner_id, committed_only=True,
                )
            except (OSError, DataCorruptionError, json.JSONDecodeError, TypeError, ValueError):
                pass  # 保留未知边界和原终答，后来新增的申请不能替代原始库存。

        def creation_guard():
            if freeze_only:
                return nullcontext()
            if bound_root and callable(root_guard):
                return root_guard(bound_root, blocking=False)
            return manager.creation_guard(blocking=False)

        # 取得 turn 锁之前先固定业务根，避免创建与收口互等。
        with creation_guard():
            with try_gateway_turn_transition(paths, request_id) as acquired:
                if not acquired:
                    raise owner_write_errors.SubagentCreationGuardBusy(str(processing_path))
                report = read_json_file_report(processing_path, blocking=False)
                if report.lock_busy:
                    raise owner_write_errors.SubagentCreationGuardBusy(str(processing_path))
                payload = report.payload
                # 终态未知向原收尾错误上报，不写新的 closeout 证明或推进旧执行。
                if (report.load_error is not None or payload.get("id") != request_id
                        or payload.get("status") != "processing"
                        or (attempt_id and payload.get("execution_attempt_id") != attempt_id)
                        or (lease_epoch and payload.get("lease_epoch") != lease_epoch)
                        # 领取时已经查过封存件；领到之后只有本次执行会写它的终态。
                        or gateway_terminal_exists(paths, processing_path.name, include_sealed=False)):
                    return
                authority = request_binding.gateway_runtime_authority(payload, request_id)
                runtime = payload.get("conversation_runtime")
                parent = str(authority.get("task_id") or (runtime.get("task_id") if isinstance(runtime, dict) else "") or request_id)
                if parent != observed_parent or (observe_inventory and payload.get("lease_owner") != observed_owner):
                    raise owner_write_errors.SubagentCreationGuardBusy(str(processing_path))
                with creation_guard():
                    proof = payload.get("capability_closeout")
                    if proof is None:
                        proof = {"schema_version": "gateway_capability_closeout.v1", "request_id": request_id,
                                 "owner_id": agent.home_paths.owner_id, "parent_task_id": parent,
                                 "execution_attempt_id": payload.get("execution_attempt_id", ""),
                                 "lease_epoch": payload.get("lease_epoch", 0), "lease_owner": payload.get("lease_owner", ""),
                                 "reason": "parent_turn_interrupted" if response.get("status") in {"cancelled", "stopped", "interrupted"} else "parent_turn_ended",
                                 "requests": {}, "snapshot_pending": True,
                                 "acknowledged": False, "terminal_response": copy.deepcopy(response)}
                        # 库存读取无法核实时仍保存原响应，但以后不能把新库存当成旧边界。
                        proof["selection_boundary"] = None
                        if freeze_only:
                            if not observe_inventory:
                                raise owner_write_errors.SubagentCreationGuardBusy(str(processing_path))
                            if observed_children is not None:
                                proof["selection_boundary"] = {"schema_version": "gateway_capability_selection.v1",
                                    "scope": recovery._capability_selection_scope(proof), "children": observed_children}
                        else:
                            for snapshot_attempt in range(2):
                                try:
                                    children = agent_activity.parent_capability_request_boundary(agent, parent, proof["owner_id"])
                                    proof["selection_boundary"] = {"schema_version": "gateway_capability_selection.v1",
                                        "scope": recovery._capability_selection_scope(proof), "children": children}
                                    break
                                except OSError:
                                    if snapshot_attempt == 0:
                                        continue
                                except (DataCorruptionError, json.JSONDecodeError, TypeError, ValueError):
                                    break
                        boundary = proof["selection_boundary"]
                        if boundary is not None and not boundary["children"]:
                            proof.update(snapshot_pending=False, acknowledged=True)
                        payload["capability_closeout"] = proof
                        if answer_on_disk and proof["acknowledged"]:
                            recovery._validated_capability_closeout(payload, owner_id=agent.home_paths.owner_id, paths=paths)
                            return proof
                        # 这份原响应使窗口中崩溃也只能补终态，不能回到模型重跑。
                        write_json_file_atomic(processing_path, payload)
                    recovery._validated_capability_closeout(payload, owner_id=agent.home_paths.owner_id, paths=paths)
                    if proof["terminal_response"] != response:
                        raise DataCorruptionError("gateway capability closeout original response changed")
                    if proof["acknowledged"] or freeze_only:
                        return

                    def close():
                        selected = {run_id: tuple(ids) for run_id, ids in proof["requests"].items()}
                        boundary = proof.get("selection_boundary")
                        agent_activity.close_parent_capability_requests(agent, parent, reason=proof["reason"],
                            run_ids=tuple(selected), request_ids=selected,
                            selection_metadata=boundary["children"] if boundary is not None else None)

                    def publish_selection(selected_proof):
                        write_json_file_atomic(processing_path, dict(payload, capability_closeout=selected_proof))

                    proof["acknowledged"] = recovery._reconcile_capability_closeout(manager.workspace, proof, close=close,
                                                                           publish=publish_selection)
                    if not proof.get("snapshot_pending"):
                        write_json_file_atomic(processing_path, payload)

    def reconcile():
        try:
            return attempt(freeze_only=False)
        except owner_write_errors.SubagentCreationGuardBusy:
            if not allow_deferred or not callable(getattr(manager, "list_runs_for_root_report", None)):
                raise
            return attempt(freeze_only=True)

    return _retry_on_creation_guard_busy(reconcile)


# LLM: 调用方已确认终态或持久回队成功才可释放精确attempt；仅canonical终态消费Stop，回队保留tombstone及持久P3。
# 函数用途: 共用actor交接出口，仅清理本attempt绑定；迟到完成不得释放新attempt或非零epoch预留。
def _release_claimed_gateway_actor(paths, processing_path, payload, attempt_id, *, terminal=False, actor_target=None):
    request_id = str(payload.get("id") or processing_path.stem)
    epoch_binding = _finish_epoch_binding(processing_path, request_id, attempt_id)
    with _CLAIM_EPOCH_LOCK:
        _CLAIM_EPOCHS.pop(_claim_epoch_key(processing_path, request_id, attempt_id), None)
    scheduler = gateway_conversation_scheduler(paths)
    if scheduler is not None:

        conversation_key = request_conversation_key(payload) or request_id
        target = actor_target
        if target is None:
            target = (request_id, attempt_id, epoch_binding[1] if epoch_binding else 0)
            if scheduler.sequencer.snapshot(conversation_key)["active"] == (request_id, "", 0):
                target = (request_id, "", 0)
        return scheduler.post(conversation_actor.TurnFinished(request_user_key(payload), conversation_key, *target),
            handler=(lambda *_: scheduler.sequencer.retire_terminal(conversation_key, request_id)) if terminal else None)


# LLM: 只有原后台消费者明确pending才经当前同Agent/claim短门重排，P3保留；其它响应沿main终态/重启/供应商续跑，不引入业务continuation旁路。
#   移动processing之前固定原会话身份，仅规范终态或明确成功回队调用精确actor交接出口。
# 函数用途: 将已认领请求的真实结果归档，后台尚未消费的同一来源让出执行槽后原请求稍后重领。
def _finish_claimed_gateway_request(
    paths: GatewayPaths,
    processing_path: Path,
    request_id: str,
    response: dict,
    *,
    conversation_store: object | None = None,
    execution_agent: SimpleAgent | None = None,
    expected_execution_attempt_id: str = "",
    expected_lease_epoch: int = 0,
) -> None:
    _finish_claimed_gateway_request_impl(
        paths, processing_path, request_id, response,
        conversation_store=conversation_store, execution_agent=execution_agent,
        expected_execution_attempt_id=expected_execution_attempt_id, expected_lease_epoch=expected_lease_epoch,
        retain_intent=True,
    )


class _TerminalCloseoutIntentUnavailable(RuntimeError):
    """原结果已返回，但发布收尾责任失败；调度器不得以新错误终答覆盖它。"""

    error_code = "GATEWAY_TERMINAL_CLOSEOUT_INTENT_UNAVAILABLE"


class _TerminalCloseoutIntentConflict(_TerminalCloseoutIntentUnavailable, DataCorruptionError):
    """来报与原冻结终答冲突，未发表新的意图。"""

    error_code = "GATEWAY_TERMINAL_CLOSEOUT_INTENT_CONFLICT"
    effect_scope = "terminal_closeout_intent"
    effect_outcome = "not_started"
    intent_published = False


def _finish_claimed_gateway_request_impl(
    paths: GatewayPaths,
    processing_path: Path,
    request_id: str,
    response: dict,
    *,
    conversation_store: object | None = None,
    execution_agent: SimpleAgent | None = None,
    expected_execution_attempt_id: str = "",
    expected_lease_epoch: int = 0,
    retain_intent: bool = False,
) -> None:
    response_id = str(response.get("id") or "").strip()
    if response_id != request_id:
        raise DataCorruptionError(
            "gateway terminal response identity conflicts with the claimed request"
        )
    epoch_binding = _finish_epoch_binding(processing_path, request_id, expected_execution_attempt_id)
    if isinstance(response.get("provider_transient_resume"), dict):
        if not _terminal_owner_epoch_current(paths, processing_path, request_id, expected_execution_attempt_id, epoch_binding):
            return
    if isinstance(response.get("provider_transient_resume"), dict):
        payload = read_json_file_report(processing_path).payload
        if _requeue_provider_transient_resume(paths, processing_path, response, conversation_store,
                expected_execution_attempt_id=expected_execution_attempt_id, expected_lease_epoch=expected_lease_epoch,
                config=getattr(execution_agent, "config", None)):
            # 供应商临时故障自动续跑：回合不写终态，请求重排回队列（退避与累计次数在 recovery 里写）。
            _release_claimed_gateway_actor(paths, processing_path, payload, expected_execution_attempt_id)
            return
        # 重排失败退回正常归档：标记只服务重排判定，先清掉，不让它落进终态响应与 responses 投影。
        response.pop("provider_transient_resume", None)
        current = read_json_file_report(processing_path).payload
        if current:
            if ((expected_execution_attempt_id and current.get("execution_attempt_id") != expected_execution_attempt_id)
                    or (expected_lease_epoch and current.get("lease_epoch") != expected_lease_epoch)):
                return
            outcome = current.get("execution_outcome")
            if isinstance(outcome, dict) and outcome.get("status") == "unknown":
                return
            if current.get("cancel_requested"):

                request_execution._apply_cancelled_gateway_response(response)
        else:
            _settle_missing_provider_guidance(
                paths, processing_path, request_id, payload, conversation_store, response,
                expected_attempt_id=expected_execution_attempt_id, expected_lease_epoch=expected_lease_epoch,
            )
    if isinstance(response.get("restart_resume"), dict):
        # I4：宿主停机准入拒绝的回合不写终态，请求留在 processing，重启后由 recovery 按死进程重排续跑（见
        # request_execution._host_shutdown_resume_marker）。
        return
    publish = partial(
        _publish_claimed_gateway_terminal, paths, processing_path, request_id, response,
        conversation_store, execution_agent, epoch_binding, expected_execution_attempt_id, expected_lease_epoch,
    )
    if retain_intent and expected_execution_attempt_id and expected_lease_epoch:
        if not _terminal_owner_epoch_current(
            paths, processing_path, request_id, expected_execution_attempt_id, epoch_binding, lock_turn=False,
        ):
            return
        committed = _retain_and_publish_claimed_terminal(
            paths, processing_path, request_id, response, expected_execution_attempt_id, expected_lease_epoch, publish,
            owner_epoch=epoch_binding[1] if epoch_binding is not None else None,
        )
    else:
        committed = publish()
    if committed is not None:
        _try_retire_settled_turn_locks(paths, request_id, expected_execution_attempt_id,
                                      conversation_store, execution_agent, *committed)


def _retain_and_publish_claimed_terminal(
    paths, processing_path, request_id, response, attempt_id, lease_epoch, publish, *, owner_epoch,
):
    from sqlite3 import OperationalError

    with terminal_closeout_intent.terminal_closeout_attempt(paths, request_id, attempt_id) as acquired:
        if not acquired:
            return
        intent = payload = None
        try:
            payload = terminal_closeout_intent.read_closeout_processing_snapshot(paths, processing_path, request_id)
            if payload is not None and payload.get("status") == "processing":
                if (payload.get("id"), payload.get("execution_attempt_id"), payload.get("lease_epoch")) != (
                    request_id, attempt_id, lease_epoch,
                ):
                    return
                outcome = payload.get("execution_outcome")
                if isinstance(outcome, dict) and outcome.get("status") == "unknown":
                    return
                proof = recovery._validated_capability_closeout(payload, paths=paths)
                original = proof["terminal_response"] if proof is not None else payload.get("terminal_response")
                if (proof is not None or "terminal_response" in payload) and not recovery._same_terminal_response(
                    None, request_id, original, response
                ):
                    raise _TerminalCloseoutIntentConflict(
                        "GATEWAY_TERMINAL_CLOSEOUT_INTENT_CONFLICT: 来报与原冻结终答不一致。"
                        "本次未发表意图（effect_outcome=not_started）。请核对原终答并补交，勿重执行。"
                    )
                intent = terminal_closeout_intent.retain_terminal_closeout(paths, payload, response, owner_epoch=owner_epoch)
        except _TerminalCloseoutIntentConflict:
            raise
        except terminal_closeout_intent.TerminalCloseoutContentConflict as error:
            raise _TerminalCloseoutIntentConflict(str(error)) from error
        except (OSError, OperationalError, ValueError, DataCorruptionError) as error:
            deferred = terminal_closeout_intent.closeout_storage_deferred(error)
            if isinstance(error, OperationalError) and not deferred:
                raise
            if deferred and payload is not None:
                # 磁盘写不进：原结果由本进程保管，登记到期重试，空间恢复后由恢复车道补交。
                terminal_closeout_due.note_deferred_terminal_closeout(paths, payload)
            raise _TerminalCloseoutIntentUnavailable(
                f"GATEWAY_TERMINAL_CLOSEOUT_INTENT_UNAVAILABLE: {type(error).__name__}, "
                "原业务结果已产生。请核实 processing 与终态责任记录后补交原结果，勿重新执行请求。"
            ) from error
        if intent is None:
            return publish()
        try:
            with io.gateway_terminal_cleanup_scope():
                committed = publish(payload, answer_on_disk=True)
                if terminal_closeout_intent.clear_committed_terminal_closeout(paths, payload, intent):
                    health_metrics.TERMINAL_CLOSEOUT.add("settled_in_scope")
                    return committed
        except Exception as error:  # noqa: BLE001 已落盘的原结果由周期恢复补交，不能改成新的业务终答。
            side_effect_logging._report_gateway_side_effect_error("defer_gateway_terminal_closeout", request_id, error)
        # S1-3：意图已留存但期限内没结清（抛错，或发布返回时终态尚未提交）。登记 due 账并即时唤醒恢复车道；
        #   登记本身不抛，失败时仍由全量恢复扫描兜底。

        terminal_closeout_due.note_deferred_terminal_closeout(paths, payload)


def _terminal_owner_epoch_current(
    paths, processing_path, request_id, expected_execution_attempt_id, epoch_binding, *, lock_turn=True,
):
    if epoch_binding is not None and getattr(epoch_binding[2], "owner_epoch_fence_enabled", False):
        try:
            # 发布责任前只读预检，实际归档仍在原 T 下核对 owner 代次。
            with (gateway_turn_transition(paths, request_id) if lock_turn else nullcontext()):
                worker_owner_epoch.require_current(epoch_binding[0], epoch_binding[1])
        except worker_owner_epoch.StaleOwnerEpoch as error:
            _observe_stale_owner_epoch(epoch_binding, processing_path, request_id, expected_execution_attempt_id, error)
            return False
    return True


def _publish_claimed_gateway_terminal(
    paths, processing_path, request_id, response, conversation_store, execution_agent,
    epoch_binding, expected_execution_attempt_id, expected_lease_epoch, payload=None, *, answer_on_disk=False,
):
    if not _terminal_owner_epoch_current(paths, processing_path, request_id, expected_execution_attempt_id, epoch_binding):
        return
    if payload is None:
        payload = (read_json_file_report(processing_path).payload
                   or read_json_file_report(paths.terminal / f"{request_id}.json").payload)
    capability_closeout = _close_claimed_parent_capabilities(
        paths, processing_path, request_id, response, execution_agent,
        expected_execution_attempt_id, expected_lease_epoch,
        allow_deferred=bool(expected_execution_attempt_id and expected_lease_epoch),
        answer_on_disk=answer_on_disk,
    )
    target_folder = gateway_terminal_projection_folder(paths, response)
    with recovery_pending_index.publishing_terminal_projection(paths.root, request_id):
        try:
            # absent: 轻量配置替身未定义 owner_epoch_fence_enabled 属性时按未启用代次围栏走普通归档
            if epoch_binding is not None and getattr(epoch_binding[2], "owner_epoch_fence_enabled", False):
                archive_result = _archive_epoch_fenced(paths, processing_path, target_folder, request_id,
                    response, conversation_store, epoch_binding, expected_execution_attempt_id, expected_lease_epoch,
                    capability_closeout)
            else:
                archive_result = archive_request(
                    paths, processing_path, target_folder, request_id,
                    conversation_store=conversation_store, terminal_response=response,
                    expected_execution_attempt_id=expected_execution_attempt_id,
                    expected_lease_epoch=expected_lease_epoch,
                    capability_closeout=capability_closeout,
                )
        except worker_owner_epoch.StaleOwnerEpoch as error:
            _observe_stale_owner_epoch(epoch_binding, processing_path, request_id, expected_execution_attempt_id, error)
            return
        if not archive_result.terminal_committed:
            return
        release = _release_claimed_gateway_actor(paths, processing_path, payload, expected_execution_attempt_id, terminal=True)
        _publish_claimed_terminal_projections(paths, request_id, response,
                                              settlement_pending=archive_result.settlement_pending,
                                              conversation_store=conversation_store)
    return archive_result, release


# LLM: 这里仅消费原 worker 的提交、actor 完成和清除意图结果；缺项或尚未就绪时只留给 L24，不等待。
# 函数用途: 用户答复已发表后，只尝试回收已结回合在原 owner 的两个空闲账本锁。
def _try_retire_settled_turn_locks(paths, rid, attempt, store, agent, archive, release):
    skip = None
    try:
        # 已提交的重放不是新结清回合，不重复记数。
        if archive.disposition is not queue_service.GatewayArchiveDisposition.COMMITTED:
            return
        skip = "proof_missing"  # 核不全只记缺证，不猜锁竞争。
        from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath
        from ..conversation.store_io import safe_file_stem
        from ..conversation.task_state import conversation_task_link_is_terminal
        from ..io.projection_read_error import ProjectionReadUnavailableError
        from ..runtime_db.repository import RuntimeRepository
        from ..runtime_db.schema import runtime_db_path
        from ..user_space import kept_files
        from .durable_commit import TERMINAL_COMMIT_TOKEN

        canonical = paths.terminal / f"{rid}.json"
        if (io.fcntl is None or archive.terminal_path != canonical or not attempt or store is None or agent is None
                or store is not agent.conversation_store):
            return
        # 不重新抛出原 actor 回调已经记录的 BaseException；真正的进程退出信号仍不拦截。
        if release is not None:
            if not release.done():
                skip = "release_pending"
                return  # 已排队但未释放，原调度器继续负责；此处不注册回调。
            if (release.cancelled() or release.exception(timeout=0) is not None
                    or release.result(timeout=0).action != "finished"):
                return

        def read(root, path, limit=1024 * 1024):
            if kept_files.active_ref(path) is not None:
                try:
                    raw = kept_files.read(path)
                except FileNotFoundError:  # absent: kept record does not exist
                    return None
                if raw is not None:
                    return b"" if limit == 0 else (raw if len(raw) <= limit else None)
            return read_bytes_beneath(root, path.relative_to(root).parts, require_dir_fd=True, max_bytes=limit)

        home = agent.home_paths
        row_bytes = read(paths.root, canonical)
        marker_bytes = read(paths.root, recovery._terminal_projection_marker_path(paths, rid))
        if row_bytes is None or marker_bytes is None:
            return
        row = json.loads(row_bytes)
        marker = json.loads(marker_bytes)
        if (row.get("schema_version") != "gateway_terminal_request.v1" or row.get("id") != rid
                or row.get("turn_phase") != "closed" or row.get("status") not in {"done", "completed", "failed"}
                or row.get("execution_attempt_id") != attempt or row.get("owner_id", home.owner_id) != home.owner_id
                or not row.get(TERMINAL_COMMIT_TOKEN) or marker.get(TERMINAL_COMMIT_TOKEN) != row[TERMINAL_COMMIT_TOKEN]
                or marker.get("request_id") != rid or marker.get("settlement_pending") is not False
                or marker.get("capability_closeout_pending") is not False):
            return
        response = row["terminal_response"]
        if (response.get("id") != rid or response.get("status") != row["status"]
                or any(record.get(key) for record in (row, response) for key in (
                    "execution_unknown", "replay_pending", "outbox_pending", "delivery_pending", "unconsumed",
                    "cancel_requested", "tool_stop_fence", "active_turn_recovery", "provider_transient_resume",
                    "restart_resume", "input_settlement_errors", "work_pending"))
                or any((record.get("execution_outcome") or {}).get("status") == "unknown"
                       or (record.get("foreground_work") or {}).get("work_pending") for record in (row, response))):
            return
        binding = request_binding.gateway_runtime_authority(row, rid)
        proof = recovery._validated_capability_closeout(row, owner_id=home.owner_id)
        task = binding.get("task_id")
        if (not task or task != safe_file_stem(task) or task in {".", ".."} or not proof
                or proof["acknowledged"] is not True or proof["parent_task_id"] != task
                or binding.get("gateway_execution_attempt_id") != attempt
                or (row.get("conversation_runtime") or {}).get("task_id", task) != task):
            return
        # 与两个既有 writer 的键完全相同；从不把请求名用作任务名，不开门造锁。
        digest = hashlib.sha256(rid.encode("utf-8")).hexdigest()
        sidecars = tuple((folder, f".{key}.transition.lock") for folder, key in (
            (store.storage.guidance_turn_index_dir, digest), (store.storage.tasks_dir, task)))
        if not any(os.path.lexists(folder / name) for folder, name in sidecars):
            skip = None  # 收口的人松手时已经把锁删了，没有东西要退休
            return
        has_pending_intent = (
            terminal_closeout_intent._read_kept_intent(paths, rid, attempt) is not None
            if kept_files.is_enabled(paths.root, scope="gateway")
            else read(paths.root, terminal_closeout_intent._path(paths, rid, attempt), 0) is not None
        )
        pending = (paths.processing / canonical.name, paths.inbox / canonical.name)
        if has_pending_intent or any(read(paths.root, path, 0) is not None for path in pending) or not io.gateway_turn_input_refs_absent(paths, rid):
            return
        root = home.owner_home_dir
        link_bytes = read(root, store.storage.task_path(task))
        if link_bytes is not None:
            link = json.loads(link_bytes)
            if link.get("task_id") != task or not conversation_task_link_is_terminal(link.get("status")):
                return
        repo = RuntimeRepository(runtime_db_path(root), read_only=True, existing_only=True)
        deadline = io.gateway_cleanup_deadline()
        try:
            closed = repo.closed_gateway_task_binding(owner_id=home.owner_id, task_id=task, run_id=binding["run_id"],
                    agent_run_id=binding["agent_run_id"], attempt_id=binding["attempt_id"], deadline=deadline)
        except ProjectionReadUnavailableError as error:
            if deadline is not None and error.reason == "projection_read_deadline":
                skip = "binding_deadline"
            return
        if not closed:
            return
        now = time.time()
        retained = set()  # 精确两键；每个结清回合最多记一次。
        for folder, name in sidecars:
            try:
                directory = open_directory_beneath(root, folder.relative_to(root).parts, require_dir_fd=True)
                try:
                    io._cleanup_orphan_lock_at(directory, name, current=now,
                                               min_age_seconds=0, on_skip=retained.add)
                finally:
                    os.close(directory)
            except FileNotFoundError:  # absent: this folder does not exist, so it holds no transition lock to retire
                continue
            except OSError:
                retained.add("proof_missing")
        skip = "busy" if "busy" in retained else ("proof_missing" if retained else None)
    except Exception:  # noqa: BLE001 退休只属维护，任何未知保留原锁，不改变已经发表的业务结果。
        return
    finally:
        if skip is not None:
            # 沿既有 /status health.closeout.counts（只写本线程计数格，不做 IO）。
            health_metrics.TERMINAL_CLOSEOUT.add(skip)


# 函数用途: 把排着的一组请求抄进历史库；抄不成只报错，还排着，下一组再抄。
def _copy_finished_requests_to_history(history, request_id):
    try:
        history.take()
    except recovery.DERIVED_RECORD_ERRORS as exc:
        side_effect_logging._report_gateway_side_effect_error("archive_gateway_history", request_id, exc)


# LLM: 回执的账在打开发布那笔提交之前看好；看不成只报副作用错误，对账车道照旧处理它，不拖累已经写好的答复。
# 函数用途: 给发布答复的那一笔提交带上“结清这句话自己的输入回执”；不归这里管时给 None。
@contextmanager
def _own_input_settlement(paths, request_id, conversation_store):
    settle = None
    with ExitStack() as held:
        if conversation_store is not None and kept_files.is_enabled(paths.root, scope="gateway"):
            try:
                settle = held.enter_context(
                    input_delivery_service.finished_input_settlement(paths, request_id, conversation_store))
            except recovery.DERIVED_RECORD_ERRORS as exc:  # keep: 这张回执还欠着，对账车道会再看它并报告原因
                side_effect_logging._report_gateway_side_effect_error("settle_finished_input", request_id, exc)
        yield settle


# LLM: 规范终态已经封口，这里的四份都是可重建的派生记录，任何一份写失败都只报副作用错误，由后台 projector 补齐。
#   网关的小文件都在一个库里时，流文件、答复投影、排队抄历史的请求号、完成标记和这句话自己的回执是同一笔提交；
#   攒够一组才写另一个历史库。
#   还在用文件的网关先写历史：写成了才写完成标记。
#   2026-11-17 W3：历史库头损坏时每个已封口回合都抛 DatabaseError，不能让它打断本轮队列扫描，答复投影也照常写出。
# 函数用途: 终态提交之后补齐历史、流文件、答复投影和完成标记。
def _publish_claimed_terminal_projections(paths, request_id, response, *, settlement_pending=None, conversation_store=None):
    def publish_answer():
        recovery.repair_gateway_chunk_projection(paths, request_id, response)
        display = recovery.gateway_terminal_response_projection(paths, request_id, response)
        recovery.publish_terminal_response_projection(paths, request_id, display)

    history = GatewayHistoryIndex(paths) if kept_files.is_enabled(paths.root, scope="gateway") else None
    group_full = False
    try:
        if history is None:
            append_gateway_history_once(paths, response)
    except recovery.DERIVED_RECORD_ERRORS as exc:
        side_effect_logging._report_gateway_side_effect_error("archive_gateway_history", request_id, exc)
    else:
        try:
            with (_own_input_settlement(paths, request_id, conversation_store) as settle_input,
                  kept_files.one_commit(paths.root, durable=False)):
                publish_answer()
                if history is not None:
                    group_full = history.hold(request_id)
                recovery.mark_gateway_terminal_projection_complete(paths, request_id, response,
                                                                   settlement_pending=settlement_pending)
                if settle_input is not None:
                    settle_input()
            if group_full:
                _copy_finished_requests_to_history(history, request_id)
            return
        except recovery.DERIVED_RECORD_ERRORS as exc:
            # 完成标记只是可重建加速索引，不能因标记写失败反过来把成功回合改成失败；答复投影下面单独再写。
            side_effect_logging._report_gateway_side_effect_error("archive_gateway_terminal_marker", request_id, exc)
    try:
        publish_answer()
    except recovery.DERIVED_RECORD_ERRORS as exc:
        side_effect_logging._report_gateway_side_effect_error("archive_gateway_chunk_stream", request_id, exc)


# LLM: 普通异常沿main终态；精确typed/Call/心跳/runner出处保processing，退出后仅既存观察或保守未结，不授重放。
# LLM: 原native及真实outer链未结不得普通FAILED/finish；查链仅保原Future债务，持久UNKNOWN仍须实际producer另核。
# 函数用途: 只结清普通初始化失败，实际未结由原Future和准确canonical事实承担。
def terminalize_unhandled_claimed_gateway_request(
    paths: GatewayPaths,
    processing_path: Path,
    error: BaseException,
    *,
    agent: SimpleAgent | None = None,
    expected_execution_attempt_id: str = "",
    expected_lease_epoch: int = 0,
) -> None:
    """Fail closed when a claimed request raises before its normal handler.

    The dispatcher has already removed the request from the inbox.  Every exit
    ordinary path creates one terminal response and moves the claim out of
    ``processing``; exact typed unknown retains the original claim.
    Otherwise a Python/runtime initialization error becomes a
    false hour-long running task.
    """
    if isinstance(error, _TerminalCloseoutIntentUnavailable) or agent_tool_approval.find_approval_retirement_error(error) is not None:
        return

    if isinstance(error, worker_owner_epoch.StaleOwnerEpoch):
        binding = _finish_epoch_binding(processing_path, processing_path.stem, expected_execution_attempt_id)
        if binding is not None:
            _observe_stale_owner_epoch(binding, processing_path, processing_path.stem, expected_execution_attempt_id, error)
        return
    for delay in _WAIT_POLL_STEPS_SECONDS:
        report = read_json_file_report(
            processing_path, context="gateway.worker.unhandled_request.read", blocking=False,
        )
        if not (report.lock_busy or report.transient):
            break
        time.sleep(delay)
    if report.load_error is not None:
        return
    request = report.payload
    request_id = processing_path.stem
    if not _matches_worker_claim(request, request_id, expected_execution_attempt_id, expected_lease_epoch):
        return
    try:
        require_standalone_request(request)
    except StandaloneSourceUnproven as unsupported:
        _report_unsupported_request(processing_path, unsupported)
        return
    expected = (request_id, expected_execution_attempt_id, expected_lease_epoch)
    if (request_errors.recorded_bounded_request_unknown(error, request, expected)
            or request_errors.recorded_heartbeat_request_unknown(error, request, expected)):
        return
    if request_errors.request_resource_exit_unconfirmed(error):
        # 来源已失效或未能原位观察时保留未结事实。
        side_effect_logging._report_gateway_side_effect_error("unattributed_resource_execution_unknown", request_id, error)
        return
    response = gateway_unhandled_worker_error_response(processing_path, request, error, request_id=request_id)
    with ExitStack() as leases:
        _finish_claimed_gateway_request(
            paths,
            processing_path,
            request_id,
            response,
            conversation_store=_conversation_store_for_request(agent, request, paths, leases),
            expected_execution_attempt_id=expected_execution_attempt_id,
            expected_lease_epoch=expected_lease_epoch,
        )


def _record_approval_retirement_unknown(paths, path, error, *, agent):
    def observe(current):
        if (request_errors.request_resource_exit_unconfirmed(error) or not agent_tool_approval.approval_retirement_request_matches(
                error, path, current, io.gateway_request_fingerprint(current, path.stem), agent=agent)):
            return current
        observation = {"schema_version": "gateway_execution_outcome.v1", "status": "unknown",
                       "request_id": current["id"], "execution_attempt_id": current["execution_attempt_id"],
                       "lease_epoch": current["lease_epoch"], "lease_owner": current["lease_owner"],
                       "error_code": error.error_code, "phase": "approval_retirement", "operation_entered": None,
                       "approval_retirement": agent_tool_approval.approval_retirement_diagnostic(error)}
        return {**current, "execution_outcome": observation}

    with gateway_turn_transition(paths, path.stem):
        update_json_file_atomic(path, observe, require_existing=True)


# LLM: Terminalization may need the owner-scoped ConversationStore, but owner resolution failure
# must never fall back to the bootstrap agent and cross an isolation boundary.
# 函数用途: 尽力取得请求所属的会话存储，失败时返回空供收口继续归档。
def _conversation_store_for_request(
    agent: SimpleAgent | None, payload: dict, paths: GatewayPaths, leases: ExitStack,
) -> object | None:
    if agent is None:
        return None
    try:
        if MANAGED_BUSINESS_INGRESS_KEY in payload:
            return _resolve_request_agent(agent, payload, leases, managed_paths=paths).conversation_store
        return _resolve_request_agent(agent, payload).conversation_store
    except Exception:
        return None


# LLM: 只在原T→JSON锁内按当前正文计算等待计数；原因/码变化立即刷新，同对才节流。
# 函数用途: 从现存队列记录算本次等待字段，不借旧扫描覆盖新计数或进队时间。
def _current_admission_wait_fields(payload: dict, path: Path, fields: dict) -> dict:
    now = float(fields["admission_wait_at"])
    waited_since = _admission_wait_since(payload, path)
    try:
        last_signal = float(payload.get("admission_wait_at") or 0.0)
    except (TypeError, ValueError):
        last_signal = 0.0
    same = all(str(payload.get(key) or "") == str(fields.get(key) or "")
               for key in ("admission_wait_reason", "admission_wait_error_code"))
    if same and last_signal and now - last_signal < _ADMISSION_WAIT_REFRESH_SECONDS:
        return {}
    try:
        count = max(0, int(payload.get("admission_wait_count") or 0))
    except (TypeError, ValueError):
        count = 0
    updated = {**fields,
        "admission_wait_count": count + 1,
        "admission_wait_since": waited_since or now,
    }
    if waited_since and not _has_queue_order_timestamp(payload):
        # 老请求/旁路生产者可能没有任何进队时间戳,此时排序回退用文件 mtime;我们改写文件会把
        # 它一直往后挤(等于自己制造饥饿)。第一次写等待信号时把"改写前的 mtime"钉成 created_at,
        # 顺序从此稳定,不再随等待信号漂移。
        updated["created_at"] = waited_since
    return updated
