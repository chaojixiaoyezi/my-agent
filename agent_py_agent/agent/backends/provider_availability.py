"""Process-local outage windows for background work only. No owner objects or jobs in the table."""
from __future__ import annotations

import math
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime

from .errors import (
    ProviderQueueTimeoutError,
    ProviderQuotaExhaustedError,
    ProviderTimeoutError,
    is_provider_transient_error,
    is_provider_usage_limit_error,
    provider_error_http_status,
)
from .provider_backoff import SHARED_PROVIDER_BACKOFF

# Keep the transport's existing synchronization domain; never hold it across I/O.
_guard = SHARED_PROVIDER_BACKOFF._lock
# 只保留最近使用的后台故障线路；在途探针不能被逐出。
_MAX_ROUTES = 1024
# 后台探针和通知分别限制进程内在途量；取不到工位保留原待办，不排队。
_MAX_PROBES = 4
_SINGLE_ATTEMPT = ContextVar("background_provider_one_attempt", default=False)


@dataclass(frozen=True, slots=True)
class Outage:
    since: float
    deadline: float
    delay: float
    kind: str
    probing: bool = False


_windows: OrderedDict[str, Outage] = OrderedDict()
_inflight: set[int] = set()
_notices: set[object] = set()


def submit_notice(callback, submit):
    token = object()
    with _guard:
        if len(_notices) >= _MAX_PROBES:
            return False
        _notices.add(token)

    def send():
        try:
            callback()
        finally:
            with _guard:
                _notices.discard(token)

    try:
        submit(send)
    except BaseException:
        with _guard:
            _notices.discard(token)
        raise
    return True


def failure_kind(exc):
    from ..llm_scale.concurrency import ConcurrencyTimeout

    if isinstance(exc, ProviderQuotaExhaustedError):
        return "quota"
    if (is_provider_usage_limit_error(exc) or isinstance(exc, ProviderQueueTimeoutError)
            or isinstance(exc.__cause__, ConcurrencyTimeout)
            or provider_error_http_status(exc) in {409, 429}
            or getattr(exc, "provider_retry_eligible", True) is False
            or getattr(exc, "error_code", "") == "PROVIDER_RATE_LIMITED"):
        return ""
    if isinstance(exc, ProviderTimeoutError):
        return "timeout"
    return "unavailable" if is_provider_transient_error(exc) else ""


@contextmanager
def one_attempt(enabled):
    token = _SINGLE_ATTEMPT.set(bool(enabled))
    try:
        yield
    finally:
        _SINGLE_ATTEMPT.reset(token)


def defer_to_probe(error):
    return _SINGLE_ATTEMPT.get() and bool(failure_kind(error))


def _positive(value):
    if isinstance(value, bool):
        return 0.0
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def provider_reset_delay(exc, now):
    """供应商明确给出的恢复时间差（秒）；未知返回零，不使用后台探测默认时间。"""
    # Only structured provider hints. Never put a provider message in state or diagnostics.
    delay = _positive(getattr(exc, "provider_retry_after_seconds", None))
    details = getattr(exc, "details", None)
    for _ in range(3):
        if not isinstance(details, dict):
            break
        for field in ("retry_after_seconds", "reset_after_seconds", "resets_in_seconds"):
            delay = max(delay, _positive(details.get(field)))
        for field in ("reset_at", "resets_at", "reset_at_epoch"):
            raw = details.get(field)
            stamp = _positive(raw)
            if isinstance(raw, str) and not stamp:
                try:
                    date = datetime.fromisoformat(raw)
                    if date.tzinfo is not None:
                        stamp = date.timestamp()
                except (OSError, ValueError, OverflowError):
                    continue
            delay = max(delay, stamp - now)
        details = details.get("provider_error", details.get("error"))
    return delay


def _new_window(kind, exc, now, previous=None):
    delay = provider_reset_delay(exc, now)
    if kind == "quota":
        delay = delay or 3600.0
    else:
        prior = previous.delay if previous and previous.kind != "quota" else 0.0
        delay = max(delay, min(1800.0, 2.0 * prior) if prior else 30.0)
    return Outage(previous.since if previous else now, now + delay, delay, kind)


def record_failure(key, kind, exc, now):
    if not key or not kind:
        return None
    row = _new_window(kind, exc, now)
    with _guard:
        current = _windows.get(key)
        if current is not None:
            # A cohort of calls already running is one failure. Quota trumps transient errors.
            if kind != "quota" or (current.kind == "quota" and current.deadline >= row.deadline):
                return current
            row = replace(row, since=current.since)
        elif len(_windows) >= _MAX_ROUTES:
            victim = next(k for k, v in _windows.items() if not v.probing)
            del _windows[victim]
        _windows[key] = row
        return row


def outages_pending():
    return bool(_windows)


def current(key):
    with _guard:
        return _windows.get(key)


def user_input(key, now):
    """Fresh interactive input ends transient suppression and gets one honest try.

    Returns only a quota window whose upstream reset is still ahead; anything else is cleared."""
    with _guard:
        row = _windows.get(key)
        if row and (row.kind != "quota" or now >= row.deadline):
            del _windows[key]
            return None
        return row


def check(key, now, probe, submit):
    """One due reader owns one probe. Others leave the durable source pending; nobody waits."""
    with _guard:
        row = _windows.get(key)
        if not row:
            return None
        _windows.move_to_end(key)
        if row.probing or now < row.deadline or len(_inflight) >= _MAX_PROBES:
            return row
        claim = _windows[key] = replace(row, probing=True)
        _inflight.add(id(claim))
    started = time.monotonic()

    def finish(next_row):
        with _guard:
            if id(claim) not in _inflight:
                return
            _inflight.remove(id(claim))
            if _windows.get(key) is claim:
                if next_row is None:
                    del _windows[key]
                else:
                    _windows[key] = next_row

    def run():
        success = False
        error = None
        try:
            if current(key) is claim:
                success = probe()
        except Exception as exc:  # Configuration change or bad output does not prove recovery.
            error = exc
        finally:
            observed = now + (time.monotonic() - started)
            kind = failure_kind(error) if error else ""
            if success is None or error is not None and not kind:
                # Local admission/configuration issues are not another upstream failure.
                finish(replace(row, deadline=observed + 30.0))
            else:
                finish(None if success else _new_window(kind or row.kind, error, observed, row))

    try:
        submit(run)
    except Exception:
        finish(replace(row, deadline=now + 30.0))
    return claim
