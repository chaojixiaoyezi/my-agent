"""Request-local, content-free provider retry facts. No endpoints, credentials, messages or headers."""
from __future__ import annotations

import logging
import re
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .errors import ProviderTimeoutError

_log = logging.getLogger(__name__)
# Profile ids can be catalog UUIDs. Model ids may have an organization prefix
# and decimal versions; dots followed by a DNS label are not model versions.
_LABEL = re.compile(r"(?:shared:)?[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)?(?:\.[0-9][A-Za-z0-9_+-]*)*")
_CODE = re.compile(r"[0-9]{1,9}|[a-zA-Z][a-zA-Z0-9_-]{0,62}")
_PRIVATE = re.compile(r"sk[-_]|bearer|secret|private|password|api[_-]?key|[0-9a-f]{32}|[a-z0-9]{40}", re.I)


def _label(value, key=""):
    if (not isinstance(value, str) or len(value) > 96 or not _LABEL.fullmatch(value)
            or _PRIVATE.search(value) or (isinstance(key, str) and key and key in value)):
        return "-"
    return value


def backend_profile(backend):
    config = getattr(backend, "config", None)
    sources = getattr(config, "config_sources", None) or {}
    source = sources.get("model_name") if isinstance(sources, dict) else None
    profile = source.get("profile_id") if isinstance(source, dict) else None
    return profile if isinstance(profile, str) and profile else getattr(backend, "name", "")


def request_route(request):
    if request is None:
        trace = _TRACE.get()
        return trace.route if trace else ("-", "-")
    key = getattr(request, "api_key", "")
    payload = getattr(request, "payload", None)
    return (_label(getattr(request, "retry_profile", ""), key),
            _label(payload.get("model") if isinstance(payload, dict) else None, key))


@dataclass(slots=True)
class _Trace:
    route: tuple[str, str] = ("-", "-")
    key_hash: int | None = None


_TRACE = ContextVar("provider_retry_diagnostic_route", default=None)


@contextmanager
def trace_attempt(previous=None):
    # As with the retry scope, a copied worker context shares this single
    # attempt. Never keep the request object in the logical retry context.
    # A shared-backoff reservation may fail before a new transport even exists.
    trace = _Trace(previous.route, previous.key_hash) if previous else _Trace()
    token = _TRACE.set(trace)
    try:
        yield trace
    finally:
        _TRACE.reset(token)


def note_route(request):
    trace = _TRACE.get()
    if trace is not None:
        trace.route = request_route(request)
        key = getattr(request, "api_key", "")
        trace.key_hash = hash(key) if isinstance(key, str) else None


def _code(payload, key=""):
    if not isinstance(payload, dict):
        return "-"
    for node in (payload.get("error"), payload.get("base_resp"), payload):
        if not isinstance(node, dict):
            continue
        for field in ("code", "error_code", "status_code", "type"):
            value = node.get(field)
            if type(value) is int and 0 <= value < 10**9:
                return str(value)
            if (isinstance(value, str) and _CODE.fullmatch(value) and not _PRIVATE.search(value)
                    and not (key and key in value) and value != "error"):
                return value
    return "-"


def _cause(error):
    # The transport wraps SSLEOFError in URLError and a typed transient.
    # Never infer a cause by looking at exception text.
    cause = error
    for _ in range(5):
        if isinstance(cause, ssl.SSLEOFError):
            return "SSLEOFError"
        reason = getattr(cause, "reason", None)
        cause = reason if isinstance(reason, BaseException) else getattr(cause, "__cause__", None)
        if cause is None:
            break
    return _label(type(error).__name__)


def _details(error):
    details = getattr(error, "details", None)
    return details if isinstance(details, dict) else {}


def _recordable_code(details, explicit, *, code="-", legacy=None, key_hash=None):
    if code == "-":
        code = _code(details.get("provider_error"))
    if code == "-":
        code = _code({"code": explicit or details.get("error_code"), "error_code": legacy})
    return "-" if hash(code) == key_hash else code


def failure_code_from_diagnostics(error, *, explicit, legacy):
    """失败账本复用退避诊断的脱敏和原因类型，不读取错误正文。"""
    trace = _TRACE.get()
    code = _recordable_code(_details(error), explicit, legacy=legacy,
                            key_hash=trace.key_hash if trace is not None else None)
    return _cause(error) if code == "-" else code


def retry_facts(route, error, attempt, wait, *, status=None, code="-", key_hash=None):
    if not isinstance(route, tuple) or len(route) != 2:
        route = ("-", "-")
    details = _details(error)
    # absent: 瞬时供应商错误可只携带 details；没有属性并不表示读取失败。
    code = _recordable_code(details, getattr(error, "error_code", None), code=code, key_hash=key_hash)
    status = (status or getattr(error, "status_code", None) or details.get("status_code")
              or getattr(error, "last_http_status", None))
    return {
        "provider": _label(route[0]), "model": _label(route[1]),
        "http_status": status if type(status) is int and 100 <= status <= 599 else None,
        "error_type": _cause(error), "error_code": code,
        "stage": error.stage if isinstance(error, ProviderTimeoutError) and error.stage in error._KNOWN_STAGES else "-",
        "attempt": attempt, "wait_s": max(0.0, float(wait)),
    }


def transport_retry(request, error, attempt, wait, *, status=None, payload=None):
    key = getattr(request, "api_key", "")
    code = _code(payload, key if isinstance(key, str) else "")
    facts = retry_facts(request_route(request), error, attempt, wait, status=status, code=code,
                        key_hash=hash(key) if isinstance(key, str) else None)
    _log.warning(
        "PROVIDER_TRANSPORT_RETRY provider=%s model=%s http_status=%s error_type=%s error_code=%s "
        "stage=%s attempt=%d wait_s=%.3f",
        facts["provider"], facts["model"], facts["http_status"] or "-", facts["error_type"],
        facts["error_code"], facts["stage"], facts["attempt"], facts["wait_s"],
        extra={"provider_retry": facts},
    )
    return {"provider_retry": facts}
