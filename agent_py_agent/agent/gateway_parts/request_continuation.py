"""在模型或工具等待期间保存原 Gateway 请求执行权。"""

from __future__ import annotations

import contextvars
import heapq
import itertools
import logging
import time
from collections import OrderedDict
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, field
from threading import Condition, Event, Thread

from ..concurrency.interrupt import (
    InterruptHandle,
    close_continuation_interrupt,
    continuation_interrupt_scope,
)
from ..concurrency.work_item_pool import ParkedFutureGroup
from ..io.sqlite_scope import sqlite_connection_scope
from ..observability.concurrency_metrics import gateway_worker_busy
from .io import read_json_snapshot, try_gateway_turn_transition, update_json_file_atomic
from .paths import gateway_paths_from_root
from .queue_service import GatewayClaim

_READ_RETRY_SECONDS = 0.05
_DEADLINE_HEAP_SLACK = 16
_RESUME_SUBMIT_RETRY_COUNT = 3
_DUE_PROMOTION_BATCH = 4
_OWNER_COMPLETED_BURST = 2
_logger = logging.getLogger(__name__)
_MODEL_WAIT_CLOSEOUT_KEY = "model_wait_closeout"
_MODEL_WAIT_CLOSEOUT_SCHEMA = "gateway_model_wait_closeout.v1"


def _claim_matches(claim: GatewayClaim, row: dict) -> bool:
    return (row.get("status") == "processing"
            and row.get("id") == claim.request_id
            and row.get("execution_attempt_id") == claim.execution_attempt_id
            and type(row.get("lease_epoch")) is int
            and row["lease_epoch"] == claim.lease_epoch
            and row.get("lease_owner") == claim.lease_owner)


def read_model_wait_closeout(row: dict) -> dict | None:
    """只投影同一持久领取代次的宿主模型等待检查点。"""
    record = row.get(_MODEL_WAIT_CLOSEOUT_KEY)
    if (not isinstance(record, dict) or record.get("schema_version") != _MODEL_WAIT_CLOSEOUT_SCHEMA
            or not isinstance(record.get("model_call_id"), str) or not record["model_call_id"]
            or record.get("phase") not in ("prepared", "stop", "timeout")
            or not isinstance(record.get("request_id"), str) or not record["request_id"] or row.get("id") != record["request_id"]
            or not isinstance(record.get("execution_attempt_id"), str) or not record["execution_attempt_id"]
            or not isinstance(record.get("lease_owner"), str) or not record["lease_owner"]
            or type(record.get("lease_epoch")) is not int or record["lease_epoch"] <= 0
            or any(type(record.get(k)) is not type(row.get(k)) or record.get(k) != row.get(k)
                   for k in ("execution_attempt_id", "lease_epoch", "lease_owner"))):
        return None
    reason = record.get("reason")
    if reason is not None and reason not in {
        "prepared": (), "stop": ("request_cancelled", "gateway_shutdown"), "timeout": ("provider_wall_deadline",),
    }[record["phase"]]:
        return None
    return record


def _record_model_wait(claim: GatewayClaim, model_call_id: str, phase: str, *, shutdown: bool = False) -> str:
    marker = {"schema_version": _MODEL_WAIT_CLOSEOUT_SCHEMA, "request_id": claim.request_id,
              "execution_attempt_id": claim.execution_attempt_id, "lease_epoch": claim.lease_epoch,
              "lease_owner": claim.lease_owner, "model_call_id": model_call_id, "phase": phase}
    result = "stale"

    def update(row):
        nonlocal result
        if not _claim_matches(claim, row):
            return row
        result = "recorded"
        record = dict(marker)
        if phase == "stop":
            record["reason"] = "gateway_shutdown" if shutdown and row.get("cancel_requested") is not True else "request_cancelled"
        elif phase == "timeout":
            record["reason"] = "provider_wall_deadline"
        if row.get(_MODEL_WAIT_CLOSEOUT_KEY) == record:
            return row
        if phase == "prepared" and row.get("cancel_requested") is True:
            result = "stale"
            return row
        if phase == "stop":
            message = ("Gateway 正在关闭，模型调用已停止接收结果，正在等待底层退出。"
                       if record["reason"] == "gateway_shutdown" else "模型调用已停止接收结果，正在等待底层退出。")
            return {**row, _MODEL_WAIT_CLOSEOUT_KEY: record, "status_phase": "closing", "status_message": message}
        if phase == "timeout":
            return {**row, _MODEL_WAIT_CLOSEOUT_KEY: record, "status_phase": "closing",
                    "status_message": "模型接口请求超时，正在等待底层调用退出。"}
        return {**row, _MODEL_WAIT_CLOSEOUT_KEY: record}

    paths = gateway_paths_from_root(claim.path.parent.parent.parent)
    try:
        with continuation_interrupt_scope(None), try_gateway_turn_transition(paths, claim.request_id, create=False) as acquired:
            if not acquired:
                source = read_json_snapshot(claim.path, context="gateway.model_wait.closeout_source")
                return "retry" if source.load_error or _claim_matches(claim, source.payload) else "stale"
            update_json_file_atomic(claim.path, update, require_existing=True, blocking=False)
    except FileNotFoundError:
        return "stale"
    except BlockingIOError:
        return "retry"
    return result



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
    recorded_failure: bool = False
    shutdown_requested: bool = False
    retry_at: float = 0.0
    timer: int | None = None
    running: str = ""
    enqueued: str = ""
    signalled: bool = False
    submit_failures: int = 0
    submit_retry_at: float = 0.0
    create_steps: object = None
    park_generation: int = 0
    notified_generation: int = 0
    wake_cleanup: object = None

    @property
    def key(self) -> tuple[str, str, int]:
        return self.claim.request_id, self.claim.execution_attempt_id, self.claim.lease_epoch

    def _record(self, phase: str) -> bool:
        status = _record_model_wait(self.claim, self.parked.model_call_id, phase, shutdown=self.shutdown_requested)
        if status == "retry":
            self.retry_at = time.monotonic() + _READ_RETRY_SECONDS
            return False
        if status == "stale":
            self.interrupt.cancel()
        return True

    def _release_physical_item(self) -> None:
        if isinstance(self.parked, ParkedFutureGroup) or self.parked.started:
            return
        if not self.interrupt.cancelled and not self._record("prepared"):
            return
        # 已取消的预备工作项在精确中断句柄下结算，不会发出模型请求。
        self.parked.start()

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
            elif not _claim_matches(self.claim, report.payload) or report.payload.get("cancel_requested") is True:
                self.interrupt.cancel()
        if not self.parked.started:
            if not may_start:
                return False
            self._release_physical_item()
            if not self.parked.started:
                return False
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
            self.parked = self.steps.send(outcome)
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


class GatewayRequestContinuations:
    """活跃请求共享进程期限堆，原执行池分别推进探针片和业务片。"""

    def __init__(self, executor, *, max_running=None, max_owner_running=None, ready_executor=None,
                 max_ready_running=1, subscribe_parked=None) -> None:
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
        self._probe_running = 0
        self._probe_owner_running: dict[str, int] = {}
        self._owner_running: dict[str, int] = {}
        self._body_by_owner: dict[str, _OwnerBodyQueue] = {}
        self._eligible: OrderedDict[str, None] = OrderedDict()
        self._gate = Condition()
        self._active: dict[tuple[str, str, int], _RequestContinuation] = {}
        self._ready: dict[str, OrderedDict[_RequestContinuation, None]] = {}
        self._ready_eligible: OrderedDict[str, None] = OrderedDict()
        self._deadlines: list[tuple[float, int]] = []
        self._timed: dict[int, _RequestContinuation] = {}
        self._sequence = itertools.count()
        self._observer = None
        self._drained: Future = Future()
        self._draining = False

    def submit(self, claim: GatewayClaim, create_steps, *, owner_key="") -> Future:
        continuation = _RequestContinuation(claim, None, owner_key, create_steps=create_steps)
        with self._gate:
            original = self._active.get(continuation.key)
            if original is not None:
                return original.result
            if self._draining:
                raise RuntimeError("Gateway 关闭中，未提交新的请求执行片")
            continuation.result.set_running_or_notify_cancel()
            self._active[continuation.key] = continuation
            if self._eligible or not self._has_body_slot() or not self._owner_eligible(owner_key):
                self._enqueue(continuation, "body")
                self._schedule_observer()
                return continuation.result
            self._reserve(continuation, "body")
        try:
            self._launch(continuation, "body")
        except BaseException as error:
            self._finish(continuation, error=error)
            raise
        return continuation.result

    def _launch(self, continuation, lane) -> None:
        dispatch_decided = Event()
        accepted = False

        def start_if_accepted() -> None:
            dispatch_decided.wait()
            if accepted:
                self._advance(continuation, lane)

        executor = self._ready_executor if lane == "probe" else self._executor
        try:
            executor.submit(start_if_accepted)
            accepted = True
        finally:
            # 扩容可能在排队后报错。没有成功提交回执就不进入业务片。
            dispatch_decided.set()

    def drain(self, *, cancel_active: bool = True) -> Future:
        """关闭新提交，正常停机继续等待原请求完成并收回物理责任。"""
        with self._gate:
            self._draining = True
            empty = not self._active
            continuations = tuple(self._active.values()) if cancel_active else ()
            for continuation in continuations:
                continuation.shutdown_requested = True
            self._schedule_observer()
        for continuation in continuations:
            continuation.interrupt.cancel()
            self._signal(continuation, continuation.notified_generation)
        if empty:
            self._finish_drain()
        return self._drained

    def _finish_drain(self) -> None:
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
        with self._gate:
            del self._active[continuation.key]
            self._release(continuation)
            self._clear_timer(continuation)
            drained = self._draining and not self._active
            self._schedule_observer()
        if error is None:
            continuation.result.set_result(value)
        else:
            continuation.result.set_exception(error)
        if drained:
            self._finish_drain()

    def _submit(self, continuation, lane) -> None:
        try:
            self._launch(continuation, lane)
        except BaseException as error:
            self._defer_failed_slice(continuation, error)

    def _defer_failed_slice(self, continuation, error) -> None:
        with self._gate:
            self._release(continuation)
            continuation.submit_failures += 1
            self._clear_timer(continuation)
            exhausted = continuation.submit_failures >= _RESUME_SUBMIT_RETRY_COUNT
            if not exhausted:
                deadline = time.monotonic() + _READ_RETRY_SECONDS * continuation.submit_failures
                continuation.submit_retry_at = deadline
                self._arm_timer(continuation, deadline)
            self._schedule_observer()
        if exhausted:
            # 保留可能仍持有物理调用的生成器，由原停机与进程退出证据接管。
            continuation.interrupt.cancel()
            _logger.error("gateway model continuation could not advance: request=%s error=%s",
                          continuation.claim.request_id, type(error).__name__)

    def _advance(self, continuation, lane) -> None:
        generation = continuation.park_generation
        runnable = completed = False
        try:
            if lane == "probe":
                runnable = continuation.context.run(continuation.probe)
                # 仅消费原物理调用的退出证明。输入探测计时器也能唤醒业务片，但仍排普通队列。
                completed = runnable and continuation.parked.exited()
            else:
                gateway_worker_busy(1)
                try:
                    continuation.context.run(continuation.advance)
                finally:
                    gateway_worker_busy(-1)
        except BaseException as error:
            if lane == "probe" or (continuation.parked is not None and not continuation.parked.exited()):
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
        with self._gate:
            self._release(continuation)
            continuation.submit_failures = 0
            continuation.submit_retry_at = 0.0
            self._clear_timer(continuation)
            deadline = continuation.retry_at or (parked.deadline if continuation.outcome is None else None)
            if deadline is not None:
                self._arm_timer(continuation, deadline)
            if runnable:
                self._enqueue(continuation, "body", completed=completed)
            elif continuation.signalled:
                self._enqueue_woken(continuation)
            self._schedule_observer()

    def _register_wake(self, continuation, parked) -> None:
        if continuation.wake_cleanup is not None:
            continuation.wake_cleanup()
            continuation.wake_cleanup = None
        generation = continuation.park_generation
        with self._gate:
            continuation.notified_generation = generation
            continuation.signalled = False

        def wake():
            self._signal(continuation, generation)

        parked.notify_when_ready(wake)
        if self._subscribe_parked is not None:
            continuation.wake_cleanup = self._subscribe_parked(continuation.claim, parked, wake)
        # 注册后再读取原领取与等待事实。只有探针车道会启动未发出的模型调用。
        wake()

    def _signal(self, continuation, generation) -> None:
        # Callback 可能来自中断登记锁，只登记已发布代次并唤醒独立消费者。
        with self._gate:
            if (self._active.get(continuation.key) is not continuation or not generation
                    or continuation.notified_generation != generation):
                return
            continuation.signalled = True
            self._enqueue_woken(continuation)
            self._gate.notify()

    def _enqueue_woken(self, continuation) -> None:
        if continuation.running or continuation.enqueued == "body":
            return
        # 物理 future 和 worker 的退出均已确认时，直接排原 owner 的有界优先队列。
        # 磁盘领取及取消仍由业务片在消费前复核。输入提示与模型启动仍走探针。
        if isinstance(continuation.parked, ParkedFutureGroup) and continuation.parked.exited():
            self._enqueue(continuation, "body", completed=True)
        else:
            self._enqueue(continuation, "probe")

    def _schedule_observer(self) -> None:
        if self._observer is None:
            if not self._ready_eligible and not self._eligible and not self._deadlines:
                return
            self._observer = Thread(target=contextvars.Context().run, args=(self._observe,),
                                    name="gw-ready-consumer", daemon=True)
            self._observer.start()
        self._gate.notify()

    def _has_body_slot(self) -> bool:
        return self._max_running is None or self._body_running < self._max_running

    def _owner_eligible(self, owner_key) -> bool:
        return self._max_owner_running is None or self._owner_running.get(owner_key, 0) < self._max_owner_running

    def _reserve(self, continuation, lane) -> None:
        continuation.enqueued = ""
        continuation.signalled = False
        continuation.running = lane
        if lane == "probe":
            self._probe_running += 1
            owner = continuation.owner_key
            self._probe_owner_running[owner] = self._probe_owner_running.get(owner, 0) + 1
            if not self._owner_probe_eligible(owner):
                self._ready_eligible.pop(owner, None)
        else:
            self._body_running += 1
            owner = continuation.owner_key
            self._owner_running[owner] = self._owner_running.get(owner, 0) + 1

    def _release(self, continuation) -> None:
        lane = continuation.running
        continuation.running = ""
        if lane == "probe":
            self._probe_running -= 1
            owner = continuation.owner_key
            remaining = self._probe_owner_running[owner] - 1
            if remaining:
                self._probe_owner_running[owner] = remaining
            else:
                del self._probe_owner_running[owner]
            if owner in self._ready and self._owner_probe_eligible(owner):
                self._ready_eligible.setdefault(owner, None)
        elif lane == "body":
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
        if (continuation.running or continuation.enqueued == lane
                or continuation.submit_failures >= _RESUME_SUBMIT_RETRY_COUNT
                or time.monotonic() < continuation.submit_retry_at):
            return
        owner = continuation.owner_key
        if lane == "probe":
            if continuation.enqueued == "body":
                pending = self._body_by_owner[owner]
                pending.waiting.pop(continuation, None)
                pending.completed.pop(continuation, None)
                if not pending:
                    del self._body_by_owner[owner]
                    self._eligible.pop(owner, None)
            self._ready.setdefault(owner, OrderedDict())[continuation] = None
            if self._owner_probe_eligible(owner):
                self._ready_eligible.setdefault(owner, None)
        else:
            if continuation.enqueued == "probe":
                ready = self._ready[owner]
                del ready[continuation]
                if not ready:
                    del self._ready[owner]
                    self._ready_eligible.pop(owner, None)
            pending = self._body_by_owner.get(owner)
            if pending is None:
                pending = self._body_by_owner[owner] = _OwnerBodyQueue()
            queue = pending.completed if completed else pending.waiting
            queue[continuation] = None
            if self._owner_eligible(owner):
                self._eligible.setdefault(owner, None)
        continuation.enqueued = lane

    def _owner_probe_eligible(self, owner) -> bool:
        return self._probe_owner_running.get(owner, 0) < max(1, self._max_ready_running - 1)

    def _pick(self):
        if self._ready_eligible and self._probe_running < self._max_ready_running:
            owner, _ = self._ready_eligible.popitem(last=False)
            pending = self._ready[owner]
            continuation, _ = pending.popitem(last=False)
            if pending:
                self._ready_eligible[owner] = None
            else:
                del self._ready[owner]
            return continuation, "probe"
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

    def _observe(self) -> None:
        while True:
            with self._gate:
                if not self._active:
                    self._observer = None
                    return
                delay = self._timer_delay()
                ready = self._pick()
                if ready is None:
                    self._gate.wait(delay)
                    continue
                continuation, lane = ready
                self._reserve(continuation, lane)
            self._submit(continuation, lane)
