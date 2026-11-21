"""在模型等待期间保存原 Gateway 请求执行权，执行池只运行可推进的片段。"""

from __future__ import annotations

import contextvars
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import Condition, Thread

from ..concurrency.interrupt import (
    InterruptHandle,
    close_continuation_interrupt,
    continuation_interrupt_scope,
)
from ..io.sqlite_scope import sqlite_connection_scope
from .io import read_json_snapshot
from .queue_service import GatewayClaim

_MODEL_READY_POLL_SECONDS = 0.02


@dataclass(eq=False)
class _RequestContinuation:
    claim: GatewayClaim
    steps: object
    result: Future = field(default_factory=Future)
    context: contextvars.Context = field(default_factory=contextvars.copy_context)
    interrupt: InterruptHandle = field(default_factory=InterruptHandle)
    parked: object = None
    outcome: object = None
    retry_at: float = 0.0

    def ready(self) -> bool:
        if time.monotonic() < self.retry_at:
            return False
        if self.outcome is not None:
            return self.parked.exited() or (self.interrupt.cancelled and self.outcome.exc is None)
        return self.parked.ready()

    def advance(self) -> None:
        with continuation_interrupt_scope(self.interrupt), sqlite_connection_scope(True):
            if self.parked is not None:
                if not self.interrupt.cancelled:
                    report = read_json_snapshot(self.claim.path, context="gateway.model_continuation")
                    if report.load_error:
                        # 观察失败期间只处理已到期或同一命名控制，不采纳业务响应。
                        if self.outcome is None:
                            self.outcome = self.parked.try_failure()
                        if self.outcome is None or self.outcome.exc is None:
                            self.retry_at = time.monotonic() + _MODEL_READY_POLL_SECONDS
                            return
                    else:
                        row = report.payload
                        if (row.get("id") != self.claim.request_id
                                or row.get("execution_attempt_id") != self.claim.execution_attempt_id
                                or row.get("lease_epoch") != self.claim.lease_epoch
                                or row.get("lease_owner") != self.claim.lease_owner
                                or row.get("cancel_requested") is True):
                            self.interrupt.cancel()
                if self.interrupt.cancelled:
                    cancelled = self.parked.try_failure()
                    if cancelled is not None:
                        self.outcome = cancelled
                if self.outcome is None:
                    self.outcome = self.parked.try_result()
                if self.outcome is None or not self.parked.exited():
                    return
            outcome, self.outcome = self.outcome, None
            self.parked = self.steps.send(outcome)

    def close(self) -> None:
        try:
            self.context.run(self.steps.close)
        finally:
            close_continuation_interrupt(self.interrupt)


class GatewayRequestContinuations:
    """只登记活跃请求。共享观察线程等待模型，业务片仍由原 Gateway 执行池推进。"""

    def __init__(self, executor) -> None:
        self._executor = executor
        self._gate = Condition()
        self._active: set[_RequestContinuation] = set()
        self._parked: set[_RequestContinuation] = set()
        self._observer: Thread | None = None
        self._drained: Future = Future()
        self._draining = False

    def submit(self, claim: GatewayClaim, create_steps) -> Future:
        continuation = _RequestContinuation(claim, create_steps())
        with self._gate:
            if self._draining:
                raise RuntimeError("Gateway 关闭中，未提交新的请求执行片")
            self._active.add(continuation)
        self._submit(continuation)
        return continuation.result

    def drain(self) -> Future:
        with self._gate:
            self._draining = True
            continuations = tuple(self._active)
            empty = not continuations
            self._gate.notify()
        for continuation in continuations:
            continuation.interrupt.cancel()
        if empty:
            self._finish_drain()
        return self._drained

    def _finish_drain(self) -> None:
        from concurrent.futures import InvalidStateError

        try:
            self._drained.set_result(None)
        except InvalidStateError:
            pass

    def _finish(self, continuation, *, value=None, error=None) -> None:
        try:
            continuation.close()
        except BaseException as close_error:
            if error is None:
                error = close_error
        with self._gate:
            self._active.remove(continuation)
            drained = self._draining and not self._active
            self._gate.notify()
        if error is None:
            continuation.result.set_result(value)
        else:
            continuation.result.set_exception(error)
        if drained:
            self._finish_drain()

    def _submit(self, continuation) -> None:
        try:
            self._executor.submit(self._advance, continuation)
        except BaseException as error:
            self._finish(continuation, error=error)

    def _advance(self, continuation) -> None:
        try:
            continuation.context.run(continuation.advance)
        except StopIteration as stop:
            self._finish(continuation, value=stop.value)
            return
        except BaseException as error:
            self._finish(continuation, error=error)
            return
        with self._gate:
            self._parked.add(continuation)
            if self._observer is None:
                self._observer = Thread(
                    target=contextvars.Context().run, args=(self._observe,), name="gateway-model-ready", daemon=True,
                )
                self._observer.start()
            self._gate.notify()

    def _observe(self) -> None:
        while True:
            with self._gate:
                if not self._active:
                    self._observer = None
                    return
                ready = tuple(item for item in self._parked if item.ready())
                self._parked.difference_update(ready)
                if not ready:
                    self._gate.wait(_MODEL_READY_POLL_SECONDS)
            for continuation in ready:
                self._submit(continuation)
