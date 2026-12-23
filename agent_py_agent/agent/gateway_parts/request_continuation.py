"""在模型或工具等待期间保存原 Gateway 请求执行权。"""

from __future__ import annotations

import contextvars
import heapq
import itertools
import logging
import re
import time
from collections import OrderedDict
from concurrent.futures import Future, InvalidStateError
from contextlib import nullcontext
from dataclasses import dataclass, field
from threading import Condition, Event, Thread

from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..concurrency.interrupt import (
    InterruptHandle,
    close_continuation_interrupt,
    continuation_interrupt_scope,
)
from ..concurrency.work_item_pool import ParkedFutureGroup, WorkItemHandle
from ..io.sqlite_scope import sqlite_connection_scope
from ..observability.concurrency_metrics import gateway_worker_busy
from .io import (
    flush_active_turn_buffer,
    read_json_snapshot,
    try_gateway_turn_transition,
    update_json_file_atomic,
)
from .paths import gateway_paths_from_root
from .queue_service import GatewayClaim

# 续跑读取或提交暂遇占用时用于安排下一次尝试的基础间隔。
_READ_RETRY_SECONDS = 0.05
# 请求续跑截止堆在重建前额外容忍的旧记录数量。
_DEADLINE_HEAP_SLACK = 16
# 将原请求续跑重新提交到执行队列时允许的失败次数。
_RESUME_SUBMIT_RETRY_COUNT = 3
# 续跑调度单次可从到期队列移入就绪队列的请求数。
_DUE_PROMOTION_BATCH = 4
# 同一所有者有等待项时可连续优先处理的续跑完成项数。
_OWNER_COMPLETED_BURST = 2
_logger = logging.getLogger(__name__)
_MODEL_WAIT_CLOSEOUT_KEY = "model_wait_closeout"
_MODEL_WAIT_CLOSEOUT_SCHEMA = "gateway_model_wait_closeout.v1"
_LEGACY_PREPARED_FIELDS = frozenset({
    "schema_version", "request_id", "execution_attempt_id", "lease_epoch",
    "lease_owner", "model_call_id", "phase",
})
_STANDALONE_ATTEMPT_ID = re.compile(r"gateway-attempt-[0-9a-f]{32}")
# 宿主停机排空（drain(cancel_active=True)）给本请求续片置位的结构化事实。业务片在续片自己的 Context 里读取，
# 据此区分“宿主停机打断”与用户停止，不读异常文本；续片之外直接调用请求入口时恒为未置位。
_HOST_STOP_DRAINED: contextvars.ContextVar[Event | None] = contextvars.ContextVar(
    "gateway_request_host_stop_drained", default=None)


def request_host_stop_drained() -> bool:
    """当前请求续片是否已被宿主停机排空打断。"""
    drained = _HOST_STOP_DRAINED.get()
    return drained is not None and drained.is_set()


def _claim_matches(claim: GatewayClaim, row: dict) -> bool:
    return (row.get("status") == "processing"
            and row.get("id") == claim.request_id
            and row.get("execution_attempt_id") == claim.execution_attempt_id
            and type(row.get("lease_epoch")) is int
            and row["lease_epoch"] == claim.lease_epoch
            and row.get("lease_owner") == claim.lease_owner)


def user_stop_requested(row: dict) -> bool:
    """用户停止先发工具围栏，不能用停机信号覆盖随后才提交的取消。"""
    return row.get("cancel_requested") is True or bool(row.get("tool_stop_fence"))


def checkpoint_host_stop(claim: GatewayClaim, request: dict) -> str:
    """借用当前续片的 T→JSON 提交边界；只记录原因，不授予新执行权。"""
    from .io import gateway_turn_transition, validated_gateway_request_fingerprint

    reason = "stale"

    def checkpoint(row):
        nonlocal reason
        if (not _claim_matches(claim, row)
                or validated_gateway_request_fingerprint(row, claim.request_id)
                != validated_gateway_request_fingerprint(request, claim.request_id)):
            raise _UnmatchedModelClaim
        wait = read_model_wait_closeout(row)
        if user_stop_requested(row) or (wait and wait["phase"] == "stop" and wait.get("reason") != "gateway_shutdown"):
            reason = "request_cancelled"
            return row
        if (row.get("turn_phase", "open") != "open" or row.get("terminal_response") is not None
                or ("model_wait_closeout" in row and (not wait or wait["phase"] == "timeout"))):
            return row
        reason = "gateway_shutdown"
        return {**row, "interruption_reason": reason, "status_phase": "closing",
                "status_message": "服务正在重启，稍后会自动接着处理。"}

    paths = gateway_paths_from_root(claim.path.parent.parent.parent)
    try:
        # 最后一片退出后不能再投递 retry，直接复用原短事务；只等当前写者，不等工具或模型。
        with continuation_interrupt_scope(None), gateway_turn_transition(paths, claim.request_id):
            update_json_file_atomic(claim.path, checkpoint, require_existing=True)
    except (_UnmatchedModelClaim, FileNotFoundError):
        return "stale"
    return reason


def read_model_wait_closeout(row: dict) -> dict | None:
    """只投影同一持久领取代次的宿主模型等待检查点。"""
    record = _validated_model_wait_closeout(row)
    if record is None or any(type(record[k]) is not type(row.get(k)) or record[k] != row.get(k)
                             for k in ("execution_attempt_id", "lease_epoch", "lease_owner")):
        return None
    return record


def _validated_model_wait_closeout(row: dict) -> dict | None:
    record = row.get(_MODEL_WAIT_CLOSEOUT_KEY)
    if (not isinstance(record, dict) or record.get("schema_version") != _MODEL_WAIT_CLOSEOUT_SCHEMA
            or not isinstance(record.get("model_call_id"), str) or not record["model_call_id"]
            or record.get("phase") not in ("prepared", "stop", "timeout")
            or not isinstance(record.get("request_id"), str) or not record["request_id"] or row.get("id") != record["request_id"]
            or not isinstance(record.get("execution_attempt_id"), str) or not record["execution_attempt_id"]
            or not isinstance(record.get("lease_owner"), str) or not record["lease_owner"]
            or type(record.get("lease_epoch")) is not int or record["lease_epoch"] <= 0):
        return None
    reason = record.get("reason")
    if reason is not None and reason not in {
        "prepared": (), "stop": ("request_cancelled", "gateway_shutdown"), "timeout": ("provider_wall_deadline",),
    }[record["phase"]]:
        return None
    return record


def classify_model_wait_closeout_for_recovery(row: dict) -> tuple[str, dict | None]:
    """仅恢复器可将较早的预写标记作为仍有未知副作用的证据。"""
    record = read_model_wait_closeout(row)
    if record is not None:
        return "same_generation", record
    record = _validated_model_wait_closeout(row)
    attempt, owner, epoch = (row.get(key) for key in ("execution_attempt_id", "lease_owner", "lease_epoch"))
    # 独立 Gateway 的领取同时写 attempt 和 owner。旧标记必须符合它自己的原领取关系。
    if (record is not None and record["phase"] == "prepared"
            and type(epoch) is int and type(attempt) is str and attempt and attempt == owner
            and record["execution_attempt_id"] == record["lease_owner"] != attempt
            and record["lease_epoch"] < epoch):
        if (record.keys() == _LEGACY_PREPARED_FIELDS
                and _STANDALONE_ATTEMPT_ID.fullmatch(attempt)
                and _STANDALONE_ATTEMPT_ID.fullmatch(record["execution_attempt_id"])):
            return "earlier_legacy", record
        return "earlier_verified", record
    return "unconfirmed", None


class _UnmatchedModelClaim(Exception):
    """终止原行事务，避免把坏账、已归档或别代领取重新写回。"""


class _ClosedModelClaim(Exception):
    """停止、超时或取消已提交，保留原文件的每个字节。"""


class _PreparedModelWaitChanged(Exception):
    """原模型等待标记已删除或被替换，保留原文件的每个字节。"""


def _clear_prepared_model_wait(claim: GatewayClaim, model_call_id: str) -> str:
    def update(row):
        if not _claim_matches(claim, row):
            raise _UnmatchedModelClaim
        marker = read_model_wait_closeout(row)
        if marker is None or marker["model_call_id"] != model_call_id or marker["phase"] != "prepared":
            raise _PreparedModelWaitChanged
        row.pop(_MODEL_WAIT_CLOSEOUT_KEY)
        return row

    try:
        return _update_model_wait(claim, update)
    except _PreparedModelWaitChanged:
        return "recorded"


def _record_model_wait(claim: GatewayClaim, model_call_id: str, phase: str, *, shutdown: bool = False) -> str:
    marker = {"schema_version": _MODEL_WAIT_CLOSEOUT_SCHEMA, "request_id": claim.request_id,
              "execution_attempt_id": claim.execution_attempt_id, "lease_epoch": claim.lease_epoch,
              "lease_owner": claim.lease_owner, "model_call_id": model_call_id, "phase": phase}

    def update(row):
        if not _claim_matches(claim, row):
            raise _UnmatchedModelClaim
        from .daemon_metadata import complete_process_identity

        record = dict(marker)
        # 保留现行字段的存在性。缺证是本代事实，不能在后来被识别为历史格式。
        record["lease_process_identity"] = complete_process_identity(row.get("lease_process_identity"))
        fingerprint = row.get("request_fingerprint")
        record["request_fingerprint"] = fingerprint if isinstance(fingerprint, str) and fingerprint else None
        if phase == "stop":
            record["reason"] = ("gateway_shutdown" if shutdown and not user_stop_requested(row) else "request_cancelled")
        elif phase == "timeout":
            record["reason"] = "provider_wall_deadline"
        previous = read_model_wait_closeout(row)
        if (phase == "stop" and previous and previous["model_call_id"] == model_call_id
                and previous["phase"] in {"stop", "timeout"} and not user_stop_requested(row)):
            # 超时或用户停止已先提交，迟到的关机通知不能把它改成新的续跑机会。
            return row
        if phase == "prepared":
            if (user_stop_requested(row)
                    or (previous is not None and previous["phase"] != "prepared"
                        and (previous["phase"] == "stop" or previous["model_call_id"] == model_call_id))):
                raise _ClosedModelClaim
        if row.get(_MODEL_WAIT_CLOSEOUT_KEY) == record:
            return row
        if phase == "stop":
            message = ("Gateway 正在关闭，模型调用已停止接收结果，正在等待底层退出。"
                       if record["reason"] == "gateway_shutdown" else "模型调用已停止接收结果，正在等待底层退出。")
            return {**row, _MODEL_WAIT_CLOSEOUT_KEY: record, "status_phase": "closing", "status_message": message,
                    "interruption_reason": record["reason"]}
        if phase == "timeout":
            return {**row, _MODEL_WAIT_CLOSEOUT_KEY: record, "status_phase": "closing",
                    "status_message": "模型接口请求超时，正在等待底层调用退出。"}
        if row.get("status_phase") == "closing":
            cleaned = {k: v for k, v in row.items() if k not in ("status_phase", "status_message")}
            return {**cleaned, _MODEL_WAIT_CLOSEOUT_KEY: record}
        return {**row, _MODEL_WAIT_CLOSEOUT_KEY: record}

    return _update_model_wait(claim, update)


def _update_model_wait(claim: GatewayClaim, update) -> str:
    paths = gateway_paths_from_root(claim.path.parent.parent.parent)
    try:
        with continuation_interrupt_scope(None), try_gateway_turn_transition(paths, claim.request_id, create=False) as acquired:
            if not acquired:
                source = read_json_snapshot(claim.path, context="gateway.model_wait.closeout_source")
                return "retry" if source.load_error or _claim_matches(claim, source.payload) else "stale"
            update_json_file_atomic(claim.path, update, require_existing=True, blocking=False)
    except _UnmatchedModelClaim:
        source = read_json_snapshot(claim.path, context="gateway.model_wait.closeout_source")
        return "retry" if source.load_error or _claim_matches(claim, source.payload) else "stale"
    except (FileNotFoundError, _ClosedModelClaim):
        return "stale"
    except BlockingIOError:
        return "retry"
    return "recorded"


@dataclass(eq=False)
class _RequestContinuation:
    claim: GatewayClaim
    steps: object
    owner_key: str = ""
    result: Future = field(default_factory=Future)
    context: contextvars.Context = field(default_factory=contextvars.copy_context)
    interrupt: InterruptHandle = field(default_factory=InterruptHandle)
    parked: object = None
    outcome: object = None
    prepared: bool = False
    publication_reserved: bool = False
    recorded_failure: bool = False
    host_stop: Event = field(default_factory=Event)
    retry_at: float = 0.0
    timer: int | None = None
    running: str = ""
    enqueued: str = ""
    signalled: bool = False
    submit_failures: int = 0
    submit_error: BaseException | None = None
    submit_retry_at: float = 0.0
    create_steps: object = None
    park_generation: int = 0
    notified_generation: int = 0
    wake_cleanup: object = None

    def __post_init__(self) -> None:
        # 业务片都经本续片 Context 推进，排空事实随之可见；Context 只持 Event，不反向引用续片。
        self.context.run(_HOST_STOP_DRAINED.set, self.host_stop)

    @property
    def shutdown_requested(self) -> bool:
        return self.host_stop.is_set()

    @property
    def key(self) -> tuple[str, str, int]:
        return self.claim.request_id, self.claim.execution_attempt_id, self.claim.lease_epoch

    def _record(self, phase: str) -> bool:
        status = _record_model_wait(self.claim, self.parked.model_call_id, phase, shutdown=self.shutdown_requested)
        return self._model_wait_transition_ready(status)

    def _model_wait_transition_ready(self, status: str) -> bool:
        if status == "retry":
            self.retry_at = time.monotonic() + _READ_RETRY_SECONDS
            return False
        if status == "stale":
            self.interrupt.cancel()
        return True

    def publish_prepared(self) -> bool:
        # 这里只发布原领取的持久证据；原探测工位复核后才有权启动该物理项。
        with continuation_interrupt_scope(self.interrupt):
            self.retry_at = 0.0
            if self.interrupt.cancelled:
                return True
            self.prepared = self._record("prepared")
            if self.prepared:
                flush_active_turn_buffer(self.claim.path, durable=True)
            if self.prepared and self.interrupt.cancelled:
                row = read_json_snapshot(self.claim.path, context="gateway.model_wait.closeout_source").payload
                marker = read_model_wait_closeout(row)
                if marker is not None and marker["phase"] != "prepared":
                    self.recorded_failure = True
            return self.prepared

    def _prepare_tool_wait(self) -> bool:
        if not self.interrupt.cancelled:
            report = read_json_snapshot(self.claim.path, context="gateway.tool_continuation")
            if report.load_error and not self.parked.exited():
                self.retry_at = time.monotonic() + _READ_RETRY_SECONDS
                return False
            if (report.load_error or not _claim_matches(self.claim, report.payload)
                    or report.payload.get("cancel_requested") is True):
                self.interrupt.cancel()
        if not self.parked.ready():
            return False
        # 到期已获本轮推进资格。须等业务片重设期限，避免旧期限反复抢回探测车道。
        self.outcome = True
        return True

    def _prepare(self, *, may_start: bool) -> bool:
        self.retry_at = 0.0
        if isinstance(self.parked, ParkedFutureGroup):
            # 探针排队期间可能已结清。恢复业务片时仍会读取当前领取和取消事实。
            if may_start and self.parked.exited():
                return True
            return self._prepare_tool_wait()
        if not self.interrupt.cancelled:
            report = read_json_snapshot(self.claim.path, context="gateway.model_continuation")
            if report.load_error:
                if self.outcome is None:
                    self.outcome = self.parked.try_failure()
                if self.outcome is None or self.outcome.exc is None:
                    self.retry_at = time.monotonic() + _READ_RETRY_SECONDS
                    return False
            elif (not _claim_matches(self.claim, report.payload) or report.payload.get("cancel_requested") is True
                    or report.payload.get("tool_stop_fence")):
                self.interrupt.cancel()
            elif not self.parked.started and self.prepared:
                marker = read_model_wait_closeout(report.payload)
                if (marker is None or marker["phase"] != "prepared"
                        or marker["model_call_id"] != self.parked.model_call_id):
                    # 已发布的原许可被更换或撤销，取消本地工项也不得覆盖后继的凭据。
                    self.recorded_failure = True
                    self.interrupt.cancel()
        if not self.parked.started:
            if not may_start or not (self.prepared or self.interrupt.cancelled):
                return False
            self.parked.start()
        if self.interrupt.cancelled or self.outcome is None:
            self.outcome = self.parked.try_result()
        if self.outcome is None:
            return False
        phase = self.outcome.guard_outcome
        if phase and not self.recorded_failure:
            if not self._record(phase):
                return False
            self.recorded_failure = True
        if not self.parked.exited():
            return False
        if not phase:
            status = _clear_prepared_model_wait(self.claim, self.parked.model_call_id)
            return self._model_wait_transition_ready(status)
        return True

    def probe(self) -> bool:
        with continuation_interrupt_scope(self.interrupt):
            return self._prepare(may_start=True)

    def advance(self) -> None:
        with continuation_interrupt_scope(self.interrupt), sqlite_connection_scope(True):
            if self.parked is not None and not self._prepare(may_start=False):
                return
            outcome, self.outcome = self.outcome, None
            self.recorded_failure = False
            if self.steps is None:
                self.steps = self.create_steps()
                self.create_steps = None
            try:
                self.parked = self.steps.send(outcome)
            except BaseException:
                # 生成器已结束，自身 finally 已结清它持有的物理工作。旧停泊（如纯计时重试）不再是未结义务，
                # 收口须直接交付原结果或原异常，不得因旧停泊未退出而向已结束的生成器重发。
                self.parked = None
                raise
            self.prepared = False
            self.park_generation += 1

    def close(self) -> None:
        try:
            if self.steps is not None:
                self.context.run(self.steps.close)
        finally:
            close_continuation_interrupt(self.interrupt)


@dataclass
class _OwnerBodyQueue:
    waiting: OrderedDict[_RequestContinuation, None] = field(default_factory=OrderedDict)
    completed: OrderedDict[_RequestContinuation, None] = field(default_factory=OrderedDict)
    completed_streak: int = 0

    def __bool__(self) -> bool:
        return bool(self.waiting or self.completed)

    def take(self) -> _RequestContinuation:
        if self.completed and (not self.waiting or self.completed_streak < _OWNER_COMPLETED_BURST):
            self.completed_streak = min(self.completed_streak + 1, _OWNER_COMPLETED_BURST)
            return self.completed.popitem(last=False)[0]
        self.completed_streak = 0
        return self.waiting.popitem(last=False)[0]


class _OwnerProbeQueue:
    """按 owner 轮转。同类工作只有在获得对应工位后才交给执行器。"""

    def __init__(self, limit):
        self.limit = limit
        self.running = 0
        self.by_owner = {}
        self.waiting = {}
        self.eligible = OrderedDict()

    def __bool__(self):
        return bool(self.waiting)

    def _can_run(self, owner):
        return self.by_owner.get(owner, 0) < max(1, self.limit - 1)

    def add(self, item):
        owner = item.owner_key
        self.waiting.setdefault(owner, OrderedDict())[item] = None
        if self._can_run(owner):
            self.eligible.setdefault(owner, None)

    def remove(self, item):
        owner = item.owner_key
        queue = self.waiting[owner]
        del queue[item]
        if not queue:
            del self.waiting[owner]
            self.eligible.pop(owner, None)

    def take(self):
        if not self.eligible or self.running >= self.limit:
            return None
        owner, _ = self.eligible.popitem(last=False)
        queue = self.waiting[owner]
        item, _ = queue.popitem(last=False)
        if queue:
            self.eligible[owner] = None
        else:
            del self.waiting[owner]
        return item

    def reserve(self, owner):
        self.running += 1
        self.by_owner[owner] = self.by_owner.get(owner, 0) + 1
        if not self._can_run(owner):
            self.eligible.pop(owner, None)

    def release(self, owner):
        self.running -= 1
        self.by_owner[owner] -= 1
        if not self.by_owner[owner]:
            del self.by_owner[owner]
        if owner in self.waiting and self._can_run(owner):
            self.eligible.setdefault(owner, None)


class GatewayRequestContinuations:
    """活跃请求共享进程期限堆，原执行池分别推进探针片和业务片。"""

    def __init__(self, executor, *, max_running=None, max_owner_running=None, ready_executor=None,
                 max_ready_running=1, subscribe_parked=None, exec_stall_watch=None) -> None:
        if type(max_ready_running) is not int or max_ready_running <= 0:
            raise ValueError("max_ready_running 必须为正整数")
        for name, value in (("max_running", max_running), ("max_owner_running", max_owner_running)):
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"{name} 必须是正整数或 None")
        self._executor = executor
        self._ready_executor = ready_executor if ready_executor is not None else executor
        self._max_running = max_running
        self._max_owner_running = max_owner_running
        self._body_running = 0
        self._max_ready_running = max_ready_running
        self._subscribe_parked = subscribe_parked
        self._exec_stall_watch = exec_stall_watch
        self._publish_executor = DurableDaemonThreadPoolExecutor(
            max_workers=max_ready_running, thread_name_prefix="gw-model-publish",
            idle_timeout_seconds=getattr(self._ready_executor, "_idle_timeout", None),
        )
        self._owner_running: dict[str, int] = {}
        self._body_by_owner: dict[str, _OwnerBodyQueue] = {}
        self._eligible: OrderedDict[str, None] = OrderedDict()
        self._gate = Condition()
        self._active: dict[tuple[str, str, int], _RequestContinuation] = {}
        self._ready = _OwnerProbeQueue(max_ready_running)
        self._publication = _OwnerProbeQueue(max_ready_running)
        self._probe_lanes = {"probe": self._ready, "publish": self._publication}
        self._prefer_publication = False
        self._deadlines: list[tuple[float, int]] = []
        self._timed: dict[int, _RequestContinuation] = {}
        self._sequence = itertools.count()
        self._observer = None
        self._waiting_until: float | None = None
        self._drained: Future = Future()
        self._draining = False

    def submit(self, claim: GatewayClaim, create_steps, *, owner_key="", on_done=None) -> Future:
        continuation = _RequestContinuation(claim, None, owner_key, create_steps=create_steps)
        with self._gate:
            original = self._active.get(continuation.key)
            if original is None:
                if self._draining:
                    raise RuntimeError("Gateway 关闭中，未提交新的请求执行片")
                self._schedule_observer()
                continuation.result.set_running_or_notify_cancel()
                if self._eligible or not self._has_body_slot() or not self._owner_eligible(owner_key):
                    if on_done is not None:
                        continuation.result.add_done_callback(on_done)
                    self._active[continuation.key] = continuation
                    self._enqueue(continuation, "body")
                    self._wake_observer_if_needed()
                    return continuation.result
                self._active[continuation.key] = continuation
                self._reserve(continuation, "body")
        if original is not None:
            # 已完成的 Future 会在当前线程立即运行回调，必须先退出调度锁。
            if on_done is not None:
                original.result.add_done_callback(on_done)
            return original.result
        try:
            self._launch(continuation, "body", on_done=on_done)
        except BaseException as error:
            self._finish(continuation, error=error)
            raise
        return continuation.result

    def _launch(self, continuation, lane, *, on_done=None) -> None:
        dispatch_decided = Event()
        accepted = False

        def start_if_accepted() -> None:
            dispatch_decided.wait()
            if accepted:
                self._advance(continuation, lane)

        executor = self._publish_executor if lane == "publish" else (
            self._ready_executor if lane == "probe" else self._executor)
        try:
            executor.submit(start_if_accepted)
            if on_done is not None:
                continuation.result.add_done_callback(on_done)
            accepted = True
        finally:
            # 取得成功回执并绑定收尾后，才允许工位进入业务片。
            dispatch_decided.set()

    def drain(self, *, cancel_active: bool = True) -> Future:
        """关闭新提交，正常停机继续等待原请求完成并收回物理责任。"""
        with self._gate:
            self._draining = True
            empty = not self._active
            continuations = tuple(self._active.values()) if cancel_active else ()
            for continuation in continuations:
                continuation.host_stop.set()
            self._wake_observer_if_needed()
        for continuation in continuations:
            continuation.interrupt.cancel()
            self._signal(continuation, continuation.notified_generation)
        if empty:
            self._finish_drain()
        return self._drained

    def _finish_drain(self) -> None:
        self._publish_executor.shutdown(wait=False)
        try:
            self._drained.set_result(None)
        except InvalidStateError:
            pass

    def _finish(self, continuation, *, value=None, error=None) -> None:
        try:
            try:
                if continuation.wake_cleanup is not None:
                    continuation.wake_cleanup()
            finally:
                continuation.close()
        except BaseException as close_error:
            if error is None:
                error = close_error
        continuation.submit_error = None
        try:
            # 停机需等 Future 的准入归还回调完成。回调和生成器关闭均不持调度锁。
            if error is None:
                continuation.result.set_result(value)
            else:
                continuation.result.set_exception(error)
        finally:
            with self._gate:
                del self._active[continuation.key]
                self._release(continuation)
                self._release_publication(continuation)
                self._clear_timer(continuation)
                drained = self._draining and not self._active
                self._wake_observer_if_needed()
            if drained:
                self._finish_drain()

    def _submit(self, continuation, lane) -> None:
        with self._gate:
            drain_error = continuation.submit_error if self._draining else None
        if drain_error is not None and self._physical_work_exited(continuation):
            self._finish(continuation, error=drain_error)
            return
        try:
            self._launch(continuation, lane)
        except BaseException as error:
            self._defer_failed_slice(continuation, error)

    @staticmethod
    def _physical_work_exited(continuation) -> bool:
        parked = continuation.parked
        if parked is None:
            return True
        if not isinstance(parked, ParkedFutureGroup) and not parked.started:
            worker = parked.worker
            if isinstance(worker, WorkItemHandle):
                # 结算会触发唤醒回调。调用方持有运行车道，且已退出调度锁。
                worker.cancel_if_not_started()
        return parked.exited()

    def _defer_failed_slice(self, continuation, error) -> None:
        with self._gate:
            continuation.submit_failures += 1
            continuation.submit_error = error
            failures = continuation.submit_failures
            may_finish = self._draining or failures >= _RESUME_SUBMIT_RETRY_COUNT
        if failures == _RESUME_SUBMIT_RETRY_COUNT:
            _logger.error("gateway continuation submission repeatedly failed: request=%s error=%s",
                          continuation.claim.request_id, type(error).__name__)
        if may_finish and self._physical_work_exited(continuation):
            # 收口期间继续持有运行车道，避免唤醒与计时器重复领取原生成器。
            self._finish(continuation, error=error)
            return
        with self._gate:
            self._release(continuation)
            self._clear_timer(continuation)
            deadline = time.monotonic() + _READ_RETRY_SECONDS * min(failures, _RESUME_SUBMIT_RETRY_COUNT)
            continuation.submit_retry_at = deadline
            self._arm_timer(continuation, deadline)
            self._wake_observer_if_needed()

    def _advance(self, continuation, lane) -> None:
        generation = continuation.park_generation
        runnable = completed = published = False
        try:
            if lane == "publish":
                published = continuation.context.run(continuation.publish_prepared)
            elif lane == "probe":
                runnable = continuation.context.run(continuation.probe)
                # 仅消费原物理调用的退出证明。输入探测计时器也能唤醒业务片，但仍排普通队列。
                completed = runnable and continuation.parked.exited()
            else:
                gateway_worker_busy(1)
                try:
                    with self._exec_stall_watch.worker() if self._exec_stall_watch is not None else nullcontext():
                        continuation.context.run(continuation.advance)
                finally:
                    gateway_worker_busy(-1)
        except BaseException as error:
            if lane in self._probe_lanes or (continuation.parked is not None and not continuation.parked.exited()):
                self._defer_failed_slice(continuation, error)
            elif isinstance(error, StopIteration):
                self._finish(continuation, value=error.value)
            else:
                self._finish(continuation, error=error)
            return
        parked = continuation.parked
        try:
            if continuation.park_generation != generation:
                self._register_wake(continuation, parked)
        except Exception as error:
            self._defer_failed_slice(continuation, error)
            return
        handoff = None
        with self._gate:
            self._release(continuation, hold_publication=published and not continuation.interrupt.cancelled)
            continuation.submit_failures = 0
            continuation.submit_error = None
            continuation.submit_retry_at = 0.0
            self._clear_timer(continuation)
            deadline = continuation.retry_at or (parked.deadline if continuation.outcome is None else None)
            if deadline is not None:
                self._arm_timer(continuation, deadline)
            if runnable:
                self._enqueue(continuation, "body", completed=completed)
            elif published or continuation.signalled:
                self._enqueue_woken(continuation)
            if published:
                # 已有就绪位时按原 owner 队列直接交接，缩短已发表但未启动的窗口。
                handoff = self._ready.take()
                if handoff is not None:
                    self._reserve(handoff, "probe")
            self._wake_observer_if_needed()
        if handoff is not None:
            self._submit(handoff, "probe")

    def _register_wake(self, continuation, parked) -> None:
        if continuation.wake_cleanup is not None:
            continuation.wake_cleanup()
            continuation.wake_cleanup = None
        generation = continuation.park_generation
        with self._gate:
            continuation.notified_generation = generation
            # 当前片仍占着工位。登记完成后由 _advance 统一复核，不为初次探测再进一次调度门。
            continuation.signalled = True

        def wake():
            self._signal(continuation, generation)

        parked.notify_when_ready(wake)
        if self._subscribe_parked is not None:
            continuation.wake_cleanup = self._subscribe_parked(continuation.claim, parked, wake)

    def _signal(self, continuation, generation) -> None:
        # Callback 可能来自中断登记锁，只登记已发布代次并唤醒独立消费者。
        with self._gate:
            if (self._active.get(continuation.key) is not continuation or not generation
                    or continuation.notified_generation != generation):
                return
            continuation.signalled = True
            if not continuation.running:
                self._enqueue_woken(continuation)
                self._wake_observer_if_needed()

    def _enqueue_woken(self, continuation) -> None:
        if continuation.running or continuation.enqueued == "body":
            return
        # 物理 future 和 worker 的退出均已确认时，直接排原 owner 的有界优先队列。
        # 磁盘领取及取消仍由业务片在消费前复核。输入提示与模型启动仍走探针。
        parked = continuation.parked
        if ((isinstance(parked, ParkedFutureGroup) and parked.exited())
                or (not isinstance(parked, ParkedFutureGroup) and parked.started and parked.worker.done())):
            self._enqueue(continuation, "body", completed=True)
        else:
            self._enqueue(continuation, "probe")

    def _schedule_observer(self) -> None:
        if self._observer is None:
            observer = Thread(target=contextvars.Context().run, args=(self._observe,),
                              name="gw-ready-consumer", daemon=True)
            # 启动失败由提交方收口。成功启动后，观察者才接管后续重试。
            observer.start()
            self._observer = observer

    def running_bodies(self) -> int:
        """只取当前占用业务执行位的片数，不把停泊、探针和发布计入派发压力。"""
        with self._gate:
            return self._body_running

    def _has_body_slot(self) -> bool:
        return self._max_running is None or self._body_running < self._max_running

    def _owner_eligible(self, owner_key) -> bool:
        return self._max_owner_running is None or self._owner_running.get(owner_key, 0) < self._max_owner_running

    def _reserve(self, continuation, lane) -> None:
        continuation.enqueued = ""
        continuation.signalled = False
        continuation.running = lane
        if lane in self._probe_lanes:
            self._probe_lanes[lane].reserve(continuation.owner_key)
        else:
            self._body_running += 1
            owner = continuation.owner_key
            self._owner_running[owner] = self._owner_running.get(owner, 0) + 1

    def _release_publication(self, continuation) -> None:
        if continuation.publication_reserved:
            continuation.publication_reserved = False
            self._publication.release(continuation.owner_key)

    def _release(self, continuation, *, hold_publication=False) -> None:
        lane = continuation.running
        continuation.running = ""
        if hold_publication:
            # 已落盘至实际 start 之间仍算在原 owner 的发布额度，慢探针不能提前标记整条队列。
            continuation.publication_reserved = True
        elif lane in self._probe_lanes:
            self._probe_lanes[lane].release(continuation.owner_key)
        if continuation.publication_reserved and (continuation.parked.started or continuation.interrupt.cancelled):
            self._release_publication(continuation)
        if lane == "body":
            self._body_running -= 1
            owner = continuation.owner_key
            count = self._owner_running[owner] - 1
            if count:
                self._owner_running[owner] = count
            else:
                del self._owner_running[owner]
            if owner in self._body_by_owner and self._owner_eligible(owner):
                self._eligible.setdefault(owner, None)

    def _enqueue(self, continuation, lane, *, completed=False) -> None:
        # 未发出的物理模型项由原代次持久发布工序放行。慢盘不得占用就绪探测工位。
        if (lane == "probe" and continuation.parked is not None
                and not isinstance(continuation.parked, ParkedFutureGroup) and not continuation.parked.started
                and not continuation.prepared and not continuation.interrupt.cancelled):
            lane = "publish"
        if (continuation.running or continuation.enqueued == lane
                or time.monotonic() < continuation.submit_retry_at):
            return
        owner = continuation.owner_key
        if continuation.enqueued in self._probe_lanes:
            self._probe_lanes[continuation.enqueued].remove(continuation)
        if lane in self._probe_lanes:
            if continuation.enqueued == "body":
                pending = self._body_by_owner[owner]
                pending.waiting.pop(continuation, None)
                pending.completed.pop(continuation, None)
                if not pending:
                    del self._body_by_owner[owner]
                    self._eligible.pop(owner, None)
            self._probe_lanes[lane].add(continuation)
        else:
            pending = self._body_by_owner.get(owner)
            if pending is None:
                pending = self._body_by_owner[owner] = _OwnerBodyQueue()
            queue = pending.completed if completed else pending.waiting
            queue[continuation] = None
            if self._owner_eligible(owner):
                self._eligible.setdefault(owner, None)
        continuation.enqueued = lane

    def _pick(self):
        for lane in (("publish", "probe") if self._prefer_publication else ("probe", "publish")):
            item = self._probe_lanes[lane].take()
            if item is not None:
                self._prefer_publication = lane == "probe"
                return item, lane
        if not self._has_body_slot():
            return None
        while self._eligible:
            owner, _ = self._eligible.popitem(last=False)
            if not self._owner_eligible(owner):
                continue
            pending = self._body_by_owner[owner]
            continuation = pending.take()
            if pending:
                self._eligible[owner] = None
            else:
                del self._body_by_owner[owner]
            return continuation, "body"
        return None

    def _arm_timer(self, continuation, deadline: float) -> None:
        ticket = continuation.timer = next(self._sequence)
        self._timed[ticket] = continuation
        heapq.heappush(self._deadlines, (deadline, ticket))

    def _clear_timer(self, continuation) -> None:
        if continuation.timer is not None:
            self._timed.pop(continuation.timer, None)
            continuation.timer = None
        if len(self._deadlines) > 2 * len(self._timed) + _DEADLINE_HEAP_SLACK:
            self._deadlines = [entry for entry in self._deadlines if entry[1] in self._timed]
            heapq.heapify(self._deadlines)

    def _timer_delay(self) -> float | None:
        now = time.monotonic()
        for _ in range(_DUE_PROMOTION_BATCH):
            if not self._deadlines:
                return None
            deadline, ticket = self._deadlines[0]
            if ticket in self._timed and deadline > now:
                return deadline - now
            heapq.heappop(self._deadlines)
            continuation = self._timed.pop(ticket, None)
            if continuation is not None:
                continuation.timer = None
                continuation.signalled = True
                if continuation.enqueued != "body":
                    self._enqueue(continuation, "body" if continuation.parked is None else "probe")
        return 0.0 if self._deadlines else None

    def _wake_observer_if_needed(self) -> None:
        # 持原 gate，唯一消费者醒来后会连续取片。直接交接已占的工位不算可派发。
        until = self._waiting_until
        if until is None:
            return
        if ((self._draining and not self._active)
                or (self._deadlines and self._deadlines[0][0] < until)
                or (self._eligible and self._has_body_slot())
                or (self._ready.eligible and self._ready.running < self._ready.limit)
                or (self._publication.eligible and self._publication.running < self._publication.limit)):
            self._waiting_until = None
            self._gate.notify()

    def _observe(self) -> None:
        while True:
            with self._gate:
                if self._draining and not self._active:
                    self._observer = None
                    return
                delay = self._timer_delay()
                ready = self._pick()
                if ready is None:
                    self._waiting_until = self._deadlines[0][0] if delay is not None else float("inf")
                    try:
                        self._gate.wait(delay)
                    finally:
                        self._waiting_until = None
                    continue
                continuation, lane = ready
                self._reserve(continuation, lane)
            self._submit(continuation, lane)
