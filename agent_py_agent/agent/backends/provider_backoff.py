"""在实际传输门共享供应商退避，并保存可跨重排的失败时间和截止。"""
from __future__ import annotations

import builtins
import hashlib
import hmac
import json
import math
import random
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .errors import ProviderTransientError

# 同一供应商档案首次瞬态失败后，以此秒数为指数退避的起点并加入抖动。
PROVIDER_SHARED_BACKOFF_BASE_SECONDS = 2.0
# 本地计算的退避窗口上限（秒）；服务端给出的更长重试间隔仍优先。
PROVIDER_SHARED_BACKOFF_MAX_SECONDS = 120.0
# 已有半开探针时，其他请求最早在此秒数后复查许可。
PROVIDER_HALF_OPEN_POLL_SECONDS = 0.5
# 一个进程可同时跟踪的供应商档案数；已占用的探针不会为新档案让位。
PROVIDER_BACKOFF_MAX_KEYS_COUNT = 256
# 支持持久重排的请求在执行槽内等待退避的秒数上限。
PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS = 30.0
PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED = "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
# 限制连续探测失败时退避计算使用的指数，避免持续故障生成无界大整数。
_BACKOFF_EXPONENT_MAX_COUNT = 16
_KEY_SECRET = secrets.token_bytes(32)


class _CircuitChange:
    """每代仅保留仍在等待的订阅者，取消或到期后立即移除。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[Future[None]] = set()
        self._changed = False

    @contextmanager
    def subscribe(self) -> Iterator[Future[None]]:
        waiter: Future[None] = Future()
        with self._lock:
            if self._changed:
                waiter.set_result(None)
            else:
                self._subscribers.add(waiter)
        try:
            yield waiter
        finally:
            with self._lock:
                self._subscribers.discard(waiter)
            waiter.cancel()

    def notify(self) -> None:
        with self._lock:
            self._changed = True
            subscribers, self._subscribers = self._subscribers, set()
        for waiter in subscribers:
            if waiter.set_running_or_notify_cancel():
                waiter.set_result(None)


@dataclass
class _Circuit:
    generation: int = 0
    active: int = 0
    failures: int = 0
    open_until: float = 0.0
    probing: bool = False
    recovered_until: float = 0.0
    changed: _CircuitChange = field(default_factory=_CircuitChange)
    # 半开探针在首个事件提前放行时暂存的失败连击数：该探针随后仍失败时从这一级继续加倍，整条成功才清零。
    streak: int = 0
    # 半开窗口到期后已认领待探针的唯一请求 ID 及安全租期（单调钟）：填补认领到进入 reserve() 之间的上下文装配空窗。
    dispatch_probe_id: str = ""
    dispatch_probe_until: float = 0.0


@dataclass(frozen=True)
class _Attempt:
    key: str
    circuit: _Circuit
    generation: int
    probe: bool
    # 由半开探针在首个事件后转成的普通票据；它整条成功时清掉线路暂存的失败连击数。
    confirmed: bool = False


class ProviderBackoff:
    """共享窗口内不发请求，半开探针真正归还后才允许下一次探测。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, jitter: Callable[[], float] = random.random):
        self._clock = clock
        self._jitter = jitter
        self._lock = threading.Lock()
        self._circuits: OrderedDict[str, _Circuit] = OrderedDict()
        self._recovery_wakers: tuple[Callable[[], None], ...] = ()

    # 函数用途: 登记一个无阻塞唤醒钩子，在线路恢复或半开探针结束时立即通知派发器，返回可重复调用的注销函数。
    def register_recovery_waker(self, waker: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._recovery_wakers = (*self._recovery_wakers, waker)

        def unregister() -> None:
            with self._lock:
                self._recovery_wakers = tuple(item for item in self._recovery_wakers if item is not waker)

        return unregister

    @staticmethod
    def _notify_wakers(wakers: tuple[Callable[[], None], ...]) -> None:
        for waker in wakers:
            try:
                waker()
            except Exception:
                pass

    def acquire(self, key: str, *, resumed: bool = False) -> tuple[_Attempt | None, float]:
        permit, wait, change = self.reserve(key, resumed=resumed)
        return permit, wait or (PROVIDER_HALF_OPEN_POLL_SECONDS if change is not None else 0.0)

    def reserve(self, key: str, *, resumed: bool = False) -> tuple[_Attempt | None, float, _CircuitChange | None]:
        if not key:
            return None, 0.0, None
        with self._lock:
            now = self._clock()
            circuit = self._circuits.get(key)
            if circuit is None:
                if len(self._circuits) >= PROVIDER_BACKOFF_MAX_KEYS_COUNT:
                    evict = next((k for k, row in self._circuits.items()
                                  if not row.active and (
                                      not row.failures or now >= row.open_until + PROVIDER_SHARED_BACKOFF_MAX_SECONDS
                                  )), None)
                    if evict is None:
                        return None, PROVIDER_HALF_OPEN_POLL_SECONDS, None
                    del self._circuits[evict]
                circuit = self._circuits[key] = _Circuit()
            self._circuits.move_to_end(key)
            if resumed and not circuit.failures and not circuit.active and now >= circuit.recovered_until:
                # 重启会丢失进程表。已到期的持久重排只先给一次探针，观察结果后再展开。
                circuit.failures = 1
            if circuit.open_until > now:
                return None, circuit.open_until - now, circuit.changed
            if circuit.probing:
                return None, 0.0, circuit.changed
            probe = bool(circuit.failures)
            circuit.probing = probe
            if probe:
                circuit.dispatch_probe_id = ""
                circuit.dispatch_probe_until = 0.0
            circuit.active += 1
            return _Attempt(key, circuit, circuit.generation, probe), 0.0, None

    # LLM: 只读窥视：不预留许可、不推进探针或代次；key 为空时取全部线路中最长的剩余关闭窗口（保守，最长受
    #   PROVIDER_SHARED_BACKOFF_MAX_SECONDS 约束）。供后台重派判断共享退避期是否已过，不替代真实请求前的 reserve。
    # 函数用途: 返回共享供应商退避窗口还要多少秒才放行。
    def open_seconds(self, key: str = "") -> float:
        with self._lock:
            now = self._clock()
            rows = [self._circuits.get(key)] if key else list(self._circuits.values())
            return max([0.0, *(row.open_until - now for row in rows if row is not None)])

    # LLM: S1-6（V2-W8）：只读计数关闭窗口尚未到期的线路；同 open_seconds，不预留许可、不推进探针或代次。
    #   后台重派仍按全部线路取最长窗口；这个计数只让日志看出几条线路在退避，不把单一账户的窗口读成整机过载。
    # 函数用途: 返回当前仍处于关闭窗口的线路个数。
    def open_route_count(self) -> int:
        with self._lock:
            now = self._clock()
            return sum(1 for row in self._circuits.values() if row.open_until > now)

    # 函数用途: 返回指定线路当前的退避代次（未登记为 0），不改变任何状态。
    def route_generation(self, key: str) -> int:
        if not key:
            return 0
        with self._lock:
            row = self._circuits.get(key)
            return row.generation if row is not None else 0

    # 函数用途: 只读查询指定线路的实时退避状态 (open_until_wall, probing_or_claimed, has_failures, generation, recovered_active)。
    def route_state(self, key: str, *, wall_now: float | None = None) -> tuple[float, bool, bool, int, bool]:
        if not key:
            return 0.0, False, False, 0, False
        with self._lock:
            row = self._circuits.get(key)
            if row is None:
                return 0.0, False, False, 0, False
            mono = self._clock()
            wall = time.time() if wall_now is None else float(wall_now)
            return self._row_state_locked(row, mono, wall)

    # 函数用途: 只读返回当前存在退避或半开探针的全部线路状态映射；健康空闲时直接返回空字典。
    def active_route_states(self, *, wall_now: float | None = None) -> dict[str, tuple[float, bool, bool, int, bool]]:
        with self._lock:
            if not self._circuits:
                return {}
            mono = self._clock()
            wall = time.time() if wall_now is None else float(wall_now)
            states: dict[str, tuple[float, bool, bool, int, bool]] = {}
            for key, row in self._circuits.items():
                state = self._row_state_locked(row, mono, wall)
                if state[0] > wall or state[1] or state[2] or state[4]:
                    states[key] = state
            return states

    @staticmethod
    def _row_state_locked(row: _Circuit, mono: float, wall: float) -> tuple[float, bool, bool, int, bool]:
        if row.dispatch_probe_id and mono >= row.dispatch_probe_until:
            row.dispatch_probe_id = ""
            row.dispatch_probe_until = 0.0
        open_remaining = max(0.0, row.open_until - mono)
        open_until_wall = (wall + open_remaining) if open_remaining > 0.0 else 0.0
        probing_or_claimed = bool(row.probing or (row.dispatch_probe_id and mono < row.dispatch_probe_until))
        has_failures = bool(row.failures)
        recovered_active = not row.failures and not row.probing and mono < row.recovered_until
        return open_until_wall, probing_or_claimed, has_failures, row.generation, recovered_active

    # 函数用途: 在认领待派发请求前原子核对并占位单条半开探针配额，防止多条退避请求在上下文装配空窗内被重复认领。
    def try_claim_dispatch_probe(self, key: str, request_id: str) -> bool:
        if not key:
            return True
        with self._lock:
            row = self._circuits.get(key)
            if row is None:
                return True
            mono = self._clock()
            if row.open_until > mono:
                return False
            if not row.failures:
                return True
            if row.probing:
                return False
            if row.dispatch_probe_id and mono < row.dispatch_probe_until and row.dispatch_probe_id != request_id:
                return False
            row.dispatch_probe_id = request_id
            row.dispatch_probe_until = mono + PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS
            return True

    # 函数用途: 归还某请求持有的半开派发探针占位，并在允许时唤醒派发器继续选择后继探针。
    def release_dispatch_probe(self, request_id: str, *, key: str = "", wake: bool = True) -> bool:
        if not request_id:
            return False
        released = False
        wakers: tuple[Callable[[], None], ...] = ()
        with self._lock:
            rows = (self._circuits.get(key),) if key else tuple(self._circuits.values())
            for row in rows:
                if row is not None and row.dispatch_probe_id == request_id:
                    row.dispatch_probe_id = ""
                    row.dispatch_probe_until = 0.0
                    released = True
            if released and wake:
                wakers = self._recovery_wakers
        if wakers:
            self._notify_wakers(wakers)
        return released

    def finish(self, permit: _Attempt | None, *, outcome: str, minimum_delay: float = 0.0) -> float:
        if permit is None:
            return 0.0
        changed = None
        wakers: tuple[Callable[[], None], ...] = ()
        with self._lock:
            row = permit.circuit
            row.active -= 1
            now = self._clock()
            if row.generation == permit.generation:
                if permit.probe or outcome == "failed":
                    changed, row.changed = row.changed, _CircuitChange()
                if permit.probe:
                    row.probing = False
                if outcome == "failed":
                    # 首个事件放行后又失败（只发一段就断流的线路）：从暂存的连击数继续加倍，不因提前放行而回到首级窗口。
                    row.failures = min(max(row.failures, row.streak) + 1, _BACKOFF_EXPONENT_MAX_COUNT + 1)
                    row.streak = 0
                    row.generation += 1
                    row.dispatch_probe_id = ""
                    row.dispatch_probe_until = 0.0
                    window = PROVIDER_SHARED_BACKOFF_BASE_SECONDS * 2 ** (row.failures - 1)
                    jitter = 0.5 + self._jitter()
                    row.open_until = now + max(min(window * jitter, PROVIDER_SHARED_BACKOFF_MAX_SECONDS),
                                               minimum_delay)
                elif outcome == "success" and permit.probe:
                    row.failures, row.open_until = 0, 0.0
                    row.dispatch_probe_id = ""
                    row.dispatch_probe_until = 0.0
                    row.recovered_until = now + PROVIDER_SHARED_BACKOFF_MAX_SECONDS
                    row.generation += 1
                    wakers = self._recovery_wakers
                elif outcome == "success":
                    # 本代次任一请求完整成功都证明线路已能完整交付：清掉确认探针暂存的连击数。只认整条成功的
                    #   确认票据会让被放弃（/stop、非瞬时错误）的确认探针把连击数永久留在常驻线路上。
                    row.streak = 0
                elif permit.probe:
                    # 探针被放弃/取消且未触发新失败：立即释放半开席位唤醒后继。
                    wakers = self._recovery_wakers
            if not row.active and not row.failures and now >= row.recovered_until:
                self._circuits.pop(permit.key, None)
            wait = max(0.0, row.open_until - now)
        if changed is not None:
            changed.notify()
        if wakers:
            self._notify_wakers(wakers)
        return wait

    # LLM: 半开探针收到首个有效流事件即证明线路已恢复：立即关闭熔断、唤醒排队者，探针余下的生成按普通调用继续
    #   （换成本代次的非探针票据，之后真失败照常计入熔断）。不等整条生成结束——2026-11-27 60 路压测的长生成形态下
    #   （max_tokens 50k、最长 32 分钟）一个探针能把同端点所有新调用拦住整段生成时长。失败连击数暂存在线路上：
    #   这条生成随后仍失败（只发一段就断流）时退避从原级继续加倍，整条成功才清零。代次已变（期间别的票据结算过）
    #   或不是探针时原样返回，不改任何状态。
    # 函数用途: 把已收到首个事件的半开探针转成普通票据并放行同线路的其它调用。
    def confirm_probe(self, permit: _Attempt | None) -> _Attempt | None:
        if permit is None or not permit.probe:
            return permit
        with self._lock:
            row = permit.circuit
            if row.generation != permit.generation or not row.probing:
                return permit
            changed, row.changed = row.changed, _CircuitChange()
            row.probing = False
            row.dispatch_probe_id = ""
            row.dispatch_probe_until = 0.0
            row.streak = max(row.streak, row.failures)
            row.failures, row.open_until = 0, 0.0
            row.recovered_until = self._clock() + PROVIDER_SHARED_BACKOFF_MAX_SECONDS
            row.generation += 1
            confirmed = _Attempt(permit.key, row, row.generation, False, confirmed=True)
            wakers = self._recovery_wakers
        changed.notify()
        if wakers:
            self._notify_wakers(wakers)
        return confirmed


SHARED_PROVIDER_BACKOFF = ProviderBackoff()


@dataclass(frozen=True)
class ProviderRetryPlan:
    first_failed_at: float
    deadline_at: float
    not_before_at: float
    eligible: bool = True
    logical_call_id: str = ""
    episode_generation: int = 0
    backoff_key: str = ""
    backoff_generation: int = 0


def _positive(value: object) -> float:
    return float(value) if type(value) in (float, int) and math.isfinite(value) and value > 0 else 0.0


def provider_retry_plan(error: BaseException | None) -> ProviderRetryPlan | None:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        raw_key = getattr(error, "provider_backoff_key", "") or getattr(error, "key", "")
        backoff_key = raw_key if isinstance(raw_key, str) else ""
        raw_gen = getattr(error, "provider_backoff_generation", 0)
        backoff_generation = raw_gen if type(raw_gen) is int and raw_gen > 0 else 0
        plan = ProviderRetryPlan(
            _positive(getattr(error, "provider_first_failed_at", None)),
            _positive(getattr(error, "provider_retry_deadline_at", None)),
            _positive(getattr(error, "provider_retry_not_before_at", None)),
            getattr(error, "provider_retry_eligible", True) is not False,
            getattr(error, "provider_logical_call_id", ""),
            getattr(error, "provider_episode_generation", 0),
            backoff_key,
            backoff_generation,
        )
        if not plan.eligible or any((plan.first_failed_at, plan.deadline_at, plan.not_before_at, plan.logical_call_id, plan.backoff_key)):
            return plan
        error = error.__cause__ or error.__context__
    return None


@dataclass
class ProviderRetryScope:
    slot_release: bool = False
    deadline_wall: float = 0.0
    first_failed_wall: float = 0.0
    budget_seconds: float = 0.0
    resumed: bool = False
    request_eligible: Callable[[], bool] | None = field(default=None, repr=False)
    logical_call_id: str = ""
    episode_generation: int = 0
    acknowledge_episode: Callable[[str, int], bool] | None = field(default=None, repr=False)
    slot_release_after_success: bool | None = None
    _persisted_identity: tuple[str, int] = field(default=("", 0), init=False, repr=False)
    replay_allowed: bool = field(default=True, init=False)
    _endpoint_key: str = field(default="", init=False, repr=False)
    _deadline_monotonic: float | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def note_endpoint_key(self, key: str) -> None:
        if not key:
            return
        with self._lock:
            self._endpoint_key = key

    def __post_init__(self):
        self._persisted_identity = self.logical_call_id, self.episode_generation
        self._deadline_monotonic = (
            time.monotonic() + (self.deadline_wall - time.time()) if self.deadline_wall > 0 else None
        )

    def begin_call(self) -> tuple[str, int]:
        with self._lock:
            if not self.logical_call_id:
                self.logical_call_id = secrets.token_hex(16)
                self.episode_generation += 1
            return self.logical_call_id, self.episode_generation

    def note_success(self, logical_call_id: str, generation: int) -> None:
        with self._lock:
            if (logical_call_id, generation) != (self.logical_call_id, self.episode_generation):
                return
            callback = self.acknowledge_episode if self.resumed else None
        if callback is not None and not callback(*self._persisted_identity):
            raise InterruptedError("供应商回复已记录，恢复期确认未获当前执行资格。")
        with self._lock:
            if (logical_call_id, generation) == (self.logical_call_id, self.episode_generation):
                self.logical_call_id = ""
                self.first_failed_wall = self.deadline_wall = 0.0
                self._deadline_monotonic = None
                self.resumed = False
                if self.slot_release_after_success is not None:
                    self.slot_release = self.slot_release_after_success

    def note_failure(self, failed_at: float = 0.0) -> None:
        with self._lock:
            if not self.first_failed_wall:
                self.first_failed_wall = failed_at or time.time()
                if self.budget_seconds > 0 and not self.deadline_wall:
                    self.deadline_wall = self.first_failed_wall + self.budget_seconds
                    self._deadline_monotonic = time.monotonic() + (self.deadline_wall - time.time())

    def remaining(self) -> float | None:
        with self._lock:
            deadline = self._deadline_monotonic
        return deadline - time.monotonic() if deadline is not None else None

    def retry_plan(self) -> ProviderRetryPlan:
        with self._lock:
            return ProviderRetryPlan(
                first_failed_at=self.first_failed_wall,
                deadline_at=self.deadline_wall,
                not_before_at=0.0,
                eligible=self.replay_allowed,
                logical_call_id=self.logical_call_id,
                episode_generation=self.episode_generation,
            )

    def annotate(self, error: BaseException, *, wait: float = 0.0) -> None:
        with self._lock:
            if self.logical_call_id:
                error.provider_logical_call_id = self.logical_call_id
                error.provider_episode_generation = self.episode_generation
            if self.first_failed_wall:
                error.provider_first_failed_at = self.first_failed_wall
            if self.deadline_wall:
                error.provider_retry_deadline_at = self.deadline_wall
            endpoint_key = self._endpoint_key
        raw_key = getattr(error, "key", "") or endpoint_key
        if isinstance(raw_key, str) and raw_key:
            error.provider_backoff_key = raw_key
            error.provider_backoff_generation = SHARED_PROVIDER_BACKOFF.route_generation(raw_key)
        error.provider_retry_not_before_at = time.time() + wait if wait > 0 else 0.0


class ProviderRetryBudgetExpired(ProviderTransientError):
    error_code = PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED

    def __init__(self):
        builtins.super(ProviderRetryBudgetExpired, self).__init__("供应商重试期限已到，本次未发起请求。")


class ProviderRetryBlocked(ProviderTransientError):
    def __init__(self, wait: float, changed: _CircuitChange | None = None, *, key: str = ""):
        builtins.super(ProviderRetryBlocked, self).__init__("供应商共享退避窗口尚未放行，本次未发起请求。")
        self.wait = wait
        self.changed = changed
        self.key = key


_RETRY_SCOPE: ContextVar[ProviderRetryScope | None] = ContextVar("provider_retry_scope", default=None)


@contextmanager
def provider_retry_scope(
    *, slot_release: bool, deadline_wall: float = 0.0, resumed: bool = False, first_failed_wall: float = 0.0,
    budget_seconds: float = 0.0, request_eligible: Callable[[], bool] | None = None,
    logical_call_id: str = "", episode_generation: int = 0,
    acknowledge_episode: Callable[[str, int], bool] | None = None,
    slot_release_after_success: bool | None = None,
) -> Iterator[ProviderRetryScope]:
    scope = ProviderRetryScope(slot_release, _positive(deadline_wall), _positive(first_failed_wall),
                               _positive(budget_seconds), resumed, request_eligible,
                               logical_call_id, episode_generation, acknowledge_episode, slot_release_after_success)
    token = _RETRY_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _RETRY_SCOPE.reset(token)


def current_provider_retry_scope(*, unvalidated_call: bool = False) -> ProviderRetryScope:
    scope = _RETRY_SCOPE.get()
    if scope is None:
        return ProviderRetryScope()
    if _ATTEMPT.get() is not None or (unvalidated_call and scope.acknowledge_episode is not None):
        # 辅助调用有自己的连续失败预算，不能占用带主采样确认权的恢复期。
        return ProviderRetryScope(budget_seconds=scope.budget_seconds, request_eligible=scope.request_eligible)
    return scope


def current_provider_circuit_deadline() -> float | None:
    attempt = _ATTEMPT.get()
    scope = attempt.retry_scope if attempt is not None else _RETRY_SCOPE.get()
    if scope is None:
        return None
    with scope._lock:
        return scope._deadline_monotonic


def check_provider_retry_start(scope: ProviderRetryScope, *, check_eligibility: bool = True) -> None:
    from ..concurrency.interrupt import wait_interruptibly

    wait_interruptibly(0)
    if check_eligibility and scope.request_eligible is not None and not scope.request_eligible():
        raise InterruptedError("原请求已取消或执行资格已失效，未发起供应商调用。")
    remaining = scope.remaining()
    if remaining is not None and remaining <= 0:
        error = ProviderRetryBudgetExpired()
        scope.annotate(error)
        raise error


@dataclass
class _AttemptScope:
    retry_scope: ProviderRetryScope
    permit: _Attempt | None = None
    reserved: bool = False
    started: bool = False
    endpoint_key: str = ""
    failed_wait: float = 0.0
    failed_at: float = 0.0
    transports: int = 0
    pending: tuple[str, float] | None = None
    logical_success: Callable[[], None] | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def finish(self, outcome: str, *, minimum_delay: float = 0.0) -> float:
        with self._lock:
            if self.transports:
                if self.pending is None or outcome == "failed":
                    self.pending = (outcome, minimum_delay)
                if self.started and outcome == "failed":
                    self.retry_scope.note_failure(self.failed_at)
                return self.failed_wait
            return self._finish_locked(outcome, minimum_delay)

    def _finish_locked(self, outcome: str, minimum_delay: float) -> float:
        if not self.reserved:
            return self.failed_wait
        if outcome == "failed" and self.started:
            self.retry_scope.note_failure(self.failed_at)
        if not self.started:
            outcome = "abandoned"
        self.failed_wait = SHARED_PROVIDER_BACKOFF.finish(self.permit, outcome=outcome, minimum_delay=minimum_delay)
        self.permit = None
        self.reserved = self.started = False
        self.failed_at = 0.0
        return self.failed_wait

    def complete_logical_call(self) -> None:
        with self._lock:
            callback, self.logical_success = self.logical_success, None
        if callback is not None:
            callback()

    # 函数用途: 当前物理尝试若持有半开探针，在收到首个有效事件时提前放行同线路（见 ProviderBackoff.confirm_probe）。
    def confirm_first_event(self) -> None:
        with self._lock:
            if self.reserved and self.permit is not None and self.permit.probe:
                self.permit = SHARED_PROVIDER_BACKOFF.confirm_probe(self.permit)

    def enter_transport(self) -> None:
        with self._lock:
            self.transports += 1

    def leave_transport(self) -> None:
        with self._lock:
            self.transports -= 1
            if not self.transports and self.pending is not None:
                self._finish_locked(*self.pending)
                self.pending = None


_ATTEMPT: ContextVar[_AttemptScope | None] = ContextVar("provider_attempt_scope", default=None)


@contextmanager
def provider_attempt_scope(scope: ProviderRetryScope) -> Iterator[_AttemptScope]:
    attempt = _AttemptScope(scope)
    token = _ATTEMPT.set(attempt)
    try:
        yield attempt
    finally:
        attempt.finish("abandoned")
        _ATTEMPT.reset(token)


@contextmanager
def provider_transport_scope() -> Iterator[None]:
    """物理传输拥有票据引用直到退出，覆盖调用线程取消后仍在关闭的响应。"""
    current = _ATTEMPT.get()
    if current is not None:
        current.enter_transport()
        try:
            yield
        finally:
            current.leave_transport()
        return
    scope = _RETRY_SCOPE.get()
    if scope is None:
        yield
        return
    with provider_attempt_scope(scope) as attempt:
        try:
            yield
        except ProviderTransientError as error:
            if not isinstance(error, (ProviderRetryBlocked, ProviderRetryBudgetExpired)):
                attempt.finish("failed")
            scope.annotate(error, wait=error.wait if isinstance(error, ProviderRetryBlocked) and scope.slot_release else 0.0)
            raise
        else:
            attempt.finish("success")


def note_provider_endpoint(
    url: str, *, profile: str = "", credential: str = "", reserve_only: bool = False,
) -> None:
    """只为当前已校验的传输领取票据。容量不足或窗口打开时先于任何网络发送拒绝。"""
    attempt = _ATTEMPT.get()
    scope = attempt.retry_scope if attempt is not None else _RETRY_SCOPE.get()
    if scope is None:
        return
    check_provider_retry_start(scope, check_eligibility=not reserve_only)
    if attempt is None:
        return
    origin = provider_endpoint_key(url)
    key = provider_backoff_digest((origin, profile, credential)) if origin else ""
    _reserve_provider_attempt(attempt, key, start=not reserve_only)


def reserve_known_provider_route(attempt: _AttemptScope, key: str) -> None:
    """让已知线路的半开排队先于下一次昂贵的采样准备。"""
    _reserve_provider_attempt(attempt, key, start=False)


def _reserve_provider_attempt(attempt: _AttemptScope, key: str, *, start: bool) -> None:
    if key:
        attempt.retry_scope.note_endpoint_key(key)
    with attempt._lock:
        if attempt.reserved:
            if not attempt.started and attempt.endpoint_key == key:
                attempt.started = start
                return
            if attempt.pending is not None:
                attempt._finish_locked(*attempt.pending)
                attempt.pending = None
            else:
                attempt._finish_locked("abandoned", 0.0)
        attempt.endpoint_key = key
        permit, wait, changed = SHARED_PROVIDER_BACKOFF.reserve(key, resumed=attempt.retry_scope.resumed)
        if wait > 0 or changed is not None:
            raise ProviderRetryBlocked(wait, changed, key=key)
        attempt.permit = permit
        attempt.reserved = True
        attempt.started = start


def mark_provider_transport_started() -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        with attempt._lock:
            if attempt.reserved:
                attempt.started = True


def provider_gateway_retry_active() -> bool:
    return _RETRY_SCOPE.get() is not None


# LLM: 在流开始处（与 provider_transport_scope 同一上下文）绑定当前物理尝试，返回的回调可在任意线程调用一次；
#   没有受管尝试时返回空操作。只在首个有效事件调用，不进每条 data 的热路径（3.14t 下每行取锁会加重锁争用）。
# 函数用途: 取得“首个有效流事件已到”的放行回调。
def provider_first_event_callback() -> Callable[[], None]:
    attempt = _ATTEMPT.get()
    return attempt.confirm_first_event if attempt is not None else _no_first_event_callback


def _no_first_event_callback() -> None:
    return None


def provider_logical_call_id() -> str:
    """供原模型账本使用当前受管采样的持久身份。"""
    attempt = _ATTEMPT.get()
    if attempt is None or _RETRY_SCOPE.get() is None:
        return ""
    with attempt.retry_scope._lock:
        return attempt.retry_scope.logical_call_id


def register_provider_logical_success(callback: Callable[[], None]) -> None:
    """在当前采样验证、记账及恢复期 CAS 后收结原调用账。"""
    attempt = _ATTEMPT.get()
    if attempt is not None:
        with attempt._lock:
            attempt.logical_success = callback


def provider_attempt_controls_transport_retries() -> bool:
    return _ATTEMPT.get() is not None


# 函数用途: 只读查询进程共享供应商退避窗口的剩余秒数（key 为空 = 全部线路取最长），不占用任何许可。
def provider_shared_backoff_open_seconds(key: str = "") -> float:
    return SHARED_PROVIDER_BACKOFF.open_seconds(key)


# 函数用途: 只读返回进程共享退避中仍处于关闭窗口的线路个数，供后台重派日志区分单线路退避与整机过载。
def provider_shared_backoff_open_routes() -> int:
    return SHARED_PROVIDER_BACKOFF.open_route_count()


# 函数用途: 登记供应商共享退避恢复/探针释放时的无阻塞唤醒回调，返回可重复调用的注销函数。
def register_provider_backoff_recovery_waker(waker: Callable[[], None]) -> Callable[[], None]:
    return SHARED_PROVIDER_BACKOFF.register_recovery_waker(waker)


# 函数用途: 只读查询指定线路的实时共享退避状态，不占用任何许可。
def provider_backoff_route_state(key: str, *, wall_now: float | None = None) -> tuple[float, bool, bool, int, bool]:
    return SHARED_PROVIDER_BACKOFF.route_state(key, wall_now=wall_now)


# 函数用途: 只读查询当前全部处于退避、半开探针或刚恢复期的线路状态。
def provider_backoff_active_routes(*, wall_now: float | None = None) -> dict[str, tuple[float, bool, bool, int, bool]]:
    return SHARED_PROVIDER_BACKOFF.active_route_states(wall_now=wall_now)


# 函数用途: 在认领半开线路的待派发请求时原子占位唯一派发探针配额。
def try_claim_provider_backoff_probe(key: str, request_id: str) -> bool:
    return SHARED_PROVIDER_BACKOFF.try_claim_dispatch_probe(key, request_id)


# 函数用途: 释放指定请求持有的半开派发探针占位，并按需唤醒派发器。
def release_provider_backoff_probe(request_id: str, *, key: str = "", wake: bool = True) -> bool:
    return SHARED_PROVIDER_BACKOFF.release_dispatch_probe(request_id, key=key, wake=wake)


def check_current_provider_retry_start() -> None:
    attempt = _ATTEMPT.get()
    scope = attempt.retry_scope if attempt is not None else _RETRY_SCOPE.get()
    if scope is not None:
        check_provider_retry_start(scope)


def note_provider_transport_failure_time() -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        with attempt._lock:
            if attempt.started and not attempt.failed_at:
                attempt.failed_at = time.time()


def finish_provider_transport_failure(*, minimum_delay: float = 0.0) -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.finish("failed", minimum_delay=minimum_delay)


def provider_backoff_digest(values: Sequence[object]) -> str:
    material = json.dumps(tuple(values), sort_keys=True, separators=(",", ":"), default=str).encode()
    return hmac.new(_KEY_SECRET, material, hashlib.sha256).hexdigest()


def provider_endpoint_key(url: str) -> str:
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ""
    if not host or parts.scheme not in {"http", "https"}:
        return ""
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}:{port}" if port and port != default_port else f"{parts.scheme}://{host}"


def provider_backoff_route_identity(url: str) -> str:
    """配置线路按实际 origin、路径、query 分域，不保留明文 URL。"""
    origin = provider_endpoint_key(url)
    if not origin:
        return ""
    parts = urlsplit(url)
    return provider_backoff_digest((origin, parts.path.rstrip("/"), parts.query))
