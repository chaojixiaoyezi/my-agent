"""在实际传输门共享供应商退避，并保存可跨重排的失败时间和截止。"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import random
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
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


@dataclass
class _Circuit:
    generation: int = 0
    active: int = 0
    failures: int = 0
    open_until: float = 0.0
    probing: bool = False
    recovered_until: float = 0.0


@dataclass(frozen=True)
class _Attempt:
    key: str
    circuit: _Circuit
    generation: int
    probe: bool


class ProviderBackoff:
    """共享窗口内不发请求，半开探针真正归还后才允许下一次探测。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, jitter: Callable[[], float] = random.random):
        self._clock = clock
        self._jitter = jitter
        self._lock = threading.Lock()
        self._circuits: OrderedDict[str, _Circuit] = OrderedDict()

    def acquire(self, key: str, *, resumed: bool = False) -> tuple[_Attempt | None, float]:
        if not key:
            return None, 0.0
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
                        return None, PROVIDER_HALF_OPEN_POLL_SECONDS
                    del self._circuits[evict]
                circuit = self._circuits[key] = _Circuit()
            self._circuits.move_to_end(key)
            if resumed and not circuit.failures and not circuit.active and now >= circuit.recovered_until:
                # 重启会丢失进程表。已到期的持久重排只先给一次探针，观察结果后再展开。
                circuit.failures = 1
            if circuit.open_until > now:
                return None, circuit.open_until - now
            if circuit.probing:
                return None, PROVIDER_HALF_OPEN_POLL_SECONDS
            probe = bool(circuit.failures)
            circuit.probing = probe
            circuit.active += 1
            return _Attempt(key, circuit, circuit.generation, probe), 0.0

    def finish(self, permit: _Attempt | None, *, outcome: str, minimum_delay: float = 0.0) -> float:
        if permit is None:
            return 0.0
        with self._lock:
            row = permit.circuit
            row.active -= 1
            now = self._clock()
            if row.generation == permit.generation:
                if permit.probe:
                    row.probing = False
                if outcome == "failed":
                    row.failures = min(row.failures + 1, _BACKOFF_EXPONENT_MAX_COUNT + 1)
                    row.generation += 1
                    window = PROVIDER_SHARED_BACKOFF_BASE_SECONDS * 2 ** (row.failures - 1)
                    jitter = 0.5 + self._jitter()
                    row.open_until = now + max(min(window * jitter, PROVIDER_SHARED_BACKOFF_MAX_SECONDS),
                                               minimum_delay)
                elif outcome == "success" and permit.probe:
                    row.failures, row.open_until = 0, 0.0
                    row.recovered_until = now + PROVIDER_SHARED_BACKOFF_MAX_SECONDS
                    row.generation += 1
            if not row.active and not row.failures and now >= row.recovered_until:
                self._circuits.pop(permit.key, None)
            return max(0.0, row.open_until - now)


SHARED_PROVIDER_BACKOFF = ProviderBackoff()


@dataclass(frozen=True)
class ProviderRetryPlan:
    first_failed_at: float
    deadline_at: float
    not_before_at: float
    eligible: bool = True


def _positive(value: object) -> float:
    return float(value) if type(value) in (float, int) and math.isfinite(value) and value > 0 else 0.0


def provider_retry_plan(error: BaseException | None) -> ProviderRetryPlan | None:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        plan = ProviderRetryPlan(
            _positive(getattr(error, "provider_first_failed_at", None)),
            _positive(getattr(error, "provider_retry_deadline_at", None)),
            _positive(getattr(error, "provider_retry_not_before_at", None)),
            getattr(error, "provider_retry_eligible", True) is not False,
        )
        if not plan.eligible or any((plan.first_failed_at, plan.deadline_at, plan.not_before_at)):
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
    replay_allowed: bool = field(default=True, init=False)
    _deadline_monotonic: float | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self):
        self._deadline_monotonic = (
            time.monotonic() + (self.deadline_wall - time.time()) if self.deadline_wall > 0 else None
        )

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

    def annotate(self, error: BaseException, *, wait: float = 0.0) -> None:
        with self._lock:
            if self.first_failed_wall:
                error.provider_first_failed_at = self.first_failed_wall
            if self.deadline_wall:
                error.provider_retry_deadline_at = self.deadline_wall
        error.provider_retry_not_before_at = time.time() + wait if wait > 0 else 0.0


class ProviderRetryBudgetExpired(ProviderTransientError):
    error_code = PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED

    def __init__(self):
        super().__init__("供应商重试期限已到，本次未发起请求。")


class ProviderRetryBlocked(ProviderTransientError):
    def __init__(self, wait: float):
        super().__init__("供应商共享退避窗口尚未放行，本次未发起请求。")
        self.wait = wait


_RETRY_SCOPE: ContextVar[ProviderRetryScope | None] = ContextVar("provider_retry_scope", default=None)


@contextmanager
def provider_retry_scope(
    *, slot_release: bool, deadline_wall: float = 0.0, resumed: bool = False, first_failed_wall: float = 0.0,
    budget_seconds: float = 0.0, request_eligible: Callable[[], bool] | None = None,
) -> Iterator[ProviderRetryScope]:
    scope = ProviderRetryScope(slot_release, _positive(deadline_wall), _positive(first_failed_wall),
                               _positive(budget_seconds), resumed, request_eligible)
    token = _RETRY_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _RETRY_SCOPE.reset(token)


def current_provider_retry_scope() -> ProviderRetryScope:
    return _RETRY_SCOPE.get() or ProviderRetryScope()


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
    failed_wait: float = 0.0
    failed_at: float = 0.0
    transports: int = 0
    pending: tuple[str, float] | None = None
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
    key = provider_backoff_digest(origin, profile, credential) if origin else ""
    with attempt._lock:
        if attempt.reserved:
            if attempt.pending is not None:
                attempt._finish_locked(*attempt.pending)
                attempt.pending = None
            else:
                attempt._finish_locked("abandoned", 0.0)
        permit, wait = SHARED_PROVIDER_BACKOFF.acquire(key, resumed=scope.resumed)
        if wait > 0:
            raise ProviderRetryBlocked(wait)
        attempt.permit = permit
        attempt.reserved = True
        attempt.started = not reserve_only


def mark_provider_transport_started() -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        with attempt._lock:
            if attempt.reserved:
                attempt.started = True


def provider_gateway_retry_active() -> bool:
    return _RETRY_SCOPE.get() is not None


def provider_attempt_controls_transport_retries() -> bool:
    return _ATTEMPT.get() is not None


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


def provider_backoff_digest(*values: object) -> str:
    material = json.dumps(values, sort_keys=True, separators=(",", ":"), default=str).encode()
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
    return provider_backoff_digest(origin, parts.path.rstrip("/"), parts.query)
