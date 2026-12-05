"""单请求独立退避（零跨会话阻塞）与可跨重排的失败上下文/期限状态。"""
from __future__ import annotations

import builtins
import errno as errno_module
import hashlib
import hmac
import json
import math
import random
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .errors import ProviderTransientError

# 单次请求独立指数退避的默认起点秒数。
PROVIDER_SHARED_BACKOFF_BASE_SECONDS = 2.0
# 单次请求独立退避与默认 Retry-After 封顶基准秒数。
PROVIDER_SHARED_BACKOFF_MAX_SECONDS = 120.0
# 兼容保留常量（旧半开轮询间隔）；去跨会话序列化后仅作兼容导出。
PROVIDER_HALF_OPEN_POLL_SECONDS = 0.5
# 有界线路提示缓存容量（供恢复交接与兼容调用）。
PROVIDER_BACKOFF_MAX_KEYS_COUNT = 256
# 支持持久重排的请求在单次执行槽内等待退避的默认秒数上限（可经 AgentConfig 配置覆盖）。
PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS = 180.0
PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED = "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
# 限制连续失败计算指数时的最大幂次，避免生成过大整数。
_BACKOFF_EXPONENT_MAX_COUNT = 16
_KEY_SECRET = secrets.token_bytes(32)


class _CircuitChange:
    """兼容保留的通知对象（去跨会话阻塞后不再阻塞等待其他请求）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[Future[None]] = set()
        self._changed = True

    @contextmanager
    def subscribe(self) -> Iterator[Future[None]]:
        waiter: Future[None] = Future()
        waiter.set_result(None)
        try:
            yield waiter
        finally:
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
    streak: int = 0
    dispatch_probe_id: str = ""
    dispatch_probe_until: float = 0.0


@dataclass(frozen=True)
class _Attempt:
    key: str
    circuit: _Circuit
    generation: int
    probe: bool
    confirmed: bool = False


class ProviderBackoff:
    """兼容保留的退避器接口：不再跨会话共享熔断或限制单探针，所有方法保持健康放行语义。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, jitter: Callable[[], float] = random.random):
        self._clock = clock
        self._jitter = jitter
        self._lock = threading.Lock()
        self._recovery_wakers: tuple[Callable[[], None], ...] = ()

    # 函数用途: 兼容登记恢复唤醒钩子（去全局熔断后直接返回幂等注销函数）。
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
        permit, wait, _change = self.reserve(key, resumed=resumed)
        return permit, wait

    def reserve(self, key: str, *, resumed: bool = False) -> tuple[_Attempt | None, float, _CircuitChange | None]:
        if not key:
            return None, 0.0, None
        return _Attempt(key, _Circuit(), 0, False), 0.0, None

    # 函数用途: 兼容接口：跨会话共享退避已取消，恒返回 0.0。
    def open_seconds(self, key: str = "") -> float:
        return 0.0

    # 函数用途: 兼容接口：跨会话共享退避已取消，恒返回 0。
    def open_route_count(self) -> int:
        return 0

    # 函数用途: 兼容接口：线路全局代次不再共享，返回 0。
    def route_generation(self, key: str) -> int:
        return 0

    # 函数用途: 兼容接口：线路共享退避状态恒健康 (0.0, False, False, 0, False)。
    def route_state(self, key: str, *, wall_now: float | None = None) -> tuple[float, bool, bool, int, bool]:
        return 0.0, False, False, 0, False

    # 函数用途: 兼容接口：无全局活跃熔断线路，返回空字典。
    def active_route_states(self, *, wall_now: float | None = None) -> dict[str, tuple[float, bool, bool, int, bool]]:
        return {}

    # 函数用途: 兼容接口：不再序列化单探针，恒返回 True 允许认领。
    def try_claim_dispatch_probe(self, key: str, request_id: str) -> bool:
        return True

    # 函数用途: 兼容接口：无全局探针占位可释放，恒返回 False。
    def release_dispatch_probe(self, request_id: str, *, key: str = "", wake: bool = True) -> bool:
        return False

    def independent_delay(
        self,
        failures: int,
        *,
        base_delay: float = PROVIDER_SHARED_BACKOFF_BASE_SECONDS,
        max_delay: float = PROVIDER_SHARED_BACKOFF_MAX_SECONDS,
        jitter_ratio: float = 0.5,
        minimum_delay: float = 0.0,
        retry_after_max: float = PROVIDER_SHARED_BACKOFF_MAX_SECONDS,
    ) -> float:
        """按单请求失败次数计算带随机错峰抖动与 Retry-After 最小等待的独立退避秒数。"""
        exp = min(max(0, int(failures) - 1), _BACKOFF_EXPONENT_MAX_COUNT)
        window = min(max(0.0, float(base_delay)) * (2 ** exp), max(0.0, float(max_delay)))
        ratio = max(0.0, float(jitter_ratio))
        jittered = window * (1.0 + max(0.0, min(1.0, float(self._jitter()))) * ratio) if window > 0 else 0.0
        bounded_min = 0.0
        if minimum_delay > 0:
            cap = max(0.0, float(retry_after_max))
            bounded_min = min(float(minimum_delay), cap) if cap > 0 else 0.0
        return max(jittered, bounded_min)

    def finish(self, permit: _Attempt | None, *, outcome: str, minimum_delay: float = 0.0) -> float:
        if permit is None or outcome != "failed":
            return 0.0
        return max(0.0, float(minimum_delay or 0.0))

    # 函数用途: 兼容接口：去全局探针后直接原样返回当前票据。
    def confirm_probe(self, permit: _Attempt | None) -> _Attempt | None:
        return permit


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


def _non_negative_optional(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def _extract_http_status(error: BaseException | None) -> int | None:
    if error is None:
        return None
    raw_status = getattr(error, "status_code", None)
    if type(raw_status) is int and 100 <= raw_status <= 599:
        return raw_status
    raw_code = getattr(error, "code", None)
    if type(raw_code) is int and 100 <= raw_code <= 599:
        return raw_code
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        for key in ("status_code", "http_status", "last_http_status"):
            raw = details.get(key)
            if type(raw) is int and 100 <= raw <= 599:
                return raw
        diag = details.get("rejection_diagnostic")
        if isinstance(diag, dict):
            raw = diag.get("status_code")
            if type(raw) is int and 100 <= raw <= 599:
                return raw
    return None


def _extract_error_stage(error: BaseException | None) -> str:
    if error is None:
        return ""
    stage = getattr(error, "stage", None)
    if isinstance(stage, str) and stage.strip():
        return stage.strip()
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        for key in ("stage", "timeout_stage", "last_error_stage"):
            val = details.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_error_host(error: BaseException | None) -> str:
    if error is None:
        return ""
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        for key in ("host", "last_host"):
            val = details.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:120]
    return ""


def _extract_errno_name(error: BaseException | None) -> str:
    if error is None:
        return ""
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        for key in ("socket_errno_name", "errno_name", "last_errno_name"):
            val = details.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:40]
        raw_errno = details.get("socket_errno")
        if type(raw_errno) is int:
            return str(errno_module.errorcode.get(raw_errno, "") or "")
    raw_errno = getattr(error, "errno", None)
    if type(raw_errno) is int:
        return str(errno_module.errorcode.get(raw_errno, "") or "")
    return ""


def _extract_retry_after(error: BaseException | None) -> float:
    if error is None:
        return 0.0
    val = getattr(error, "provider_retry_after_seconds", None)
    if type(val) in (int, float) and math.isfinite(val) and val > 0:
        return float(val)
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        val = details.get("retry_after_seconds")
        if type(val) in (int, float) and math.isfinite(val) and val > 0:
            return float(val)
    return 0.0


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
    in_slot_backoff_max_seconds: float | None = field(default=None, kw_only=True)
    retry_jitter_ratio: float | None = field(default=None, kw_only=True)
    retry_after_max_seconds: float | None = field(default=None, kw_only=True)
    _persisted_identity: tuple[str, int] = field(default=("", 0), init=False, repr=False)
    replay_allowed: bool = field(default=True, init=False)
    _endpoint_key: str = field(default="", init=False, repr=False)
    _deadline_monotonic: float | None = field(default=None, repr=False)
    _started_monotonic: float = field(default_factory=time.monotonic, init=False, repr=False)
    failure_count: int = field(default=0, init=False)
    attempts: int = field(default=0, init=False)
    last_http_status: int | None = field(default=None, init=False)
    last_error_type: str = field(default="", init=False)
    last_error_stage: str = field(default="", init=False)
    last_host: str = field(default="", init=False)
    last_errno_name: str = field(default="", init=False)
    last_retry_after_seconds: float = field(default=0.0, init=False)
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

    def effective_in_slot_backoff_max_seconds(self) -> float:
        configured = _non_negative_optional(self.in_slot_backoff_max_seconds)
        return PROVIDER_IN_SLOT_BACKOFF_MAX_SECONDS if configured is None else configured

    def effective_jitter_ratio(self) -> float:
        configured = _non_negative_optional(self.retry_jitter_ratio)
        return 0.5 if configured is None else configured

    def effective_retry_after_max_seconds(self) -> float:
        configured = _non_negative_optional(self.retry_after_max_seconds)
        return PROVIDER_SHARED_BACKOFF_MAX_SECONDS if configured is None else configured

    def elapsed_seconds(self) -> float:
        with self._lock:
            if self.first_failed_wall > 0:
                return max(0.0, time.time() - self.first_failed_wall)
            return max(0.0, time.monotonic() - self._started_monotonic)

    def begin_call(self) -> tuple[str, int]:
        with self._lock:
            if not self.logical_call_id:
                self.logical_call_id = secrets.token_hex(16)
                self.episode_generation += 1
            return self.logical_call_id, self.episode_generation

    def note_attempt(self) -> int:
        with self._lock:
            self.attempts += 1
            return self.attempts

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
                self.failure_count = 0
                self.last_http_status = None
                self.last_error_type = ""
                self.last_error_stage = ""
                self.last_host = ""
                self.last_errno_name = ""
                self.last_retry_after_seconds = 0.0
                if self.slot_release_after_success is not None:
                    self.slot_release = self.slot_release_after_success

    def note_failure(
        self,
        failed_at: float = 0.0,
        *,
        error: BaseException | None = None,
        http_status: int | None = None,
        error_type: str = "",
        error_stage: str = "",
        host: str = "",
        errno_name: str = "",
        retry_after_seconds: float = 0.0,
    ) -> None:
        resolved_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else _extract_http_status(error)
        resolved_type = str(error_type or (type(error).__name__ if error is not None else "") or "").strip()
        resolved_stage = str(error_stage or _extract_error_stage(error) or "").strip()
        resolved_host = str(host or _extract_error_host(error) or "").strip()
        resolved_errno = str(errno_name or _extract_errno_name(error) or "").strip()
        resolved_after = max(0.0, float(retry_after_seconds or _extract_retry_after(error) or 0.0))
        with self._lock:
            if not self.first_failed_wall:
                self.first_failed_wall = failed_at or time.time()
                if self.budget_seconds > 0 and not self.deadline_wall:
                    self.deadline_wall = self.first_failed_wall + self.budget_seconds
                    self._deadline_monotonic = time.monotonic() + (self.deadline_wall - time.time())
            self.failure_count += 1
            if self.attempts < self.failure_count:
                self.attempts = self.failure_count
            if resolved_status is not None:
                self.last_http_status = resolved_status
            if resolved_type and not isinstance(error, (ProviderRetryBlocked, ProviderRetryBudgetExpired)):
                self.last_error_type = resolved_type
            if resolved_stage:
                self.last_error_stage = resolved_stage
            if resolved_host:
                self.last_host = resolved_host
            if resolved_errno:
                self.last_errno_name = resolved_errno
            if resolved_after > 0:
                self.last_retry_after_seconds = resolved_after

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

    def failure_context(self) -> dict[str, object]:
        elapsed = self.elapsed_seconds()
        with self._lock:
            return {
                "last_http_status": self.last_http_status,
                "last_error_type": self.last_error_type,
                "last_error_stage": self.last_error_stage,
                "last_host": self.last_host,
                "last_errno_name": self.last_errno_name,
                "elapsed_seconds": round(elapsed, 1),
                "attempts": self.attempts,
            }

    def budget_expired_error(self) -> ProviderRetryBudgetExpired:
        ctx = self.failure_context()
        return ProviderRetryBudgetExpired(
            last_http_status=ctx["last_http_status"],
            last_error_type=str(ctx["last_error_type"] or ""),
            last_error_stage=str(ctx["last_error_stage"] or ""),
            last_host=str(ctx["last_host"] or ""),
            last_errno_name=str(ctx["last_errno_name"] or ""),
            elapsed_seconds=float(ctx["elapsed_seconds"] or 0.0),
            attempts=int(ctx["attempts"] or 0),
        )

    def refresh_error_metadata(self, error: BaseException | None) -> None:
        """更新最后失败原因元数据但不重复累加尝试或失败计数。"""
        if error is None or isinstance(error, (ProviderRetryBlocked, ProviderRetryBudgetExpired)):
            return
        resolved_status = _extract_http_status(error)
        resolved_type = str(type(error).__name__ or "").strip()
        resolved_stage = _extract_error_stage(error)
        resolved_host = _extract_error_host(error)
        resolved_errno = _extract_errno_name(error)
        resolved_after = _extract_retry_after(error)
        with self._lock:
            if resolved_status is not None:
                self.last_http_status = resolved_status
            if resolved_type:
                self.last_error_type = resolved_type
            if resolved_stage:
                self.last_error_stage = resolved_stage
            if resolved_host:
                self.last_host = resolved_host
            if resolved_errno:
                self.last_errno_name = resolved_errno
            if resolved_after > 0:
                self.last_retry_after_seconds = resolved_after

    def annotate(self, error: BaseException, *, wait: float = 0.0) -> None:
        if self.replay_allowed and error is not None and not isinstance(error, (ProviderRetryBlocked, ProviderRetryBudgetExpired)):
            if self.failure_count == 0:
                self.note_failure(error=error)
            else:
                self.refresh_error_metadata(error)
        ctx = self.failure_context()
        with self._lock:
            if self.logical_call_id:
                error.provider_logical_call_id = self.logical_call_id
                error.provider_episode_generation = self.episode_generation
            if self.replay_allowed:
                if self.first_failed_wall:
                    error.provider_first_failed_at = self.first_failed_wall
                if self.deadline_wall:
                    error.provider_retry_deadline_at = self.deadline_wall
            endpoint_key = self._endpoint_key
        raw_key = getattr(error, "key", "") or endpoint_key
        if isinstance(raw_key, str) and raw_key:
            error.provider_backoff_key = raw_key
            error.provider_backoff_generation = 0
        error.provider_retry_not_before_at = time.time() + wait if (self.replay_allowed and wait > 0) else 0.0
        if ctx["last_http_status"] is not None and getattr(error, "last_http_status", None) in (None, 0):
            error.last_http_status = ctx["last_http_status"]
        if ctx["last_error_type"] and not getattr(error, "last_error_type", ""):
            error.last_error_type = ctx["last_error_type"]
        if ctx["last_error_stage"] and not getattr(error, "last_error_stage", ""):
            error.last_error_stage = ctx["last_error_stage"]
        if ctx["last_host"] and not getattr(error, "last_host", ""):
            error.last_host = ctx["last_host"]
        if ctx["last_errno_name"] and not getattr(error, "last_errno_name", ""):
            error.last_errno_name = ctx["last_errno_name"]
        if float(ctx["elapsed_seconds"] or 0.0) > 0.0 and not getattr(error, "elapsed_seconds", 0.0):
            error.elapsed_seconds = ctx["elapsed_seconds"]
        if int(ctx["attempts"] or 0) > 0 and not getattr(error, "attempts", 0):
            error.attempts = ctx["attempts"]


class ProviderRetryBudgetExpired(ProviderTransientError):
    error_code = PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED

    def __init__(
        self,
        *,
        last_http_status: int | None = None,
        last_error_type: str = "",
        last_error_stage: str = "",
        last_host: str = "",
        last_errno_name: str = "",
        elapsed_seconds: float = 0.0,
        attempts: int = 0,
    ) -> None:
        details: dict[str, object] = {}
        reasons: list[str] = []
        if type(last_http_status) is int and 100 <= last_http_status <= 599:
            details["last_http_status"] = last_http_status
            reasons.append(f"HTTP {last_http_status}")
        if last_error_type:
            details["last_error_type"] = last_error_type
            if "last_http_status" not in details:
                reasons.append(last_error_type)
        if last_error_stage:
            details["last_error_stage"] = last_error_stage
            reasons.append(f"阶段={last_error_stage}")
        if last_host:
            details["last_host"] = last_host
        if last_errno_name:
            details["last_errno_name"] = last_errno_name
            reasons.append(f"errno={last_errno_name}")
        elapsed_val = max(0.0, round(float(elapsed_seconds or 0.0), 1))
        attempts_val = max(0, int(attempts or 0))
        if elapsed_val > 0.0:
            details["elapsed_seconds"] = elapsed_val
        if attempts_val > 0:
            details["attempts"] = attempts_val
        summary_parts: list[str] = []
        if reasons:
            summary_parts.append(f"最近失败原因：{' / '.join(reasons)}")
        if attempts_val > 0 or elapsed_val > 0.0:
            summary_parts.append(f"已尝试 {attempts_val} 次、耗时 {elapsed_val:g}s")
        suffix = f"（{'；'.join(summary_parts)}）" if summary_parts else ""
        builtins.super(ProviderRetryBudgetExpired, self).__init__(
            f"供应商重试期限已到，本次未发起请求{suffix}。",
            details=details or None,
        )
        self.last_http_status = details.get("last_http_status")
        self.last_error_type = str(last_error_type or "")
        self.last_error_stage = str(last_error_stage or "")
        self.last_host = str(last_host or "")
        self.last_errno_name = str(last_errno_name or "")
        self.elapsed_seconds = elapsed_val
        self.attempts = attempts_val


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
    in_slot_backoff_max_seconds: float | None = None,
    retry_jitter_ratio: float | None = None,
    retry_after_max_seconds: float | None = None,
) -> Iterator[ProviderRetryScope]:
    scope = ProviderRetryScope(
        slot_release, _positive(deadline_wall), _positive(first_failed_wall),
        _positive(budget_seconds), resumed, request_eligible,
        logical_call_id, episode_generation, acknowledge_episode, slot_release_after_success,
        in_slot_backoff_max_seconds=in_slot_backoff_max_seconds,
        retry_jitter_ratio=retry_jitter_ratio,
        retry_after_max_seconds=retry_after_max_seconds,
    )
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
        return ProviderRetryScope(
            budget_seconds=scope.budget_seconds,
            request_eligible=scope.request_eligible,
            in_slot_backoff_max_seconds=scope.in_slot_backoff_max_seconds,
            retry_jitter_ratio=scope.retry_jitter_ratio,
            retry_after_max_seconds=scope.retry_after_max_seconds,
        )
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
        error = scope.budget_expired_error()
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
    failed_error: BaseException | None = field(default=None, repr=False)
    failed_http_status: int | None = None
    failure_recorded: bool = False
    transports: int = 0
    pending: tuple[str, float] | None = None
    logical_success: Callable[[], None] | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def finish(
        self,
        outcome: str,
        *,
        minimum_delay: float = 0.0,
        error: BaseException | None = None,
        http_status: int | None = None,
    ) -> float:
        with self._lock:
            if error is not None:
                self.failed_error = error
            if type(http_status) is int and 100 <= http_status <= 599:
                self.failed_http_status = http_status
            if self.transports:
                if self.pending is None or outcome == "failed":
                    self.pending = (outcome, minimum_delay)
                if self.started and outcome == "failed" and not self.failure_recorded:
                    self.failure_recorded = True
                    self.retry_scope.note_failure(
                        self.failed_at,
                        error=self.failed_error,
                        http_status=self.failed_http_status,
                        retry_after_seconds=minimum_delay,
                    )
                return self.failed_wait
            return self._finish_locked(outcome, minimum_delay)

    def _finish_locked(self, outcome: str, minimum_delay: float) -> float:
        if not self.reserved:
            return self.failed_wait
        if outcome == "failed" and self.started and not self.failure_recorded:
            self.failure_recorded = True
            self.retry_scope.note_failure(
                self.failed_at,
                error=self.failed_error,
                http_status=self.failed_http_status,
                retry_after_seconds=minimum_delay,
            )
        if not self.started:
            outcome = "abandoned"
        if outcome == "failed" and minimum_delay > 0:
            cap = self.retry_scope.effective_retry_after_max_seconds()
            self.failed_wait = min(float(minimum_delay), cap) if cap > 0 else 0.0
        else:
            self.failed_wait = 0.0
        self.permit = None
        self.reserved = self.started = False
        self.failed_at = 0.0
        self.failed_error = None
        self.failed_http_status = None
        return self.failed_wait

    def complete_logical_call(self) -> None:
        with self._lock:
            callback, self.logical_success = self.logical_success, None
        if callback is not None:
            callback()

    # 函数用途: 兼容接口：去全局半开探针后首个事件回调为安全幂等空操作。
    def confirm_first_event(self) -> None:
        return None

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
    """物理传输拥有当前尝试上下文，仅按单请求独立状态记录失败上下文，不再阻塞其他会话。"""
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
                attempt.finish("failed", error=error, minimum_delay=_extract_retry_after(error))
            scope.annotate(error, wait=error.wait if isinstance(error, ProviderRetryBlocked) and scope.slot_release else 0.0)
            raise
        else:
            attempt.finish("success")


def note_provider_endpoint(
    url: str, *, profile: str = "", credential: str = "", reserve_only: bool = False,
) -> None:
    """检查当前请求的停止/期限资格并记录端点键，绝不跨会话互相阻断。"""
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
    """记录已知线路键而不做跨会话阻塞预留。"""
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
        attempt.permit = _Attempt(key, _Circuit(), 0, False) if key else None
        attempt.reserved = True
        attempt.started = start
        attempt.failure_recorded = False
    if start:
        attempt.retry_scope.note_attempt()


def mark_provider_transport_started() -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        with attempt._lock:
            if attempt.reserved and not attempt.started:
                attempt.started = True
                attempt.retry_scope.note_attempt()


def provider_gateway_retry_active() -> bool:
    return _RETRY_SCOPE.get() is not None


# 函数用途: 兼容返回首个流事件通知回调；去全局熔断后为空操作。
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


# 函数用途: 兼容接口：已移除进程共享熔断阻塞，恒返回 0.0。
def provider_shared_backoff_open_seconds(key: str = "") -> float:
    return 0.0


# 函数用途: 兼容接口：已移除进程共享熔断阻塞，恒返回 0。
def provider_shared_backoff_open_routes() -> int:
    return 0


# 函数用途: 兼容接口：登记无阻塞唤醒钩子并返回幂等注销函数。
def register_provider_backoff_recovery_waker(waker: Callable[[], None]) -> Callable[[], None]:
    return SHARED_PROVIDER_BACKOFF.register_recovery_waker(waker)


# 函数用途: 兼容接口：已移除进程共享熔断，线路状态恒返回健康空闲五元组。
def provider_backoff_route_state(key: str, *, wall_now: float | None = None) -> tuple[float, bool, bool, int, bool]:
    return 0.0, False, False, 0, False


# 函数用途: 兼容接口：已移除进程共享熔断，恒返回空字典。
def provider_backoff_active_routes(*, wall_now: float | None = None) -> dict[str, tuple[float, bool, bool, int, bool]]:
    return {}


# 函数用途: 兼容接口：不再序列化单探针，恒返回 True 允许认领。
def try_claim_provider_backoff_probe(key: str, request_id: str) -> bool:
    return True


# 函数用途: 兼容接口：不再占有全局探针配额，恒返回 False。
def release_provider_backoff_probe(request_id: str, *, key: str = "", wake: bool = True) -> bool:
    return False


def check_current_provider_retry_start() -> None:
    attempt = _ATTEMPT.get()
    scope = attempt.retry_scope if attempt is not None else _RETRY_SCOPE.get()
    if scope is not None:
        check_provider_retry_start(scope)


def note_provider_transport_failure_time(
    *,
    error: BaseException | None = None,
    http_status: int | None = None,
) -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        with attempt._lock:
            if attempt.started and not attempt.failed_at:
                attempt.failed_at = time.time()
            if error is not None:
                attempt.failed_error = error
            if type(http_status) is int and 100 <= http_status <= 599:
                attempt.failed_http_status = http_status


def finish_provider_transport_failure(
    *,
    minimum_delay: float = 0.0,
    error: BaseException | None = None,
    http_status: int | None = None,
) -> None:
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.finish(
            "failed",
            minimum_delay=minimum_delay,
            error=error,
            http_status=http_status,
        )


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
