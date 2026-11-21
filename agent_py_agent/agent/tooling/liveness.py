"""为真实等待发布有界展示心跳，执行权和取消仍由原宿主管理。"""
from __future__ import annotations

import heapq
import itertools
import math
import sys
import threading
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass, field
from time import monotonic

from ..common.cancellation import CancellationToken
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

_DISPLAY_JOIN_SECONDS = 0.1
_DISPLAY_WORKERS = 4
_DISPLAY_IDLE_SECONDS = 1.0


class _ActivityDeadlines:
    """单调到期堆只派发。展示 I/O 在独立有限工位执行，空闲工位可回收。"""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self._sequence = itertools.count()
        self._pending: dict[int, ActivityHeartbeat] = {}
        self._heap: list[tuple[float, int]] = []
        self._thread: threading.Thread | None = None
        self._workers: DurableDaemonThreadPoolExecutor | None = None
        self._active = 0
        self._idle_since = 0.0

    def schedule(self, beat: ActivityHeartbeat, deadline: float) -> None:
        """调用方持有 condition。堆仅含时间和序号，撤销立即释放观察对象。"""
        if self._thread is None:
            kwargs = {"context": Context()} if hasattr(sys.flags, "thread_inherit_context") else {}
            thread = threading.Thread(target=self._run, name="execution-liveness-deadline", daemon=True, **kwargs)
            thread.start()
            self._thread = thread
        sequence = next(self._sequence)
        beat._sequence = sequence
        self._pending[sequence] = beat
        heapq.heappush(self._heap, (deadline, sequence))
        self.condition.notify()

    def discard(self, beat: ActivityHeartbeat) -> None:
        """调用方持有 condition。惰性删除只保留在役规模内的空条目。"""
        self._pending.pop(beat._sequence, None)
        if len(self._heap) > 2 * len(self._pending):
            self._heap = [entry for entry in self._heap if entry[1] in self._pending]
            heapq.heapify(self._heap)
        self.condition.notify()

    def _run(self) -> None:
        with self.condition:
            while True:
                while self._heap and self._heap[0][1] not in self._pending:
                    heapq.heappop(self._heap)
                now = monotonic()
                idle_deadline = self._idle_since + _DISPLAY_IDLE_SECONDS
                if self._workers is not None and not self._active and now >= idle_deadline:
                    self._workers.shutdown(wait=False)
                    self._workers = None
                if not self._pending and not self._active and self._workers is None:
                    self._thread = None
                    return
                wait = None
                if self._heap and self._active < _DISPLAY_WORKERS:
                    deadline, sequence = self._heap[0]
                    if deadline <= now:
                        heapq.heappop(self._heap)
                        self._dispatch(self._pending.pop(sequence))
                        continue
                    wait = deadline - now
                if self._workers is not None and not self._active:
                    worker_wait = idle_deadline - now
                    wait = worker_wait if wait is None else min(wait, worker_wait)
                self.condition.wait(min(wait, threading.TIMEOUT_MAX) if wait is not None else None)

    def _dispatch(self, beat: ActivityHeartbeat) -> None:
        """仅有工位时提交。执行器异常由展示层收口。"""
        if self._workers is None:
            self._workers = DurableDaemonThreadPoolExecutor(
                max_workers=_DISPLAY_WORKERS, thread_name_prefix="execution-liveness-sink"
            )
            self._idle_since = monotonic()
        beat._idle.clear()
        self._active += 1
        accepted = False

        def pulse() -> None:
            # 线程创建失败时，Executor 可能已经把工作放入队列。
            with self.condition:
                if not accepted:
                    return
                beat._worker = threading.current_thread()
            beat._pulse()

        try:
            self._workers.submit(pulse)
        except RuntimeError:
            self._active -= 1
            beat._idle.set()
        else:
            accepted = True

    def complete(self, beat: ActivityHeartbeat, *, repeat: bool) -> None:
        with self.condition:
            beat._worker = None
            beat._idle.set()
            self._active -= 1
            if not self._active:
                self._idle_since = monotonic()
            if repeat and not beat._stopped.is_set():
                self.schedule(beat, monotonic() + beat.interval_seconds)
            self.condition.notify()


_DEADLINES = _ActivityDeadlines()


@dataclass
class ActivityHeartbeat:
    event_fields: dict[str, object]
    sink: Callable[[dict[str, object]], None] | None = None
    interval_seconds: float = 120.0
    cancellation_token: CancellationToken | None = None
    guarded_sink: Callable[..., None] | None = None
    _stopped: threading.Event = field(default_factory=threading.Event, init=False)
    _idle: threading.Event = field(default_factory=threading.Event, init=False)
    _started: bool = field(default=False, init=False)
    _started_at: float = field(default=0.0, init=False)
    _sequence: int = field(default=-1, init=False)
    _failures: int = field(default=0, init=False)
    _worker: threading.Thread | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.event_fields = dict(self.event_fields)
        self._idle.set()

    def start(self) -> None:
        if (not (callable(self.sink) or callable(self.guarded_sink))
                or not math.isfinite(self.interval_seconds) or self.interval_seconds <= 0
                or not self.is_current()):
            return
        with _DEADLINES.condition:
            if self._started or self._stopped.is_set():
                return
            self._started_at = monotonic()
            try:
                _DEADLINES.schedule(self, self._started_at + self.interval_seconds)
            except RuntimeError:
                return  # 展示调度不可用时，真实执行继续。
            self._started = True

    def stop(self) -> None:
        """立即撤销新发布资格，正在执行的外部回调自行结束。"""
        self._stopped.set()
        with _DEADLINES.condition:
            _DEADLINES.discard(self)

    def is_current(self) -> bool:
        return not self._stopped.is_set() and not (self.cancellation_token is not None and self.cancellation_token.cancelled)

    def close(self) -> bool:
        """短时等待在途回调，False 表示仍有在途展示工作。"""
        self.stop()
        if self._worker is threading.current_thread():
            return False
        return self._idle.wait(_DISPLAY_JOIN_SECONDS)

    def _pulse(self) -> None:
        repeat = False
        try:
            if not self.is_current():
                return
            event = {**self.event_fields,
                     "elapsed_seconds": round(max(0.0, monotonic() - self._started_at), 3)}
            try:
                if self.guarded_sink is not None:
                    self.guarded_sink(event, still_current=self.is_current)
                else:
                    self.sink(event)
                self._failures = 0
            except Exception:  # noqa: BLE001 - 展示故障不得改变真实工具结果
                self._failures += 1
            repeat = self._failures < 3
        finally:
            _DEADLINES.complete(self, repeat=repeat)
