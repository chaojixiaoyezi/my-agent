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
from .provider_quota_status import positive_seconds, quiet_delay

# Keep the transport's existing synchronization domain; never hold it across I/O.
_guard = SHARED_PROVIDER_BACKOFF._lock
# 只保留最近使用的后台故障线路；在途探针不能被逐出。
_MAX_ROUTES = 1024
# 后台探针和通知分别限制进程内在途量；取不到工位保留原待办，不排队。
_MAX_PROBES = 4
# Token Plan 余量只读检查的最短间隔；上游明确要求更长静默时按上游执行。
_QUOTA_RECHECK_SECONDS = 300.0
_SINGLE_ATTEMPT = ContextVar("background_provider_one_attempt", default=False)


@dataclass(frozen=True, slots=True)
class Outage:
    since: float
    deadline: float
    delay: float
    kind: str
    probing: bool = False
    recheck_at: float = math.inf

    @property
    def next_check(self):
        return min(self.deadline, self.recheck_at)


_windows: OrderedDict[str, Outage] = OrderedDict()
_inflight: dict[str, int] = {}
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


def background_attempt_active():
    return _SINGLE_ATTEMPT.get()


def defer_to_probe(error):
    return background_attempt_active() and bool(failure_kind(error))


def _quiet_delay(exc):
    return quiet_delay(getattr(exc, "provider_retry_after_seconds", None), getattr(exc, "details", None))


def provider_reset_delay(exc, now):
    """供应商明确给出的恢复时间差（秒）；未知返回零，不使用后台探测默认时间。"""
    # Only structured provider hints. Never put a provider message in state or diagnostics.
    delay = positive_seconds(getattr(exc, "provider_retry_after_seconds", None))
    details = getattr(exc, "details", None)
    for _ in range(3):
        if not isinstance(details, dict):
            break
        for field in ("retry_after_seconds", "reset_after_seconds", "resets_in_seconds"):
            delay = max(delay, positive_seconds(details.get(field)))
        for field in ("reset_at", "resets_at", "reset_at_epoch"):
            raw = details.get(field)
            stamp = positive_seconds(raw)
            if isinstance(raw, str) and not stamp:
                try:
                    date = datetime.fromisoformat(raw)
                    if date.tzinfo is not None:
                        stamp = date.timestamp()
                except (OSError, ValueError, OverflowError):
                    continue
            delay = max(delay, stamp - now)
        details = details.get("provider_error", details.get("error", details.get("base_resp")))
    return delay


def _new_window(kind, exc, now, previous=None):
    delay = provider_reset_delay(exc, now)
    if kind == "quota":
        delay = delay or 3600.0
    else:
        prior = previous.delay if previous and previous.kind != "quota" else 0.0
        delay = max(delay, min(1800.0, 2.0 * prior) if prior else 30.0)
    recheck_at = now + max(_QUOTA_RECHECK_SECONDS, _quiet_delay(exc)) if kind == "quota" else math.inf
    return Outage(previous.since if previous else now, now + delay, delay, kind, recheck_at=recheck_at)


def record_failure(key, kind, exc, now):
    return record_failure_transition(key, kind, exc, now)[0]


def record_failure_transition(key, kind, exc, now):
    """在原锁内同时裁定是否首次进入该故障状态，避免同刻失败的多个线程重复打日志。"""
    if not key or not kind:
        return None, False
    row = _new_window(kind, exc, now)
    with _guard:
        current = _windows.get(key)
        if current is not None:
            # A cohort of calls already running is one failure. Quota trumps transient errors.
            if kind != "quota":
                return current, False
            if current.kind == "quota":
                # A newer quota refusal invalidates even a positive late result. Do not
                # slide the reset by another default hour on every overlapping failure.
                deadline = max(current.deadline, now + provider_reset_delay(exc, now))
                recheck = max(current.recheck_at, now + _quiet_delay(exc))
                if not current.probing and (deadline, recheck) == (current.deadline, current.recheck_at):
                    return current, False
                delay = max(current.delay, deadline - now)
            else:
                deadline, delay, recheck = row.deadline, row.delay, row.recheck_at
            # 两条分支都进入同一额度窗口，保留首故障时间并使旧探测失效。
            row = Outage(current.since, deadline, delay, kind, probing=False, recheck_at=recheck)
        elif len(_windows) >= _MAX_ROUTES:
            victim = next(k for k in _windows if k not in _inflight)
            del _windows[victim]
        _windows[key] = row
        return row, current is None or current.kind != kind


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


def check(key, now, probe, submit, *, quota_probe=None):
    """One due reader owns one probe. Others leave the durable source pending; nobody waits."""
    with _guard:
        row = _windows.get(key)
        if not row:
            return None
        _windows.move_to_end(key)
        early = now < row.deadline
        if early and (row.kind != "quota" or quota_probe is None or now < row.recheck_at):
            return row
        if (not early and probe is None) or key in _inflight or len(_inflight) >= _MAX_PROBES:
            return row
        claim = _windows[key] = replace(row, probing=True)
        _inflight[key] = id(claim)
    started = time.monotonic()

    def finish(next_row, observed=now, quiet=0.0):
        with _guard:
            if _inflight.get(key) != id(claim):
                return
            del _inflight[key]
            latest = _windows.get(key)
            if latest is claim:
                if next_row is None:
                    del _windows[key]
                else:
                    _windows[key] = next_row
            elif early and latest and latest.kind == "quota":
                # A newer refusal wins, but cannot override an explicit quiet period.
                _windows[key] = replace(
                    latest, deadline=max(latest.deadline, observed + quiet) if quiet else latest.deadline,
                    recheck_at=max(latest.recheck_at, observed + max(_QUOTA_RECHECK_SECONDS, quiet)),
                )

    def run():
        success = False
        error = None
        try:
            if current(key) is claim:
                success = quota_probe() if early else probe()
        except Exception as exc:  # Configuration change or bad output does not prove recovery.
            error = exc
        finally:
            observed = now + (time.monotonic() - started)
            if early:
                # An unknown status is not a short transient failure. Keep the provider
                # reset, extend only from explicit hints, and pace from completion.
                quiet = _quiet_delay(error)
                reset = provider_reset_delay(error, observed) if isinstance(error, ProviderQuotaExhaustedError) else 0.0
                hint = max(quiet, reset)
                next_row = replace(row, deadline=max(row.deadline, observed + hint) if hint else row.deadline,
                                   recheck_at=observed + max(_QUOTA_RECHECK_SECONDS, quiet))
                finish(None if success is True else next_row, observed, quiet)
            else:
                finish_after_reset(success, error, observed)

    def finish_after_reset(success, error, observed):
        kind = failure_kind(error) if error else ""
        if success is None or error is not None and not kind:
            # Local admission/configuration issues are not another upstream failure.
            finish(replace(row, deadline=observed + 30.0))
        else:
            finish(None if success else _new_window(kind or row.kind, error, observed, row))

    try:
        submit(run)
    except Exception:
        finish(replace(row, recheck_at=now + _QUOTA_RECHECK_SECONDS) if early
               else replace(row, deadline=now + 30.0))
    return claim
