"""进程内可丢失的时间提示；回调只有 Event.set，执行权仍在原事务。"""
from __future__ import annotations

import heapq
import math
import os
import threading
import time
from contextvars import Context

from ..concurrency.daemon_executor import RUNTIME_DEADLINES, DeferredCall

# 墙钟与单调时钟的偏移跨过此不变量边界时，重算全部活跃闹钟。
TIMER_WALL_CLOCK_JUMP_SECONDS = 1.0


class TimerService:
    """原墙钟提示与其他单调期限共用调度器；只发布内存事件。"""

    def __init__(self, *, resample_seconds: float):
        if not math.isfinite(resample_seconds) or resample_seconds <= 0:
            raise ValueError("resample_seconds must be positive and finite")
        self.resample_seconds = float(resample_seconds)
        self._pid = os.getpid()
        self._condition = threading.Condition()
        self._heap = []
        self._live = {}
        self._firing = {}
        self._events = {}
        self._generation = 0
        self._offset = time.time() - time.monotonic()
        self._sample_at = time.monotonic() + self.resample_seconds
        self._last_drift = 0.0
        self._stopping = False
        self._call = None
        self._call_at = None
        self._running = False
        self._dispatching = None
        self._callback_failures = 0

    def _local_process(self) -> None:
        if self._pid != os.getpid():
            self.__init__(resample_seconds=self.resample_seconds)

    def schedule(self, key, due_wall: float | None) -> int:
        self._local_process()
        if due_wall is not None and not math.isfinite(due_wall):
            raise ValueError("deadline must be finite or None")
        with self._condition:
            # 全局序号也严格递增于每个key，不必永久保存已取消key的墓碑。
            self._generation += 1
            generation = self._generation
            self._firing.pop(key, None)
            if due_wall is None:
                self._live.pop(key, None)
            else:
                wall = float(due_wall)
                self._live[key] = (wall, generation)
                heapq.heappush(self._heap, (wall - self._offset, generation, generation, key))
            self._compact_locked()
            self._arm_locked()
            return generation

    def cancel(self, key) -> int:
        return self.schedule(key, None)

    def bind(self, kind: str, wake_event: threading.Event) -> None:
        self._local_process()
        with self._condition:
            self._events[kind] = wake_event

    def start(self) -> None:
        self._local_process()
        with self._condition:
            if self._running:
                return
            self._stopping = False
            self._running = True
            self._arm_locked()

    def stop(self, timeout: float | None = None) -> None:
        self._local_process()
        with self._condition:
            self._stopping = True
            self._firing.clear()
            self._running = False
            if self._call is not None:
                self._call.cancel()
                self._call = self._call_at = None
            if self._dispatching is not threading.current_thread():
                self._condition.wait_for(lambda: self._dispatching is None, timeout=timeout)

    def snapshot(self) -> dict:
        self._local_process()
        with self._condition:
            return {
                "live_keys": len(self._live), "heap_entries": len(self._heap),
                "stale_entries": len(self._heap) - len(self._live),
                "last_drift": self._last_drift, "generation": self._generation,
                "callback_failures": self._callback_failures,
                "running": self._running,
            }

    def _compact_locked(self) -> None:
        if len(self._heap) > 2 * len(self._live):
            self._heap = [(wall - self._offset, generation, generation, key)
                          for key, (wall, generation) in self._live.items()]
            heapq.heapify(self._heap)

    def _resample_locked(self, now: float) -> None:
        if now < self._sample_at:
            return
        offset = time.time() - now
        drift = offset - self._offset
        self._sample_at = now + self.resample_seconds
        if abs(drift) > TIMER_WALL_CLOCK_JUMP_SECONDS:
            self._last_drift = drift
            self._offset = offset
            self._heap = [(wall - offset, generation, generation, key)
                          for key, (wall, generation) in self._live.items()]
            heapq.heapify(self._heap)

    def _take_due_locked(self, now: float, *, limit=None) -> list:
        ready = []
        while self._heap and self._heap[0][0] <= now and (limit is None or len(ready) < limit):
            _due, generation, _seq, key = heapq.heappop(self._heap)
            live = self._live.get(key)
            if live is None or live[1] != generation:
                continue
            del self._live[key]
            self._firing[key] = generation
            ready.append((key, generation))
        self._compact_locked()
        return ready

    def _dispatch(self, ready: list) -> None:
        for key, generation in ready:
            with self._condition:
                if self._stopping or self._firing.get(key) != generation:
                    continue
                del self._firing[key]
                event = self._events.get(key[1])
            # 锁外只发提示；即使消费者已先重排，提示也不能消费旧行。
            if event is not None:
                try:
                    event.set()
                except Exception:
                    with self._condition:
                        self._callback_failures += 1

    def _arm_locked(self) -> None:
        if not self._running:
            return
        due = min(self._sample_at, self._heap[0][0]) if self._heap else self._sample_at
        if self._call is not None and self._call_at <= due:
            return
        if self._call is not None:
            self._call.cancel()
        call = Context().run(DeferredCall, lambda: self._wake(call))
        self._call, self._call_at = call, due
        RUNTIME_DEADLINES.start(call, max(0.0, due - time.monotonic()))

    def _wake(self, call) -> None:
        with self._condition:
            if self._call is not call or not self._running:
                return
            self._call = self._call_at = None
            now = time.monotonic()
            self._resample_locked(now)
            ready = self._take_due_locked(now, limit=64)
            self._dispatching = threading.current_thread()
            self._arm_locked()
        try:
            self._dispatch(ready)
        finally:
            with self._condition:
                self._dispatching = None
                self._condition.notify_all()
