"""按租户与原计费窗口预扣、结算预算。"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from agent_py_agent.agent.llm_scale.rate_limiter import _now_ms


@dataclass
class _WindowState:
    spent: float
    window_start_ms: int


class _WindowBudget:
    def __init__(
        self, limit: float, window_seconds: float, *, clock: Callable[[], int] | None,
        max_tenants: int, unlimited: bool = False,
    ) -> None:
        self._limit = limit
        self._window_ms = max(1, int(window_seconds * 1000))
        self._clock = clock or _now_ms
        self._max_tenants = max(1, int(max_tenants))
        self._states: dict[str, _WindowState] = {}
        self._expiry: OrderedDict[str, int] = OrderedDict()
        self._pins: dict[str, int] = {}
        self._lock = threading.RLock()
        self._unlimited = unlimited

    def _current(self, tenant: str, now: int) -> _WindowState | None:
        state = self._states.get(tenant)
        if state is not None and now - state.window_start_ms < self._window_ms:
            return state
        return None

    def _reserve(self, tenant: str, amount: float) -> tuple[str, int | None]:
        with self._lock:
            now = self._clock()
            if self._unlimited:
                return "ok", None
            if amount > self._limit:
                return "budget_exceeded", None
            for _ in range(16):
                if not self._expiry or next(iter(self._expiry.values())) > now:
                    break
                expired, _ = self._expiry.popitem(last=False)
                if expired not in self._pins:
                    self._states.pop(expired)
            state = self._current(tenant, now)
            if state is None:
                if tenant not in self._states and len(self._states) >= self._max_tenants:
                    return "budget_tenant_capacity", None
                state = _WindowState(0, now)
                self._states[tenant] = state
                self._expiry[tenant] = now + self._window_ms
                self._expiry.move_to_end(tenant)
            if state.spent + amount > self._limit:
                return "budget_exceeded", None
            state.spent += amount
            return "ok", state.window_start_ms

    def _pin(self, tenant: str, window: int | None) -> None:
        if window is None:
            return
        with self._lock:
            self._pins[tenant] = self._pins.get(tenant, 0) + 1

    def _unpin(self, tenant: str, window: int | None) -> None:
        if window is None:
            return
        with self._lock:
            remaining = self._pins[tenant] - 1
            if remaining:
                self._pins[tenant] = remaining
                return
            del self._pins[tenant]
            if self._current(tenant, self._clock()) is None:
                self._states.pop(tenant, None)
                self._expiry.pop(tenant, None)

    def _adjust(self, tenant: str, window: int | None, delta: float) -> None:
        if window is None:
            return
        with self._lock:
            state = self._current(tenant, self._clock())
            if state is not None and state.window_start_ms == window:
                state.spent = max(0, state.spent + delta)

    def try_charge(self, tenant: str, amount: float) -> bool:
        return self._reserve(tenant, amount)[0] == "ok"

    def settle(self, tenant: str, estimated: float, actual: float) -> None:
        """旧入口仅用于同步窗口；跨窗或重放由预留句柄结算。"""
        with self._lock:
            state = self._current(tenant, self._clock())
            if state is not None:
                self._adjust(tenant, state.window_start_ms, actual - estimated)

    def spent(self, tenant: str) -> float:
        with self._lock:
            state = self._current(tenant, self._clock())
            return state.spent if state is not None else 0

    def remaining(self, tenant: str) -> float:
        return float("inf") if self._unlimited else max(0, self._limit - self.spent(tenant))

    def retry_after(self, tenant: str, amount: float) -> float | None:
        if amount > self._limit:
            return None
        with self._lock:
            now = self._clock()
            state = self._current(tenant, now)
            return 1.0 if state is None else max(0.001, (state.window_start_ms + self._window_ms - now) / 1000)


class TokenBudget(_WindowBudget):
    def __init__(
        self, limit_tokens: int, window_seconds: float, *, clock: Callable[[], int] | None = None,
        max_tenants: int = 50_000,
    ) -> None:
        super().__init__(int(limit_tokens), window_seconds, clock=clock, max_tenants=max_tenants)

    def try_charge(self, tenant: str, tokens: int) -> bool:
        return super().try_charge(tenant, tokens)

    def spent(self, tenant: str) -> int:
        return int(super().spent(tenant))

    def remaining(self, tenant: str) -> int:
        return int(super().remaining(tenant))
