# LLM: HTTP 唯一传输入口维护请求局部期限、公平物理 lease、重试、中断与发送许可；联合 queue/strict_request/send_gate 回归。
# 模块用途: 统一模型 HTTP 请求和错误分类；排队不计物理尝试，响应关闭归还名额，保留原请求字节和流式空闲语义。
from __future__ import annotations

import errno
import http.client
import io
import ipaddress
import json
import logging
import math
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

from ..common import hot_json
from ..common.fast_dataclass import fast_frozen
from ..concurrency.daemon_executor import DeferredCall, SharedDeferredCalls
from ..concurrency.retry import apply_retry_jitter
from ..contracts.diagnostics import redact_diagnostic_text
from . import keepalive_transport
from .errors import (
    ProviderConnectionError,
    ProviderContextWindowError,
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from .gateway_request_limits import (
    decode_response_json,
    read_response_body,
    remaining_deadline_seconds,
    stdlib_response_socket,
    stream_deadline_phase,
    validate_request_limits,
)
from .keepalive_transport import (
    drain_completed_response,
    has_pooled_lease,
    keepalive_target,
    pooled_urlopen,
    release_pooled_response,
)
from .provider_backoff import (
    check_current_provider_retry_start,
    finish_provider_transport_failure,
    mark_provider_transport_started,
    note_provider_endpoint,
    note_provider_transport_failure_time,
    provider_attempt_controls_transport_retries,
    provider_first_event_callback,
    provider_transport_scope,
)
from .provider_quota_status import quiet_delay, status_healthy, status_origin
from .request_scope import ProviderLease, acquire_provider_request, release_provider_response
from .retry_diagnostics import note_route, request_route, transport_retry
from .transport_timing import (
    PROGRESS_STATUS,
    AttemptTiming,
    finish_body_read,
    instrument_connection,
)

_RETRYABLE_HTTP_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529, 530})
_RETRYABLE_HTTP_DELAYS_SECONDS = (2.0, 5.0, 15.0)
# 默认 Retry-After 等待上限 120 秒：未传请求级配置时按此值封顶。
_MAX_RETRY_AFTER_SECONDS = 120.0
_NETWORK_IO_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    http.client.IncompleteRead,
    http.client.BadStatusLine,
)
_TRANSIENT_HTTP_CLIENT_EXCEPTIONS = (
    http.client.IncompleteRead,
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
)
_TRANSIENT_SSL_EXCEPTIONS = (
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)
_RETRYABLE_NETWORK_ERROR_MARKERS = frozenset(
    {
        "unexpected_eof",
        "unexpected eof",
        "eof occurred",
        "remote end closed",
        "remote disconnected",
        "tunnel connection failed",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "connection reset",
        "connection aborted",
        "broken pipe",
        "temporarily unavailable",
    }
)
# 建连/发送阶段描述连接或网络路径瞬时状态的 errno（按名字取，平台没有的跳过）；只认数值，不读错误正文。
# EINVAL：macOS 上连接刚建立就被对端重置后，http.client 紧接着 setsockopt(TCP_NODELAY) 会报 EINVAL
# （2026-11-27 60 路压测 w56：两条隧道同秒断开，126 轮工具的长任务被当成"配置错误"直接终止）。
_TRANSIENT_SOCKET_ERRNOS = frozenset(
    value for value in (
        getattr(errno, "EINVAL", None), getattr(errno, "ECONNRESET", None),
        getattr(errno, "ECONNABORTED", None), getattr(errno, "EPIPE", None),
        getattr(errno, "ENOTCONN", None), getattr(errno, "ENETRESET", None),
        getattr(errno, "EHOSTUNREACH", None), getattr(errno, "ENETUNREACH", None),
        getattr(errno, "ENETDOWN", None), getattr(errno, "EHOSTDOWN", None),
    ) if isinstance(value, int)
)
_CONTEXT_WINDOW_HTTP_STATUS_CODES = frozenset({400, 413, 422})
_CONTEXT_WINDOW_ERROR_MARKERS = frozenset(
    {
        "context length",
        "context_length",
        "context window",
        "context_window",
        "maximum context",
        "max context",
        "longer than the maximum model length",
        "available context size",
        "context size",
        "tokens) exceeds the maximum allowed length",
        "input too long",
        "prompt too long",
        "too many tokens",
        "token limit",
    }
)
_HARD_QUOTA_ERROR_CODES = frozenset(
    {
        "billing_hard_limit_reached",
        "credits_depleted",
        "insufficient_quota",
        "quota_exceeded",
        "token_plan_exhausted",
        "usage_limit_reached",
        "usage_not_included",
    }
)
_PROVIDER_ERROR_CODE_KEYS = frozenset({"code", "error_code", "reason", "status", "type"})
# 仅明确的能力拒绝码与格式字段组合才允许本地分析步骤降级；schema内容非法不在此列。
_RESPONSE_FORMAT_PARAMS = frozenset({
    'response_format', 'response_format.type', 'response_format.json_schema', 'json_schema',
})
_RESPONSE_FORMAT_CAPABILITY_CODES = frozenset({'unsupported_parameter', 'unsupported_value'})
_RESPONSE_FORMAT_ERROR_CODES = frozenset({
    'response_format_unavailable', 'response_format_not_supported',
    'json_schema_unavailable', 'json_schema_not_supported',
})
# 来源：v13 Part A Issue #47 原始结构化错误体；完整精确协议标记，不做自然语言子串推断。
_RESPONSE_FORMAT_ERROR_MESSAGES = frozenset({
    'Upstream request failed: [invalid_request_error] This response_format type is unavailable now',
})
# 429 错误体里供应商声明的限额窗口（真机 2026-09-29：metadata.limitName="weekly"）。窗口超过一小时，
# 回合内重试（默认合计约 6 分钟）和后台供应退避（封顶 15 分钟）都等不到重置，按额度用完处理；
# 一小时及以内或认不出的写法，保持原来的瞬时限流默认。
_LONG_QUOTA_WINDOW_SECONDS = 3600.0
# 只认描述限额本身的键（归一化为小写字母数字后比较），其它键上的时间词不参与判定。
_QUOTA_WINDOW_KEYS = frozenset(
    {"limitname", "limitwindow", "limitperiod", "quotawindow", "quotaperiod", "ratelimitwindow", "window"}
)
# 单字母单位（5h、7d）必须紧跟数字；数字也可以是前一个词（5_hour）。
_QUOTA_WINDOW_TOKEN = re.compile(
    r"(?P<count>\d+(?:\.\d+)?)?"
    r"(?P<unit>minutes?|minutely|mins?|hours?|hourly|hrs?|days?|daily|weeks?|weekly"
    r"|months?|monthly|years?|yearly|annual|[mhdw])"
)
_QUOTA_WINDOW_UNIT_SECONDS = {"m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}
_HTTP_ERROR_DETAIL_ATTR = "_my_agent_provider_error_detail"
# 调试转储清洗正文的扫描窗口（字符）：先在这一段里清洗再截到 4000 字，避免无界正文让清洗变慢。
_DUMP_SCAN_CHARS = 16_000
# 本次物理尝试的分段计时器挂在该尝试自己的 urllib Request 上，_gateway_urlopen 的调用形状不变。
_ATTEMPT_TIMING_ATTR = "_my_agent_attempt_timing"
_PROVIDER_ATTEMPT_OBSERVER = threading.local()
_POST_TTFT_WALL_CLOCK_STAGE = "post_ttft_wall_clock"
_logger = logging.getLogger(__name__)


# LLM: 仅表示首条有效 SSE 事件后达到配置的 model_call_max_seconds 墙钟上限；不继承 ProviderTransientError，
#   绝不触发共享供应商退避/熔断，也不应被外层网络异常兜底吞并；由 HttpBackend 收口成协议标准 length。
# 类用途: 在传输层与 HTTP 后端之间传递首包后墙钟到期信号，并经中止路径立即释放连接与物理并发名额。
class PostTtftStreamBudgetExpired(RuntimeError):
    """Raised when a streaming call exceeds its configured post-TTFT wall-clock limit."""

    def __init__(self, *, elapsed_seconds: float, max_seconds: float) -> None:
        self.elapsed_seconds = max(0.0, float(elapsed_seconds))
        self.max_seconds = max(0.0, float(max_seconds))
        RuntimeError.__init__(
            self,
            f"模型接口流式首包后墙钟已达上限: elapsed={self.elapsed_seconds:.2f}s max_seconds={self.max_seconds:g}s"
        )


# LLM: 不可变信封独占本请求期限/重试/大小策略；None 保持原生成合同，显式零重试不可被任何传输层重试放大。
# 类用途: 保存一次 provider HTTP 请求、可选物理并发上限及严格限制，OAuth/决策仍可禁止重定向。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayRequest:
    """Immutable request envelope for one provider HTTP call."""

    api_base: str
    api_key: str
    path: str
    payload: dict[str, Any]
    headers: dict[str, str]
    timeout: float
    connect_timeout: float = 10.0
    # 首个 SSE data 可以包含排队和长 prompt prefill，预算与后续事件空闲分开。
    # None 表示沿用 timeout；该字段只影响当前请求，不能修改共享 backend。
    first_event_timeout: float | None = None
    allow_redirects: bool = True
    deadline: float | None = None
    max_retries: int | None = None
    # 空序列沿用锚点退避，显式序列只属于这一请求，不改变严格零重试。
    retry_backoff_seconds: tuple[float, ...] = ()
    max_response_bytes: int | None = None
    # 长连接池（keepalive_transport.KeepAlivePool）：存在时复用已建好的连接，只允许零重试、禁止重定向、有绝对期限的严格请求；
    # None 保持原 urllib 路径（每次新建连接、Connection: close），字节与行为不变。
    connection_pool: Any | None = field(default=None, repr=False, compare=False)
    # 只限制物理在途请求；0 保留原路径，无排队锁等待。
    provider_max_concurrent_requests: int = 0
    # Optional host-owned Responses routing observer; None preserves every other protocol's HTTP behavior and bytes.
    response_headers_observer: Any | None = field(default=None, repr=False, compare=False)
    backoff_profile: str = field(default="", repr=False, compare=False)
    # 可选的首条有效 SSE 事件后墙钟上限（秒）；None 表示关闭，仅首包后起算且不随后续帧续期。
    post_ttft_max_seconds: float | None = None
    # 从 AgentConfig 注入的 Retry-After 上限与独立抖动比例；裸信封保持零抖动兼容既有确定性单测。
    retry_after_max_seconds: float = _MAX_RETRY_AFTER_SECONDS
    retry_jitter_ratio: float = 0.0
    retry_profile: str = field(default="", repr=False, compare=False)

    # LLM: 新限制在信封创建时校验，不修改共享 backend 或普通请求默认值；校验失败不产生网络副作用。
    # 许可请求另须零重试、禁止重定向且有绝对期限，由同一校验入口拒绝。
    # 函数用途: 拒绝非法绝对期限、重试计数、响应上限或不完整的发送许可请求。
    def __post_init__(self) -> None:
        validate_request_limits(self)
        post_ttft = self.post_ttft_max_seconds
        if post_ttft is not None:
            try:
                valid = (
                    not isinstance(post_ttft, bool)
                    and isinstance(post_ttft, (int, float))
                    and math.isfinite(post_ttft)
                    and float(post_ttft) > 0
                )
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("post_ttft_max_seconds 必须是大于 0 的有限数值")
        for attr, raw_val in (
            ("retry_after_max_seconds", self.retry_after_max_seconds),
            ("retry_jitter_ratio", self.retry_jitter_ratio),
        ):
            try:
                valid = (
                    not isinstance(raw_val, bool)
                    and isinstance(raw_val, (int, float))
                    and math.isfinite(raw_val)
                    and float(raw_val) >= 0.0
                )
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"{attr} 必须是大于等于 0 的有限数值")

    @property
    def url(self) -> str:
        """Return the final endpoint after joining provider base URL and API path."""
        return self.api_base + self.path


_PROVIDER_ATTEMPT_ADMISSION: ContextVar[Callable[[dict[str, object]], None] | None] = ContextVar(
    "provider_attempt_admission", default=None,
)


@contextmanager
def provider_attempt_admission(callback: Callable[[dict[str, object]], None]) -> Iterator[None]:
    """为本次辅助调用绑定物理发送准入；拒绝直接传播给请求所有者。"""
    binding = _PROVIDER_ATTEMPT_ADMISSION.set(callback)
    try:
        yield
    finally:
        _PROVIDER_ATTEMPT_ADMISSION.reset(binding)


class SubmittedResponseLost(RuntimeError):
    """压缩后的业务正文已写完，但没有确认的供应商回执。"""

    provider_retry_eligible = False


_EXPECT_SUBMITTED_RECEIPT: ContextVar[bool] = ContextVar("expect_submitted_receipt", default=False)


@contextmanager
def submitted_response_receipt() -> Iterator[None]:
    binding = _EXPECT_SUBMITTED_RECEIPT.set(True)
    try:
        yield
    finally:
        _EXPECT_SUBMITTED_RECEIPT.reset(binding)


def _raise_if_submitted_response_lost(error: BaseException) -> None:
    if _EXPECT_SUBMITTED_RECEIPT.get():
        raise SubmittedResponseLost("业务请求体已写完，读取供应商回执时连接中断") from error


def has_provider_attempt_admission() -> bool:
    return _PROVIDER_ATTEMPT_ADMISSION.get() is not None


def _admit_provider_attempt(event: dict[str, object]) -> None:
    admit = _PROVIDER_ATTEMPT_ADMISSION.get()
    if admit is not None:
        admit(event)


# LLM: 观测开关仅作用当前 provider 线程；退出恢复嵌套作用域，不修改共享模型配置。
#   transport_timing=True 时每次尝试另发 status=progress 的分段计时事件，并在尝试事件上附 transport 快照；只量不改发送。
# 函数用途: 绑定 HTTP 尝试观察者，可附加无正文的请求前缀摘要与网络分段计时。
@contextmanager
def provider_attempt_observer(
    callback,
    *,
    cache_diagnostics: bool = False,
    transport_timing: bool = False,
    previous_message_count: int | None = None,
    system_components: tuple[tuple[str, str], ...] = (),
    components_unavailable_reason: str = "",
):
    """Observe physical inference HTTP attempts in the current provider thread."""

    previous = getattr(_PROVIDER_ATTEMPT_OBSERVER, "callback", None)
    previous_components = getattr(_PROVIDER_ATTEMPT_OBSERVER, "system_components", ())
    previous_reason = getattr(_PROVIDER_ATTEMPT_OBSERVER, "components_unavailable_reason", "")
    _PROVIDER_ATTEMPT_OBSERVER.system_components = tuple(system_components or ())
    _PROVIDER_ATTEMPT_OBSERVER.components_unavailable_reason = str(components_unavailable_reason or "")
    previous_diagnostics = getattr(_PROVIDER_ATTEMPT_OBSERVER, "cache_diagnostics", False)
    previous_timing = getattr(_PROVIDER_ATTEMPT_OBSERVER, "transport_timing", False)
    previous_prev_count = getattr(_PROVIDER_ATTEMPT_OBSERVER, "previous_message_count", None)
    _PROVIDER_ATTEMPT_OBSERVER.cache_diagnostics = cache_diagnostics
    _PROVIDER_ATTEMPT_OBSERVER.transport_timing = transport_timing
    _PROVIDER_ATTEMPT_OBSERVER.previous_message_count = previous_message_count
    _PROVIDER_ATTEMPT_OBSERVER.callback = callback
    try:
        yield
    finally:
        _PROVIDER_ATTEMPT_OBSERVER.system_components = previous_components
        _PROVIDER_ATTEMPT_OBSERVER.components_unavailable_reason = previous_reason
        _PROVIDER_ATTEMPT_OBSERVER.cache_diagnostics = previous_diagnostics
        _PROVIDER_ATTEMPT_OBSERVER.transport_timing = previous_timing
        if previous_prev_count is None:
            try:
                delattr(_PROVIDER_ATTEMPT_OBSERVER, "previous_message_count")
            except AttributeError:
                pass
        else:
            _PROVIDER_ATTEMPT_OBSERVER.previous_message_count = previous_prev_count
        if previous is None:
            try:
                delattr(_PROVIDER_ATTEMPT_OBSERVER, "callback")
            except AttributeError:
                pass
        else:
            _PROVIDER_ATTEMPT_OBSERVER.callback = previous


# 函数用途: 读取当前 provider 线程观察者携带的上一轮请求消息条数，供精确边界检查点使用。
def current_observer_previous_message_count() -> int | None:
    value = getattr(_PROVIDER_ATTEMPT_OBSERVER, "previous_message_count", None)
    return value if type(value) is int and value > 0 else None


# 函数用途: 读取当前 provider 线程观察者携带的稳定前缀组件摘要（RF-W5，供 request_surface.v3）。
def current_observer_system_components() -> tuple[tuple[str, str], ...]:
    value = getattr(_PROVIDER_ATTEMPT_OBSERVER, "system_components", ())
    return value if isinstance(value, tuple) else ()


# 函数用途: 读取当前观察者记下的组件摘要缺失原因（S1-6 V2-W10），由 request_surface 按白名单收下。
def current_observer_components_unavailable_reason() -> str:
    value = getattr(_PROVIDER_ATTEMPT_OBSERVER, "components_unavailable_reason", "")
    return value if isinstance(value, str) else ""


# LLM: timing 只在观察者开启分段计时时非空，事件附当前快照；回调异常一律吞掉，观测永远不能改变请求结果。
# 函数用途: 把一次 HTTP 尝试事件交给当前线程的观察者。
def _emit_provider_attempt(event: dict[str, object], timing: AttemptTiming | None = None) -> None:
    callback = getattr(_PROVIDER_ATTEMPT_OBSERVER, "callback", None)
    if not callable(callback):
        return
    if timing is not None:
        event = {**event, "transport": timing.snapshot()}
    try:
        callback(dict(event))
    except Exception:
        # Observability must never alter the provider request outcome.
        return


# LLM: Non-streaming POST owns one body read; truncated HTTP bodies become typed transient errors for the existing model retry, never partial JSON success.
# 函数用途: 发送非流式 JSON 请求；停止时关闭响应，断流时交回现有恢复链，不把半截正文当成功。
# LLM: 真机证据(2026-09-11 四路复刻验收): 上游在持续并发下会返回既无 type/code 也无 message 的
# 空洞 400（body 形如 {"object":"error","model":"..."}），同一份 payload 稍后重放即成功，
# 属于供应商侧瞬时拒绝而不是"请求被永久拒绝"。此前该错误直接终结子代理，41 个子代理里 9 个因此死亡、
# 父代理整轮卡住。这里只对这一种客观形状做**有界**重试：最多一次，且必须同时满足
# ①HTTP 400 ②body 里没有 message/type/code 三个定位字段 ③没有任何工具已在本轮执行。
# 不改变其它 400 的"不重试"语义，不重试未知错误，也不掩盖 typed 错误。
_UNLABELED_REJECTION_ATTEMPT_COUNT = 2


# 函数用途: 判断一次 400 是否属于"供应商没给任何定位信息的瞬时拒绝"。
def _is_unlabeled_provider_rejection(exc: urllib.error.HTTPError) -> bool:
    if int(getattr(exc, "code", 0) or 0) != 400:
        return False
    try:
        payload = _provider_error_payload(_http_error_detail(exc))
    except InterruptedError:
        raise
    except Exception:
        return False
    if not isinstance(payload, dict) or not payload:
        return False
    # 供应商两种真实形状都要认：顶层空洞（{"object","model"}）与嵌套 error 对象。
    nested = payload.get("error")
    scopes = [payload, nested] if isinstance(nested, dict) else [payload]
    for scope in scopes:
        if any(str(scope.get(key) or "").strip() for key in ("message", "type", "code")):
            return False
    return True


# 函数用途: 对"无定位信息的 400"做一次有界重试，其它异常原样抛出。
def _retry_unlabeled_rejection(operation, *, request=None):
    last: urllib.error.HTTPError | None = None
    for attempt in range(_UNLABELED_REJECTION_ATTEMPT_COUNT):
        try:
            return operation()
        except urllib.error.HTTPError as exc:
            _dump_provider_rejection(exc)
            last = exc
            if not _is_unlabeled_provider_rejection(exc) or attempt + 1 >= _UNLABELED_REJECTION_ATTEMPT_COUNT:
                raise _runtime_http_error(exc) from exc
            transport_retry(request, exc, attempt + 1, 0.0, status=400)
    raise _runtime_http_error(last) from last  # pragma: no cover - 循环内必已 raise


# LLM: 严格请求从发送前到 JSON 解析后共享绝对 deadline；普通请求保留原两层重试，显式重试只在 open 单层计数。
# 函数用途: 发送并完整解析非流式 JSON，超限/到期拒绝半份或迟到结果，关闭响应后沿原错误类型返回。
def post_json(request: GatewayRequest) -> dict[str, Any]:
    """POST JSON and normalize provider/network failures into typed exceptions."""
    with provider_transport_scope():
        return _post_json(request)


def _post_json(request: GatewayRequest) -> dict[str, Any]:
    _require_api_key(request.api_key)
    remaining_deadline_seconds(request.deadline)

    # LLM: 读取只使用原响应 guard 和同一绝对期限；取消关闭连接但不赋予传输层任何业务提交权。
    #   正文完整读完才结束分段计时的读正文阶段（未开启计时时 finish_body_read 原样返回）。
    # 函数用途: 完成一次有界 HTTP 正文读取，所有出口释放当前响应。
    def _once() -> bytes:
        with _gateway_response_scope(_open_gateway_request(request), submitted_result=True) as (resp, response_guard):
            with _provider_interrupt_callback(response_guard.cancel):
                try:
                    with _request_deadline_scope(request, response_guard):
                        body = finish_body_read(resp, read_response_body(resp, request))
                except _NETWORK_IO_ERRORS as exc:
                    if response_guard.cancelled:
                        raise InterruptedError("模型接口请求已被用户停止") from exc
                    raise
                # 停止关 socket 也可能让读取以正常 EOF 返回：解码前在结束边界裁决，不把截断正文报成解析错误。
                if response_guard.settle_completion():
                    raise InterruptedError("模型接口请求已被用户停止")
                return body

    try:
        raw = _retry_unlabeled_rejection(_once, request=request) if request.max_retries is None else _once()
    except InterruptedError:
        raise
    except urllib.error.HTTPError as exc:
        _dump_provider_rejection(exc)
        raise _runtime_http_error(exc) from exc
    except _NETWORK_IO_ERRORS as exc:
        if _provider_is_interrupted():
            raise InterruptedError("模型接口请求已被用户停止") from exc
        raise _runtime_network_error(exc, request) from exc
    # 严格解码沿原 strict_json，解析错误仍归一为 ProviderResponseError，不把坏响应当任务 bug。
    try:
        return decode_response_json(raw, request)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise _runtime_decode_error(exc, request) from exc


# One tiny metadata response and a short absolute deadline, including admission and reads.
_STATUS_TIMEOUT_SECONDS = 3.0
_STATUS_MAX_BYTES = 64 * 1024


def _check_quota_quiet(headers, data, status):
    # Project only explicit wait guidance from the metadata response.
    quiet = quiet_delay(retry_after_seconds_from_headers(headers), data)
    if quiet or status != 200:
        refusal = ProviderTransientError("quota status unavailable", status_code=status)
        refusal.provider_retry_after_seconds = quiet
        raise refusal from None


def quota_available(config):
    """Check only the approved, read-only plan resource of this exact route. Never issue a generation."""
    origin = status_origin(config)
    if not origin:
        return None
    request = GatewayRequest(
        api_base=origin, api_key=config.api_key, path="/v1/token_plan/remains", payload={},
        headers={"Authorization": "Bearer " + config.api_key, "Accept": "application/json", "Cache-Control": "no-cache"},
        allow_redirects=False, timeout=_STATUS_TIMEOUT_SECONDS, connect_timeout=_STATUS_TIMEOUT_SECONDS,
        deadline=time.monotonic() + _STATUS_TIMEOUT_SECONDS, max_response_bytes=_STATUS_MAX_BYTES, max_retries=0,
        provider_max_concurrent_requests=getattr(config, "provider_max_concurrent_requests", 0),
    )
    req = urllib.request.Request(request.url, method="GET", headers=request.headers)
    try:
        # Reuse gateway admission, cancellation and response lifetime. No rejection dumps.
        with _gateway_response_scope(_gateway_urlopen(req, request, read_error_body=True)) as (response, guard):
            if response.status != 200 or response.geturl() != request.url:
                return False
            with _provider_interrupt_callback(guard.cancel), _request_deadline_scope(request, guard):
                data = decode_response_json(read_response_body(response, request), request)
            _check_quota_quiet(getattr(response, "headers", None), data, response.status)
            return not guard.settle_completion() and status_healthy(data, config.model_name)
    except urllib.error.HTTPError as exc:
        # A leased open already bounded and closed this body. An unleased one has not.
        try:
            _consume_http_error(exc, request, read_body=True)
        except InterruptedError:
            raise
        except Exception:
            _check_quota_quiet(exc.headers, {}, exc.code)
            raise
        _check_quota_quiet(exc.headers, _provider_error_payload(_http_error_detail(exc)), exc.code)


# LLM: Metadata GET shares the body-read error/interrupt boundary with inference but must not interpret incomplete HTTP bytes as capability evidence.
# 函数用途: 读取模型元数据；区分用户停止与响应断流，读取不完整时不返回错误的能力结论。
def get_json(request: GatewayRequest) -> dict[str, Any]:
    """GET provider metadata without turning discovery failure into a model run failure."""
    _require_api_key(request.api_key)
    req = urllib.request.Request(request.url, method="GET", headers=request.headers)
    try:
        with _gateway_response_scope(_gateway_urlopen(req, request)) as (resp, response_guard):
            with _provider_interrupt_callback(response_guard.cancel):
                try:
                    raw = resp.read()
                except _NETWORK_IO_ERRORS as exc:
                    if response_guard.cancelled:
                        raise InterruptedError("模型接口请求已被用户停止") from exc
                    raise
                if response_guard.settle_completion():
                    raise InterruptedError("模型接口请求已被用户停止")
    except InterruptedError:
        raise
    except urllib.error.HTTPError as exc:
        _consume_http_error(exc, request, read_body=True)
        _dump_provider_rejection(exc)
        raise _runtime_http_error(exc) from exc
    except _NETWORK_IO_ERRORS as exc:
        if _provider_is_interrupted():
            raise InterruptedError("模型接口请求已被用户停止") from exc
        raise _runtime_network_error(exc, request) from exc
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _runtime_decode_error(exc, request) from exc


def post_stream(
    request: GatewayRequest,
) -> list[str]:
    """POST a streaming request and collect SSE data lines."""
    return list(_post_stream_lines(request))


def post_stream_iter(
    request: GatewayRequest,
):
    """POST a streaming request and yield normalized SSE data lines."""
    yield from _post_stream_lines(request)


# LLM: SSE iterators share the typed body-read boundary; IncompleteRead must reach the existing model retry, while user cancellation remains a non-retryable interrupt.
# 函数用途: 统一 SSE 异常；把 HTTP 半途断流归到网络恢复，用户停止不进入重连。
def _post_stream_lines(request: GatewayRequest) -> Iterator[str]:
    """Shared streaming implementation used by list and iterator callers."""
    with provider_transport_scope():
        yield from _post_stream_lines_bound(request)


def _post_stream_lines_bound(request: GatewayRequest) -> Iterator[str]:
    request.payload["stream"] = True
    _require_api_key(request.api_key)
    try:
        yield from _stream_with_watchdog(request)
    except (InterruptedError, PostTtftStreamBudgetExpired):
        raise
    except urllib.error.HTTPError as exc:
        _dump_provider_rejection(exc)
        raise _runtime_http_error(exc) from exc
    except (*_NETWORK_IO_ERRORS, ValueError) as exc:
        if _provider_is_interrupted():
            raise InterruptedError("模型接口流式请求已被用户停止") from exc
        if _is_timeout_exception(exc):
            remaining_deadline_seconds(request.deadline)
            raise _stream_timeout_error(request, "first_event") from exc
        raise _runtime_network_error(exc, request) from exc


def _stream_effective_deadline_phase(
    idle_deadline: float,
    hard_deadline: float | None,
    post_ttft_deadline: float | None,
    idle_phase: str,
) -> tuple[float, str]:
    """合并滚动空闲、首包后固定墙钟与调用方总期限，返回最先到期的截止与来源阶段。"""
    deadline, stage = idle_deadline, idle_phase
    if post_ttft_deadline is not None and post_ttft_deadline <= deadline:
        deadline, stage = post_ttft_deadline, _POST_TTFT_WALL_CLOCK_STAGE
    return stream_deadline_phase(deadline, hard_deadline, stage)


def _watchdog_read_timeout_cap(watchdog: object, hard_deadline: float | None) -> float | None:
    """计算首包后固定墙钟与调用方总期限的剩余秒数上限；都未设时返回 None。"""
    post_ttft_deadline = getattr(watchdog, "post_ttft_deadline", None)
    candidates = [
        deadline
        for deadline in (post_ttft_deadline, hard_deadline)
        if isinstance(deadline, (int, float))
    ]
    if not candidates:
        return None
    return max(0.001, min(candidates) - time.monotonic())


def _stream_watchdog_timeout_error(
    request: GatewayRequest,
    watchdog: object,
    stage: str | None = None,
) -> ProviderTimeoutError | PostTtftStreamBudgetExpired:
    resolved_stage = stage if stage is not None else str(getattr(watchdog, "timeout_stage", "stream_idle"))
    if resolved_stage == _POST_TTFT_WALL_CLOCK_STAGE:
        max_seconds = float(request.post_ttft_max_seconds or 0.0)
        started_at = getattr(watchdog, "post_ttft_started_at", None)
        elapsed = max(0.0, time.monotonic() - started_at) if isinstance(started_at, (int, float)) else max_seconds
        return PostTtftStreamBudgetExpired(elapsed_seconds=elapsed, max_seconds=max_seconds)
    return _stream_timeout_error(request, resolved_stage)


# LLM: Valid SSE data resets rolling idle; teardown IncompleteRead preserves the watchdog's typed phase before outer transport normalization.
# 函数用途: 读取模型流并及时收回超时连接；因超时关闭产生的断流仍记真实超时阶段。
def _stream_with_watchdog(request: GatewayRequest) -> Iterator[str]:
    with _gateway_response_scope(_open_gateway_request(request), submitted_result=True) as (resp, response_guard):
        with _provider_interrupt_callback(response_guard.cancel):
            if _provider_is_interrupted():
                raise InterruptedError("模型接口流式请求已被用户停止")
            # 会话运行时 对每次 stream.next() 使用 idle timeout：首包可按 prompt
            # 大小给更长预算，首条有效 data 到达后统一回到常规空闲窗口。
            # 若配置了首包后墙钟上限（post_ttft_max_seconds），仅在首条有效 data 到达后固定起算。
            initial_deadline = getattr(resp, "_provider_first_event_deadline", None)
            if not isinstance(initial_deadline, (int, float)):
                initial_deadline = time.monotonic() + _stream_first_event_timeout(request)
            watchdog = _StreamIdleWatchdog(
                response_guard,
                request.timeout,
                idle_deadline=initial_deadline,
                # LLM: cabfix：只有调用方显式要了总期限（request.deadline）才有硬上限；
                #   主模型与旧调用方的 deadline 仍是 None，持续有效事件照旧不被总墙钟误杀。
                hard_deadline=request.deadline,
                post_ttft_max_seconds=request.post_ttft_max_seconds,
            )
            watchdog.start()

            confirm_first_event = [provider_first_event_callback()]

            # LLM: Only a valid SSE data record transitions the request from prefill budget to steady-state idle.
            #   首条有效 data 同时证明线路已恢复：若本次是半开探针，立即放行同线路其它调用（只调用一次，不进热路径）。
            # 函数用途: 首条及后续有效 data 到达时同时刷新 watchdog，并把 socket 切回常规空闲/剩余墙钟超时。
            def _touch_data_line() -> None:
                watchdog.touch()
                _set_response_read_timeout(
                    resp,
                    request.timeout,
                    max_seconds=_watchdog_read_timeout_cap(watchdog, request.deadline),
                )
                if confirm_first_event:
                    confirm_first_event.pop()()

            try:
                yield from _iter_sse_data_lines(
                    resp,
                    timeout=request.timeout,
                    url=request.url,
                    on_data_line=_touch_data_line,
                    initial_deadline=initial_deadline,
                    hard_deadline=request.deadline,
                    post_ttft_max_seconds=request.post_ttft_max_seconds,
                    first_event_timeout=_stream_first_event_timeout(request),
                )
                # 流结束前先裁决停止：停止关 socket 让读取以正常 EOF 结束时，不能当作完整流静默收尾。
                if response_guard.settle_completion():
                    raise InterruptedError("模型接口流式请求已被用户停止")
                if watchdog.timed_out:
                    raise _stream_watchdog_timeout_error(request, watchdog)
                remaining_deadline_seconds(request.deadline)
            except PostTtftStreamBudgetExpired as exc:
                if _provider_is_interrupted() or response_guard.cancelled:
                    raise InterruptedError("模型接口流式请求已被用户停止") from exc
                remaining_deadline_seconds(request.deadline)
                response_guard.interrupt()
                raise
            except (*_NETWORK_IO_ERRORS, ValueError) as exc:
                if _provider_is_interrupted() or response_guard.cancelled:
                    raise InterruptedError("模型接口流式请求已被用户停止") from exc
                if watchdog.timed_out:
                    raise _stream_watchdog_timeout_error(request, watchdog) from exc
                if _is_timeout_exception(exc):
                    remaining_deadline_seconds(request.deadline)
                    stage = watchdog.timeout_stage
                    if stage == _POST_TTFT_WALL_CLOCK_STAGE:
                        response_guard.interrupt()
                        raise _stream_watchdog_timeout_error(request, watchdog, stage) from exc
                    raise _stream_timeout_error(request, stage) from exc
                remaining_deadline_seconds(request.deadline)
                raise
            except AttributeError as exc:
                # ``HTTPResponse.close()`` may clear the buffered reader while
                # the owning thread is still unwinding ``readline()``.  That
                # reader then raises ``AttributeError`` even though the actual
                # event was our typed idle timeout or user interruption.
                # Reclassify only when the structured cancellation state proves
                # teardown caused it; a genuine provider/parser AttributeError
                # must remain visible as a programmer bug.
                if _provider_is_interrupted() or response_guard.cancelled:
                    raise InterruptedError("模型接口流式请求已被用户停止") from exc
                if watchdog.timed_out:
                    raise _stream_watchdog_timeout_error(request, watchdog) from exc
                raise
            finally:
                watchdog.cancel()


# 每条在途模型流的空闲/硬期限检查共用一条常驻延时线程（3.14t 下每流一条 Timer 线程既常驻又随创建次数涨 RSS）；
# 回调只 shutdown 当前 socket。响应所属传输执行可能阻塞的 close。
_STREAM_WATCHDOG_CALLS = SharedDeferredCalls("stream-idle-watchdog", resident=True)


# LLM: watchdog 只关闭当前 guard；SSE 有效 data 后滚动续期 idle，首包后固定墙钟只在首个有效 data 时冻结一次。
# 类用途: 共用网络等待计时器，分别执行流式空闲、首包后固定墙钟与显式非流式总期限合同。
class _StreamIdleWatchdog:
    """Close one blocked response only after the active phase's full idle interval."""

    # LLM: guard 属于当前响应或 open attempt；严格 JSON 不调用 touch，因此沿用同一个绝对期限而不滚动续期。
    # 函数用途: 建立共用传输 watchdog 的初始期限和清理状态，不在构造时启动计时。
    def __init__(
        self,
        response_guard: _GatewayResponseGuard | _GatewayOpenGuard,
        timeout: int | float,
        *,
        idle_deadline: float,
        hard_deadline: float | None = None,
        post_ttft_max_seconds: float | None = None,
    ) -> None:
        self._response_guard = response_guard
        self._timeout = _stream_deadline_offset(timeout)
        self._idle_deadline = idle_deadline
        # LLM: cabfix：可选的、**不可续期**的整次请求硬期限。idle_deadline 会被每个有效
        #   事件推迟（健康长流本该如此），hard_deadline 不会——它专门堵住"一直有有效事件
        #   就能无限续期"那条路径。None 保持原语义（主模型与旧调用方不设总时限）。
        self._hard_deadline = hard_deadline
        self._post_ttft_max_seconds = (
            float(post_ttft_max_seconds) if post_ttft_max_seconds is not None else None
        )
        self._post_ttft_started_at: float | None = None
        self._post_ttft_deadline: float | None = None
        self._lock = threading.Lock()
        self._timer: DeferredCall | None = None
        self._scheduled_deadline: float | None = None
        self._schedule_gen = 0
        self._cancelled = False
        self._timed_out = False
        self._timeout_stage: str | None = None
        self._seen_data = False

    def start(self) -> None:
        with self._lock:
            deadline, _ = self._deadline_phase_locked()
            self._schedule_locked(deadline - time.monotonic(), target_deadline=deadline)

    def _deadline_phase_locked(self) -> tuple[float, str]:
        phase = "stream_idle" if self._seen_data else "first_event"
        return _stream_effective_deadline_phase(
            self._idle_deadline,
            self._hard_deadline,
            self._post_ttft_deadline,
            phase,
        )

    # LLM: A touch is valid only for parsed SSE data and atomically switches the watchdog into rolling-idle phase.
    #   若首条有效事件把最早到期时间提前（例如长首包预算切到更短的首包后墙钟或空闲窗口），仅重排一次定时器。
    # 函数用途: 记录真实模型事件、首次冻结首包后墙钟截止并延长下一事件的空闲截止时间。
    def touch(self) -> None:
        old_timer: DeferredCall | None = None
        with self._lock:
            if self._cancelled:
                return
            now = time.monotonic()
            if not self._seen_data:
                self._seen_data = True
                if self._post_ttft_max_seconds is not None:
                    self._post_ttft_started_at = now
                    self._post_ttft_deadline = now + self._post_ttft_max_seconds
            self._idle_deadline = now + self._timeout
            deadline, _ = self._deadline_phase_locked()
            if self._scheduled_deadline is not None and deadline < self._scheduled_deadline:
                old_timer = self._timer
                self._schedule_locked(deadline - now, target_deadline=deadline)
        if old_timer is not None:
            old_timer.cancel()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._scheduled_deadline = None
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()

    @property
    def post_ttft_deadline(self) -> float | None:
        with self._lock:
            return self._post_ttft_deadline

    @property
    def post_ttft_started_at(self) -> float | None:
        with self._lock:
            return self._post_ttft_started_at

    @property
    def timed_out(self) -> bool:
        with self._lock:
            return self._timed_out

    # LLM: Stage is derived from typed data observation, never from exception text or elapsed-time guesses.
    # 函数用途: 告诉账本超时发生在首事件前、首包后固定墙钟、调用方总期限还是流空闲阶段。
    @property
    def timeout_stage(self) -> str:
        with self._lock:
            if self._timeout_stage is not None:
                return self._timeout_stage
            return self._deadline_phase_locked()[1]

    def _check(self, gen: int | None = None) -> None:
        with self._lock:
            if self._cancelled or (gen is not None and gen != self._schedule_gen):
                return
            now = time.monotonic()
            deadline, stage = self._deadline_phase_locked()
            remaining = deadline - now
            if remaining > 0:
                self._schedule_locked(remaining, target_deadline=deadline)
                return
            self._cancelled = True
            self._timed_out = True
            self._timeout_stage = stage
            self._timer = None
            self._scheduled_deadline = None
        interrupt = getattr(self._response_guard, "interrupt", self._response_guard.abort)
        interrupt()

    def _schedule_locked(self, delay: float, *, target_deadline: float) -> None:
        self._schedule_gen += 1
        gen = self._schedule_gen
        timer = DeferredCall(lambda: self._check(gen))
        self._timer = timer
        self._scheduled_deadline = target_deadline
        _STREAM_WATCHDOG_CALLS.start(timer, max(0.001, delay))


# LLM: Convert watchdog/parser phase into the closed timeout-stage vocabulary used by the model-call ledger.
#   第三个参数只承载诊断用的等待位置（TIMEOUT_WAIT_PHASES），绝不参与 stage 选择：
#   握手超时仍由调用方显式要求 stage="first_event"（修法 A 的回归规则），这里只额外标注 "handshake"。
# 函数用途: 为首事件、流空闲和握手超时生成一致的结构化超时异常与用户可读诊断。
def _stream_timeout_error(request: GatewayRequest, stage: str, wait_phase: str = "") -> ProviderTimeoutError:
    host = _sanitized_host(request.url) or _sanitized_host(request.api_base)
    if stage == "wall_clock":
        _log_stream_timeout("wall_clock", None, request, wait_phase)
        return ProviderTimeoutError(
            "模型接口请求总期限已耗尽",
            stage="wall_clock",
            details={"host": host, "stage": "wall_clock"},
        )
    if stage == "first_event":
        budget = _stream_first_event_timeout(request)
        _log_stream_timeout("first_event", budget, request, wait_phase)
        return ProviderTimeoutError(
            "模型接口等待首个流式事件超时: "
            f"first_event_timeout={budget:g}s url={request.url}",
            stage="first_event",
            wait_phase=wait_phase,
            details={
                "host": host,
                "timeout_seconds": budget,
                "stage": "first_event",
                **({"wait_phase": wait_phase} if wait_phase else {}),
            },
        )
    _log_stream_timeout("stream_idle", request.timeout, request, wait_phase)
    return ProviderTimeoutError(
        f"模型接口流式响应空闲超时: request_timeout={request.timeout}s url={request.url}",
        stage="stream_idle",
        wait_phase=wait_phase,
        details={
            "host": host,
            "timeout_seconds": request.timeout,
            "stage": "stream_idle",
            **({"wait_phase": wait_phase} if wait_phase else {}),
        },
    )


# LLM: 只写阶段、预算秒数、档案和模型名与等待位置，绝不写 URL 路径/查询串、提示词、响应正文、请求头或凭据；
#   网关未配 handler 时落到 stderr，由网关收进 gateway.log，运维据此看清一次长时间等待为何被掐断。
# 函数用途: 在抛出流式超时（首事件、流空闲、总期限）前打一行可 grep 的结构化 WARNING。
def _log_stream_timeout(stage: str, timeout_seconds: float | None, request: GatewayRequest | None, wait_phase: str = "") -> None:
    _logger.warning(
        "MODEL_STREAM_TIMEOUT stage=%s timeout_s=%s provider=%s model=%s wait_phase=%s",
        stage,
        "-" if timeout_seconds is None else f"{float(timeout_seconds):g}",
        *request_route(request),
        wait_phase if wait_phase and wait_phase in ProviderTimeoutError._KNOWN_WAIT_PHASES else "-",
    )


# LLM: 这个 guard 独占响应关闭锁，严格 JSON/SSE/用户取消共用，不能因迁出 socket helper 重建第二套关闭状态。
# 类用途: 串行化正常结束和中断关闭，避免标准库响应在并发 close 时产生竞态。
class _GatewayResponseGuard:
    """Serialize normal close, user cancellation, and idle-timeout teardown.

    CPython's ``HTTPResponse.close()`` checks ``self.fp`` and clears it in two
    separate operations.  Two concurrent close callers can both pass the
    check, after which one observes ``fp=None`` and raises
    ``AttributeError``.  Keep one response-owned lock around every close path
    instead of teaching higher layers to reinterpret that race.
    """

    def __init__(self, response: Any) -> None:
        self.response = response
        self._lock = threading.Lock()
        self._closed = False
        self._settled = False
        self.aborted = False
        self.cancelled = False

    # LLM: 只挂在停止回调上：先记下“本响应因用户/父任务停止而被关”，再唤醒读取。读线程据此把随后的断流判为用户停止，
    #   不再只靠读线程自己的中断标记（标记可能已被消费，或停止投递在另一线程/续体上）；否则一次主动取消会按传输失败
    #   计入端点熔断，把同节点其它新调用拦 60 s（2026-11-27 60 路压测：节点 1 客户端 cancel 后 20 s 出现
    #   consecutive_failures=2 的共享退避）。空闲/期限超时仍走 interrupt，不置此位。读方已在结束边界裁决完成
    #   （settle_completion）后到达的停止不再改判这份已完整读完的响应。
    # 函数用途: 以用户停止的名义关闭当前响应，并留下停止证明。
    def cancel(self) -> None:
        """用户停止关闭本响应，并留下可供读线程核对的停止证明。"""
        with self._lock:
            if self._settled:
                return
            self.cancelled = True
        self.interrupt()

    # LLM: 读方在正常读到 EOF / 流结束、解码或宣布完成之前调用：与 cancel 同锁原子地关闭停止窗口。停止先到时
    #   （关 socket 使读取以正常 EOF 返回）返回 True，由读方改抛用户停止；之后到达的停止不再改判已完成的响应。
    # 函数用途: 在响应结束边界裁决“用户停止”还是“真正完成”。
    def settle_completion(self) -> bool:
        with self._lock:
            self._settled = True
            return self.cancelled

    # LLM: 当前响应的关闭只走这个串行 guard；socket 获取与严格读取共用唯一 helper，不关闭其它请求资源。
    #   aborted 记下“被中断/到期/读失败中止过”，长连接收尾据此拒绝把这条连接放回池。
    # 中断线程只唤醒当前读操作；请求线程独占可能阻塞的响应关闭。
    def interrupt(self) -> None:
        """唤醒当前阻塞的读取，禁止该连接回到空闲池。"""
        with self._lock:
            self.aborted = True
            if self._closed:
                return
            transport = stdlib_response_socket(self.response)
            if transport is not None:
                try:
                    transport.shutdown(socket.SHUT_RDWR)
                except (OSError, ValueError):
                    pass

    def abort(self) -> None:
        """传输线程清理失败的响应。"""
        self.interrupt()
        try:
            self.close()
        except Exception:
            pass

    def close(self) -> None:
        """由响应所属传输执行可能阻塞的 close。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.response.close()


# LLM: 有池租约时先证明 EOF 再关闭；消费者停止可零等待读取尾部，异常或中止不归还连接，无池路径保持原收尾。
# 函数用途: 独占一次 provider 响应的生命周期，结束时关闭它并归还连接与排队资源。
@contextmanager
def _gateway_response_scope(response: Any, *, submitted_result: bool = False):
    """Own one provider response without invoking urllib's racy context exit."""
    guard = _GatewayResponseGuard(response)
    ending = "error"
    try:
        yield response, guard
        ending = "normal"
    except GeneratorExit:
        ending = "consumer_stopped"
        raise
    except (ConnectionResetError, TimeoutError, http.client.IncompleteRead, ProviderTimeoutError) as exc:
        if submitted_result:
            _raise_if_submitted_response_lost(exc)
        raise
    finally:
        body_complete = None
        if has_pooled_lease(response):
            body_complete = (not guard.aborted and ending != "error"
                             and drain_completed_response(response))
        try:
            guard.close()
        finally:
            _release_response_resources(response, guard.aborted, body_complete)


# LLM: 长连接归还和物理名额归还是独立资源；连接清理报错也不能泄漏本次名额。
# 函数用途: 按关闭前的 EOF 证明归还连接池资源，并无条件归还供应商物理请求名额。
def _release_response_resources(response: Any, aborted: bool, body_complete: bool | None = None) -> None:
    try:
        release_pooled_response(response, aborted=aborted, body_complete=body_complete)
    finally:
        release_provider_response(response)


# LLM: JSON open/正文共用既有 watchdog，取消只作用精确 guard；不等待清理线程，不宣称可以中止 DNS 或任意解析代码。
# 函数用途: 用不滚动的绝对期限关闭正在阻塞的连接，退出时取消计时并拒绝迟到结果。
@contextmanager
def _request_deadline_scope(request: GatewayRequest, guard: Any):
    if request.deadline is None:
        yield
        return
    remaining_deadline_seconds(request.deadline)
    watchdog = _StreamIdleWatchdog(guard, request.timeout, idle_deadline=request.deadline)
    watchdog.start()
    try:
        yield
    except SubmittedResponseLost:
        # 实测 1 秒总期限曾把已发未确认改成可重试超时，本机接收端收到两份业务 POST。
        raise
    except Exception:
        _check_gateway_deadline(request, guard)
        raise
    else:
        _check_gateway_deadline(request, guard)
    finally:
        watchdog.cancel()


# LLM: 计时器尚未获得调度也必须关闭到期连接；取消优先，由既有 guard 幂等处理与 timer 的关闭竞态。
# 函数用途: 在 HTTP 阶段退出时拒绝迟到结果并释放仍归当前请求所有的连接。
def _check_gateway_deadline(request: GatewayRequest, guard: Any) -> None:
    try:
        remaining_deadline_seconds(request.deadline)
    except (ProviderTimeoutError, InterruptedError):
        guard.abort()
        raise


# LLM: Keep the backend module importable while runtime_errors is initializing; resolve the higher-level interruption registry only when a request is active.
# 函数用途: 在真正发模型请求时才挂停止回调，避免后端与并发包在模块导入阶段互相引用。
@contextmanager
def _provider_interrupt_callback(callback):
    from ..concurrency.interrupt import register_interrupt_callback

    with register_interrupt_callback(callback):
        yield


# LLM: Provider transport reads the current execution thread's typed interruption state through a lazy dependency boundary.
# 函数用途: 判断当前模型请求是否已收到用户停止信号，同时保持后端模块没有初始化环。
def _provider_is_interrupted() -> bool:
    from ..concurrency.interrupt import is_interrupted

    return is_interrupted()


# LLM: 这是 POST JSON 线上正文的唯一编码器；普通请求字节必须与迁出前的 json.dumps(...).encode("utf-8") 完全相同，
#   决策实验的输入上界与发送许可摘要也只能复用它，不能另写紧凑编码冒充实际 wire 字节。
#   这里**不排序**：调用方给的键序就是线上字节（工具 JSON Schema 的属性顺序会进模型，
#   结构化输出 schema 的顺序会决定严格模式生成字段的先后）。历史重放的键序稳定性在下游
#   按子树规范化，不能在编码器里整包重排。
# 函数用途: 把请求载荷（或其中一段）编码成与实际发送一致的 UTF-8 JSON 字节，无网络副作用。
def gateway_request_body(payload: object) -> bytes:
    return hot_json.dumps(payload).encode("utf-8")


def _urllib_request(request: GatewayRequest) -> urllib.request.Request:
    """Build the urllib request without exposing shell/string transport paths."""
    headers = dict(request.headers or {})
    # Cloudflare 1010 拦截根因(真机实测):urllib 默认无 User-Agent 时,工具运行时.ai 等
    # Cloudflare 端点对无 UA 的脚本请求返回 403 error code:1010;带浏览器 UA 则 200。
    # 统一补 UA,兼容所有 Cloudflare 防护的 Anthropic 兼容端点。
    headers.setdefault("User-Agent", "my-agent/1.0 (anthropic-compatible client)")
    return urllib.request.Request(
        request.url,
        data=gateway_request_body(request.payload),
        method="POST",
        headers=headers,
    )


def _physical_admission_enabled(request):
    from ..llm_scale.gateway_transport_admission import configured
    return request.provider_max_concurrent_requests > 0 or configured()


# LLM: 显式 max_retries 是整次 HTTP 调用的唯一重试计数；None 维持普通请求既有策略，期限耗尽前不再发请求。
# 函数用途: 每次重试先取得物理名额再执行有限次 HTTP open；零重试仍在每次物理发送前生效。
def _open_gateway_request(request: GatewayRequest):
    note_route(request)
    last_attempt = _request_retry_limit(request)
    for attempt in range(last_attempt + 1):
        remaining_deadline_seconds(request.deadline)
        note_provider_endpoint(request.url, profile=request.backoff_profile,
                               credential="" if request.backoff_profile else request.api_key, reserve_only=True)
        response = (_gateway_admitted_attempt(request, attempt, last_attempt)
                    if _physical_admission_enabled(request)
                    else _gateway_request_attempt(request, attempt, last_attempt))
        if response is not None:
            return response
    raise ProviderTransientError(
        f"模型接口 HTTP 请求在重试循环结束后仍未收到响应（host={_sanitized_host(request.url)}）",
        details={"stage": "gateway_retry_exhausted", "host": _sanitized_host(request.url)},
    )


class _ProviderOpenAdmission:
    """物理打开和外层兜底都在请求线程内，只有先到的失败出口归还实际名额。"""

    def __init__(self, lease: ProviderLease) -> None:
        self.lease: ProviderLease | None = lease

    def release(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()


# LLM: 名额申请在 started 和分段计时之前；队列失败没有物理尝试，发送前拒绝与重试出口均归还本票据。
# 函数用途: 只在配置非零时先排队，再执行原 HTTP 尝试；成功响应继续持有同一名额。
def _gateway_admitted_attempt(request: GatewayRequest, attempt: int, last_attempt: int):
    lease = acquire_provider_request(request, _emit_provider_queue)
    admission = _ProviderOpenAdmission(lease) if lease is not None else None
    try:
        response = _gateway_request_attempt(request, attempt, last_attempt, provider_lease=admission)
    except BaseException:
        if admission is not None:
            admission.release()
        raise
    if response is None and admission is not None:
        admission.release()
    return response


# LLM: 每次物理 open 都发布观察事实；显式重试合并无定位 400 与网络重试，严格错误正文也不能绕过 deadline/大小上限。
# 观察者开启分段计时时，计时器在 started 前创建（建连阶段从此刻起算），每个尝试事件附当时的阶段快照。
# Responses可选响应头观察者只接收宿主响应头；失败不改变请求或重试，默认None保持其它协议不变。
# 函数用途: 在准入完成后发送一次连接及响应头请求，登记真实失败或有限退避，不重放半截正文。
def _gateway_request_attempt(request: GatewayRequest, attempt: int, last_attempt: int, *, provider_lease=None):
    remaining_deadline_seconds(request.deadline)
    req = _urllib_request(request)
    attempt_id = f"provider-http:{time.time_ns()}:{attempt + 1}"
    base_event = {
        "attempt_id": attempt_id,
        "method": "POST",
        "path": request.path,
    }
    if getattr(_PROVIDER_ATTEMPT_OBSERVER, "cache_diagnostics", False):
        from .cache_diagnostics import request_surface

        prev_count = current_observer_previous_message_count()
        base_event["request_surface"] = request_surface(
            request.payload,
            request.url,
            extra_checkpoint_positions=(prev_count,) if type(prev_count) is int and prev_count > 0 else (),
            system_components=current_observer_system_components(),
            components_unavailable_reason=current_observer_components_unavailable_reason(),
        )
    _admit_provider_attempt(base_event)
    timing = _attempt_timing(base_event, req)
    check_current_provider_retry_start()
    mark_provider_transport_started()
    _emit_provider_attempt({**base_event, "status": "started"}, timing)
    try:
        response = (_gateway_urlopen(req, request, provider_lease=provider_lease)
                    if provider_lease is not None else _gateway_urlopen(req, request))
    except InterruptedError:
        raise
    except urllib.error.HTTPError as exc:
        retry_scheduled = _request_http_retry(exc, request, attempt, last_attempt)
        controlled = provider_attempt_controls_transport_retries()
        code = int(getattr(exc, "code", 0) or 0)
        retryable_status = code in _RETRYABLE_HTTP_STATUS_CODES or code >= 500
        after = _retry_after_header_seconds(exc)
        bounded_after = (
            min(after, max(0.0, float(request.retry_after_max_seconds)))
            if after is not None
            else 0.0
        )
        if code == 429 and _provider_error_indicates_quota_exhausted(_http_error_detail(exc)):
            retryable_status = False
        if retryable_status:
            note_provider_transport_failure_time(error=exc, http_status=code)
            finish_provider_transport_failure(
                minimum_delay=bounded_after,
                error=exc,
                http_status=code,
            )
        if controlled and retryable_status:
            retry_scheduled = False
        retry_wait_seconds = _retry_delay_seconds(exc, attempt, request=request) if retry_scheduled else 0.0
        _emit_provider_attempt(
            {
                **base_event,
                "status": "failed",
                "http_status": code,
                "error_type": type(exc).__name__,
                "retry_scheduled": retry_scheduled,
                "retry_attempt": attempt + 1 if retry_scheduled else 0,
                "retry_total": last_attempt,
                "retry_wait_seconds": retry_wait_seconds,
                **(transport_retry(request, exc, attempt + 1, retry_wait_seconds, status=code,
                                   payload=_provider_error_payload(_http_error_detail(exc))) if retry_scheduled else {}),
            },
            timing,
        )
        if not retry_scheduled:
            raise
        _request_retry_wait(request, retry_wait_seconds)
        return None
    except SubmittedResponseLost as exc:
        _emit_provider_attempt({**base_event, "status": "failed", "error_type": type(exc).__name__,
                                "retry_scheduled": False}, timing)
        raise
    except _NETWORK_IO_ERRORS as exc:
        retry_scheduled = _should_retry_network_error(exc, attempt, last_attempt)
        stale = getattr(exc, "stale_reused_connection", False) is True
        if not stale and _is_transient_network_error(exc):
            finish_provider_transport_failure(error=exc)
            if provider_attempt_controls_transport_retries():
                retry_scheduled = False
        retry_wait_seconds = (0.0 if stale else _network_retry_delay_seconds(attempt, request=request)) if retry_scheduled else 0.0
        socket_errno = _transient_socket_errno(exc)
        _emit_provider_attempt(
            {
                **base_event,
                **({"reason": "stale_reused_connection"} if stale else {}),
                **({"socket_errno_name": errno.errorcode[socket_errno]}
                   if socket_errno is not None and socket_errno in errno.errorcode else {}),
                "status": "failed",
                "error_type": type(exc).__name__,
                "retry_scheduled": retry_scheduled,
                "retry_attempt": attempt + 1 if retry_scheduled else 0,
                "retry_total": last_attempt,
                "retry_wait_seconds": retry_wait_seconds,
                **(transport_retry(request, exc, attempt + 1, retry_wait_seconds) if retry_scheduled else {}),
            },
            timing,
        )
        if not retry_scheduled:
            raise
        _request_retry_wait(request, retry_wait_seconds)
        return None
    _emit_provider_attempt(
        {
            **base_event,
            "status": "response_opened",
            "http_status": int(getattr(response, "status", 0) or 0),
        },
        timing,
    )
    if request.response_headers_observer is not None:
        try:
            request.response_headers_observer(getattr(response, "headers", None))
        except Exception:
            pass
    return response


# LLM: 仅当前线程观察者显式开启 transport_timing 时创建；进度事件沿用同一 attempt_id、状态固定为 PROGRESS_STATUS，
#   账本只据此更新该尝试的计时字段。计时器挂到本尝试的 urllib Request 上，由 _gateway_urlopen 交给连接；
#   未开启时返回 None、不碰 Request，传输行为与原先逐字节相同。
# 函数用途: 为本次物理尝试创建网络分段计时器。
def _attempt_timing(base_event: dict[str, object], req: urllib.request.Request) -> AttemptTiming | None:
    if not getattr(_PROVIDER_ATTEMPT_OBSERVER, "transport_timing", False):
        return None
    timing = AttemptTiming(lambda snapshot: _emit_provider_attempt(
        {**base_event, "status": PROGRESS_STATUS, "transport": snapshot}))
    setattr(req, _ATTEMPT_TIMING_ATTR, timing)
    return timing


# LLM: 重试退避不得绕过请求绝对期限；仍复用原可中断等待，不新增定时任务或给下一次重置预算。
# 函数用途: 最多等待剩余预算，退避期间到期就结束整次请求。
def _request_retry_wait(request: GatewayRequest, seconds: float) -> None:
    remaining = remaining_deadline_seconds(request.deadline)
    _provider_retry_wait(min(seconds, remaining) if remaining is not None else seconds)
    remaining_deadline_seconds(request.deadline)


# 先裁决错误正文的停止与收尾，再根据已经缓存的事实判定重试。
def _request_http_retry(exc: urllib.error.HTTPError, request: GatewayRequest, attempt: int, last_attempt: int) -> bool:
    _consume_http_error(exc, request, read_body=request.max_retries != 0)
    if request.max_retries == 0:
        return False
    retry = _should_retry_http_error(exc, attempt, last_attempt)
    if request.max_retries is not None and attempt < last_attempt:
        retry = retry or _is_unlabeled_provider_rejection(exc)
    return retry


# LLM: 名额仅覆盖物理 open 到正文读完/关闭；零开关原样走既有传输，HTTP 错误读完并关闭后先归还再退避。
# 函数用途: 为 urllib/保活物理请求申请公平名额，响应接管归还责任，所有打开失败即时释放。
def _gateway_urlopen(req: urllib.request.Request, request: GatewayRequest, *, provider_lease=None,
                     read_error_body=False):
    lease = provider_lease if provider_lease is not None else acquire_provider_request(request, _emit_provider_queue)
    if lease is None:
        return _gateway_urlopen_unlimited(req, request)
    try:
        response = _gateway_urlopen_unlimited(req, request)
        response._provider_request_lease = lease.lease if isinstance(lease, _ProviderOpenAdmission) else lease
        return response
    except urllib.error.HTTPError as exc:
        try:
            _consume_http_error(exc, request, read_body=read_error_body or request.max_retries != 0, require_body=True)
        finally:
            lease.release()
        raise
    except BaseException:
        lease.release()
        raise


# 生产消费点共同拥有错误正文的停止、预算与关闭。已有缓存证明正文已经由前一消费点处理。
def _consume_http_error(
    exc: urllib.error.HTTPError, request: GatewayRequest, *, read_body: bool, require_body: bool = False,
) -> None:
    if isinstance(getattr(exc, "_my_agent_provider_error_detail", None), str):
        return
    with _gateway_response_scope(exc) as (response, guard):
        raw = b""
        if read_body:
            try:
                with _provider_interrupt_callback(guard.cancel), _request_deadline_scope(request, guard):
                    if not _provider_is_interrupted():
                        raw = read_response_body(response, request)
            except InterruptedError:
                guard.abort()
                raise
            except (ProviderResponseError, ProviderTimeoutError, *_NETWORK_IO_ERRORS) as read_error:
                if guard.settle_completion() or _provider_is_interrupted():
                    guard.abort()
                    raise InterruptedError("模型接口请求已被用户停止") from read_error
                if (require_body or isinstance(read_error, ProviderResponseError)
                        or request.deadline is not None or request.max_response_bytes is not None):
                    raise
                # 普通响应的诊断正文断流时，仍保留已经取得的 HTTP 状态。
        else:
            guard.abort()
        if guard.settle_completion() or _provider_is_interrupted():
            guard.abort()
            raise InterruptedError("模型接口请求已被用户停止") from exc
        _cache_http_error_detail(exc, raw)



# LLM: 排队观察事件不是物理发送，不携带 attempt_id、输入、端点或其它用户身份。
# 函数用途: 复用当前传输观察者把排队及解除状态交给所属回合显示。
def _emit_provider_queue(value: dict[str, object]) -> None:
    _emit_provider_attempt({"status": "queued", "provider_queue": value})



# LLM: 原 urllib/保活入口在申请名额后才启动 watchdog；HTTPError 必须在期限作用域内记录，防止被超时替换后遗失待关响应。
# 函数用途: 按已有连接与读取超时执行一次物理传输，不在此持有整轮或工具等待名额。
def _gateway_urlopen_unlimited(req: urllib.request.Request, request: GatewayRequest):
    """Open one provider request with distinct connect and read timeouts.

    ``urllib`` normally applies one timeout to TCP connect, proxy tunnel, TLS,
    response headers and body reads.  Long-reasoning models need a generous
    read window, but using that same value for connect made a stale endpoint
    consume the full 600 seconds.  The custom connections keep standard proxy
    handlers and TLS behavior, then switch the live socket to the long read
    timeout immediately after connect completes.
    """

    from ..user_space.managed_owner_generation import require_managed_owner_generation

    # 名额等待之后、物理连接之前复核受管原代次；失效时请求尚未发出。
    require_managed_owner_generation("gateway_provider_call")
    connect_timeout = _bounded_connect_timeout(request)
    read_timeout = _request_initial_read_timeout(request)
    # 带连接池且能安全复用的目标改走保活打开；不能复用（代理带凭据、明文经代理）时仍走原 urllib 路径。
    target = keepalive_target(request.connection_pool, req.full_url)
    stream = request.payload.get("stream") is True
    open_guard = _GatewayOpenGuard(_stream_first_event_timeout(request) if stream else None)
    transport_options = _SplitTimeoutOptions(connect_timeout, read_timeout, open_guard, request.deadline,
                                             getattr(req, "_my_agent_attempt_timing", None))
    handlers = [
        _provider_proxy_handler(req.full_url),
        _SplitTimeoutHTTPHandler(transport_options),
        _SplitTimeoutHTTPSHandler(transport_options),
    ]
    if not request.allow_redirects:
        from .oauth_transport import NoAuthRedirect

        handlers.append(NoAuthRedirect())
    opener = urllib.request.build_opener(*handlers)
    response = [None]
    try:
        with (_provider_interrupt_callback(open_guard.cancel), _request_deadline_scope(request, open_guard),
              _capture_open_error_response(response)):
            _ensure_provider_open_active(open_guard)
            response[0] = (pooled_urlopen(target, req, transport_options) if target is not None
                           else opener.open(req, timeout=read_timeout))
            _ensure_provider_open_active(open_guard)
            first_event_deadline = open_guard.release()
            if open_guard.cancelled:
                # 停止与移交竞态：release 前已记下的停止证明仍归本次 open，关闭刚得到的响应并改抛用户停止。
                raise InterruptedError("模型接口请求已被用户停止")
            if stream:
                if first_event_deadline is not None and time.monotonic() >= first_event_deadline:
                    raise _stream_timeout_error(request, "first_event")
                response[0]._provider_first_event_deadline = first_event_deadline
            return response[0]
    except Exception as exc:
        open_guard.release()
        _close_failed_provider_open(response[0], exc, cancelled=open_guard.cancelled)
        if stream and not isinstance(exc, SubmittedResponseLost):
            remaining_deadline_seconds(request.deadline)
            if open_guard.first_event_expired or _is_timeout_exception(exc):
                phase = "" if open_guard.first_event_deadline is not None else "handshake"
                raise _stream_timeout_error(request, "first_event", wait_phase=phase) from exc
        raise
    finally:
        open_guard.release()



# LLM: 必须嵌在期限scope内部（先退出），在超时替换异常前留下错误响应；只保存当前open局部响应。
# 函数用途: 记录待关闭的HTTP错误，避免深嵌套，同时保持原关闭判据。
@contextmanager
def _capture_open_error_response(response: list):
    try:
        yield
    except urllib.error.HTTPError as exc:
        response[0] = exc
        raise



# LLM: 中断只关本次打开的连接，不等待其它请求；打开前和打开后共用同一停止判据（线程中断标记或 guard 的停止证明）。
# 函数用途: 在物理打开边界检查用户停止，并立即关闭本次连接。
def _ensure_provider_open_active(guard) -> None:
    if _provider_is_interrupted() or getattr(guard, "cancelled", False):
        guard.abort()
        raise InterruptedError("模型接口请求已被用户停止")



# 非取消的 HTTPError 把正文交给分类层；停止或超时替换原异常时，本层必须先收回正文。
def _close_failed_provider_open(response, exc: BaseException, *, cancelled: bool = False) -> None:
    stopped = cancelled or _provider_is_interrupted() or isinstance(exc, InterruptedError)
    if response is not None and (stopped or response is not exc):
        with _gateway_response_scope(response) as (_, guard):
            guard.abort()
        stopped = stopped or _provider_is_interrupted()
    if stopped:
        raise InterruptedError("模型接口请求已被用户停止") from exc


def _provider_proxy_handler(url: str) -> urllib.request.ProxyHandler:
    """Keep local model/Gateway traffic off ambient desktop proxies.

    External providers retain urllib's configured proxy behavior.  Explicit
    loopback hosts are always local process boundaries; sending them through a
    system proxy breaks local fallback and can expose local request metadata.
    """

    host = str(urllib.parse.urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if _is_loopback_host(host):
        return urllib.request.ProxyHandler({})
    return urllib.request.ProxyHandler()


def _is_loopback_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(address.is_loopback or (mapped is not None and mapped.is_loopback))


# LLM: 严格请求连接窗口不得超过剩余期限；普通请求保留既有最小连接等待以维持默认模型语义。
# 函数用途: 将连接等待限制在本请求允许的读取/总期限之内。
def _bounded_connect_timeout(request: GatewayRequest) -> float:
    remaining = remaining_deadline_seconds(request.deadline)
    configured = max(0.2, float(request.connect_timeout or 0))
    return min(configured, remaining) if remaining is not None else configured


# LLM: 严格请求使用原始小数秒及剩余 deadline，不经过 SSE 的一秒下限；None 保持既有首包和滚动 idle 语义。
# 函数用途: 计算当前响应头允许等待的时间，不延长短期限，也不修改共享 backend。
def _request_initial_read_timeout(request: GatewayRequest) -> float:
    remaining = remaining_deadline_seconds(request.deadline)
    if request.payload.get("stream") is True:
        first_event = _stream_first_event_timeout(request)
        return min(first_event, remaining) if remaining is not None else first_event
    if remaining is not None:
        configured = max(float(request.timeout), float(request.first_event_timeout or 0))
        return min(remaining, configured)
    idle_timeout = _stream_deadline_offset(request.timeout)
    if request.first_event_timeout is None:
        return idle_timeout
    return max(idle_timeout, _stream_deadline_offset(request.first_event_timeout))


# LLM: SSE 首个有效 data 后按原 idle 与剩余墙钟上限更新 socket；读取实际 socket 与严格 JSON 共用唯一 helper。
# 函数用途: 首包到达后把 socket 读取超时切回常规流式空闲窗口（有更短墙钟上限时按剩余墙钟收紧）。
def _set_response_read_timeout(
    response: Any,
    timeout: int | float,
    *,
    max_seconds: float | None = None,
) -> None:
    transport = stdlib_response_socket(response)
    if transport is None:
        return
    effective = _stream_deadline_offset(timeout)
    if max_seconds is not None:
        effective = min(effective, max(0.001, float(max_seconds)))
    try:
        transport.settimeout(effective)
    except (OSError, ValueError):
        return


# LLM: open guard 只保存当前 attempt 的连接引用并串行化 abort/release；它不能跨 attempt 复用或替代 response guard。
# 类用途: 在 HTTPResponse 尚未创建时，也能从中断线程关闭当前连接和 socket。
class _GatewayOpenGuard:
    # LLM: 新 guard 初始未中断且未移交；锁保护连接构造、停止回调和响应移交之间的竞态。
    # 函数用途: 创建一次 provider open 阶段的连接守卫。
    def __init__(self, first_event_timeout: float | None = None) -> None:
        self._lock = threading.Lock()
        self._connection: Any | None = None
        self._aborted = False
        self._released = False
        self._first_event_timeout = first_event_timeout
        self._first_event_timer: DeferredCall | None = None
        self.first_event_deadline: float | None = None
        self.first_event_expired = False
        self.cancelled = False

    # LLM: attach 只接受当前 attempt 创建的连接；若停止已先到达，连接必须在锁外立即关闭。
    # 函数用途: 登记 urllib 刚创建、可能正等待连接或响应头的 HTTP 连接。
    def attach(self, connection: Any) -> None:
        abort_now = False
        with self._lock:
            if self._released:
                return
            self._connection = connection
            abort_now = self._aborted
        if abort_now:
            _abort_http_connection(connection)
        elif isinstance(getattr(connection, "sock", None), socket.socket):
            self.connected()

    def connected(self) -> None:
        with self._lock:
            if self._first_event_timeout is None or self._released or self._aborted:
                return
            self.first_event_deadline = time.monotonic() + self._first_event_timeout
            timer = self._first_event_timer = DeferredCall(self._expire_first_event)
            _STREAM_WATCHDOG_CALLS.start(timer, self._first_event_timeout)

    def _expire_first_event(self) -> None:
        with self._lock:
            if self._released:
                return
            self.first_event_expired = True
            if self._connection is not None:
                _shutdown_http_connection(self._connection)

    # LLM: abort 是幂等中断回调；它只关闭已绑定的本 attempt 连接，且不能持锁调用第三方 close。
    # 函数用途: 关闭尚在 connect/TLS/响应头阶段的 provider 连接以唤醒模型线程。
    def abort(self) -> None:
        with self._lock:
            if self._released:
                return
            self._aborted = True
            if self._connection is not None:
                _shutdown_http_connection(self._connection)

    # LLM: 只挂在停止回调上（与 _GatewayResponseGuard.cancel 同一合同）：先留下“本次 open 因用户停止被关”的证明，再中断
    #   connect/TLS/等待响应头（含长预填排队）。打开线程据此把随后的传输异常判为用户停止，不计入端点熔断；读线程自己的
    #   中断标记可能已被消费或停止投递在另一线程/续体上。移交（release）之后到达的停止归响应 guard 处理。
    # 函数用途: 以用户停止的名义中止 provider open 阶段，并留下停止证明。
    def cancel(self) -> None:
        with self._lock:
            if self._released:
                return
            self.cancelled = True
        self.abort()

    # LLM: release 表示 HTTPResponse 已移交给 response guard 或 open 已失败；后续 callback 不得再碰该连接。
    # 函数用途: 清除 open 阶段连接引用并结束守卫生命周期。
    def release(self) -> float | None:
        with self._lock:
            self._released = True
            self._connection = None
            timer, self._first_event_timer = self._first_event_timer, None
            deadline = self.first_event_deadline
        if timer is not None:
            timer.cancel()
        return deadline

    # LLM: aborted 是只读 typed flag，连接线程用它拒绝在停止后继续建立或移交传输。
    # 函数用途: 判断当前 provider open attempt 是否已收到中断。
    @property
    def aborted(self) -> bool:
        with self._lock:
            return self._aborted


# LLM: 连接关闭必须先 shutdown socket 再调用 HTTPConnection.close，确保另一个线程阻塞在 getresponse/read 时被唤醒。
# 函数用途: 尽力终止一个 urllib/http.client 连接且吞掉清理噪声。
def _shutdown_http_connection(connection: Any) -> None:
    transport = getattr(connection, "sock", None)
    if isinstance(transport, socket.socket):
        try:
            transport.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass

def _abort_http_connection(connection: Any) -> None:
    _shutdown_http_connection(connection)
    try:
        connection.close()
    except Exception:
        pass


# LLM: 双超时、可选绝对期限和 attempt-local guard 向 urllib 连接原样传递，连接完成后只使用剩余时间。
#   timing 是本尝试的分段计时器（未开启时为 None），只属于当前 attempt。
# 类用途: 汇总一次 provider open 的连接/读取限制、精确中断句柄及可选分段计时。
@fast_frozen
@dataclass(frozen=True, slots=True)
class _SplitTimeoutOptions:
    connect_timeout: float
    read_timeout: float
    open_guard: _GatewayOpenGuard | None
    deadline: float | None = None
    timing: AttemptTiming | None = None


# 连接或 TLS 握手不续期，移交前再次检查取消状态。
def _connect_with_split_timeout(connection: _SplitTimeoutHTTPConnection | _SplitTimeoutHTTPSConnection,
                                base_connect: Callable) -> None:
    if connection._provider_open_guard is not None and connection._provider_open_guard.aborted:
        raise InterruptedError("模型接口请求已被用户停止")
    base_connect(connection)
    if connection._provider_open_guard is not None and connection._provider_open_guard.aborted:
        _abort_http_connection(connection)
        raise InterruptedError("模型接口请求已被用户停止")
    if connection._provider_open_guard is not None:
        connection._provider_open_guard.connected()
    if connection.sock is not None:
        remaining = remaining_deadline_seconds(connection._provider_deadline)
        connection.sock.settimeout(min(connection._provider_read_timeout, remaining) if remaining is not None else connection._provider_read_timeout)


class _SubmittedResponseConnection:
    def getresponse(self):
        # 本机接收端读完正文后复位；标准库只在写入 request() 返回后才进入 getresponse()。
        try:
            return super().getresponse()
        except (ConnectionResetError, TimeoutError) as exc:
            _raise_if_submitted_response_lost(exc)
            raise


# LLM: HTTP 连接必须绑定本 attempt guard，显式总期限不得在连接后重新获得完整读取预算。
# 类用途: 为 HTTP provider 分离连接和读取限制，保留当前连接取消与总期限事实。
class _SplitTimeoutHTTPConnection(_SubmittedResponseConnection, http.client.HTTPConnection):
    # LLM: guard/deadline 只属于当前 attempt；None 保留普通请求合同，不能跨请求共享取消状态。
    #   分段计时只在选项带 timing 时装到本实例上（没有 TLS 阶段）。
    # 函数用途: 初始化带双超时和可选绝对期限的 HTTPConnection。
    def __init__(
        self,
        host: str,
        port: int | None = None,
        timeout: object | None = None,
        source_address: tuple[str, int] | None = None,
        blocksize: int = 8192,
        *,
        transport_options: _SplitTimeoutOptions,
    ):
        del timeout
        self._provider_read_timeout = transport_options.read_timeout
        self._provider_deadline = transport_options.deadline
        http.client.HTTPConnection.__init__(
            self,
            host,
            port=port,
            timeout=transport_options.connect_timeout,
            source_address=source_address,
            blocksize=blocksize,
        )
        self._provider_open_guard = transport_options.open_guard
        if transport_options.open_guard is not None:
            transport_options.open_guard.attach(self)
        instrument_connection(self, transport_options.timing, tls=False)

    # LLM: connect 前后检查 typed abort；已花在 DNS/connect 的时间不会补回读取窗口，迟到连接不能移交。
    # 函数用途: 建立 HTTP 连接，成功后按实际剩余期限设置读取超时。
    def connect(self) -> None:
        _connect_with_split_timeout(self, http.client.HTTPConnection.connect)


# LLM: HTTPS 与 HTTP 共用 guard/deadline 合同，TLS 完成后读取窗口仍受同一个绝对期限约束。
# 类用途: 为 HTTPS provider 分离连接和读取限制，暴露当前 TLS 连接的中断句柄。
class _SplitTimeoutHTTPSConnection(_SubmittedResponseConnection, http.client.HTTPSConnection):
    # LLM: guard/deadline 只绑定本 attempt；TLS context 和代理隧道继续沿标准库入口，不复制第二传输链。
    #   分段计时只在选项带 timing 时装到本实例上（含 TLS 握手阶段）。
    # 函数用途: 初始化带 TLS、双超时和可选绝对期限的 HTTPSConnection。
    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: object | None = None,
        source_address: tuple[str, int] | None = None,
        context: ssl.SSLContext | None = None,
        blocksize: int = 8192,
        transport_options: _SplitTimeoutOptions,
    ):
        del timeout
        self._provider_read_timeout = transport_options.read_timeout
        self._provider_deadline = transport_options.deadline
        http.client.HTTPSConnection.__init__(
            self,
            host,
            port=port,
            timeout=transport_options.connect_timeout,
            source_address=source_address,
            context=context,
            blocksize=blocksize,
        )
        self._provider_open_guard = transport_options.open_guard
        if transport_options.open_guard is not None:
            transport_options.open_guard.attach(self)
        instrument_connection(self, transport_options.timing, tls=True)

    # LLM: TLS 完成后复核 abort 和剩余 deadline，不能把停止或总期限过后才建成的连接移交。
    # 函数用途: 建立 HTTPS/TLS 连接并按本次剩余期限设置读取超时。
    def connect(self) -> None:
        _connect_with_split_timeout(self, http.client.HTTPSConnection.connect)


# LLM: handler 只把双超时和同一 open guard 注入 urllib 创建的 HTTPConnection；不持有第二取消状态。
# 类用途: 为 urllib 普通 HTTP 请求选择可中断的连接实现。
class _SplitTimeoutHTTPHandler(urllib.request.HTTPHandler):
    # LLM: guard 必须来自 `_gateway_urlopen` 当前 attempt，不能使用模块级共享对象。
    # 函数用途: 保存本次 HTTP open 的连接参数。
    def __init__(
        self,
        transport_options: _SplitTimeoutOptions,
    ):
        urllib.request.HTTPHandler.__init__(self)
        self.transport_options = transport_options

    # LLM: do_open 参数必须携带 open_guard，确保连接构造一发生就可被外层 typed interrupt 访问。
    # 函数用途: 用自定义普通 HTTPConnection 打开请求。
    def http_open(self, req):
        return self.do_open(
            _SplitTimeoutHTTPConnection,
            req,
            transport_options=self.transport_options,
        )


# LLM: HTTPS handler 与 HTTP handler 共用 open guard 协议，并继续传递 urllib 管理的 SSL context。
# 类用途: 为 urllib HTTPS 请求选择可中断的双超时连接实现。
class _SplitTimeoutHTTPSHandler(urllib.request.HTTPSHandler):
    # LLM: guard 生命周期归 `_gateway_urlopen`；handler 只保存引用到一次 opener.open 结束。
    #   TLS 上下文复用 keepalive_transport 的进程级默认上下文（运行时取模块属性，测试替换仍生效）。
    # 函数用途: 保存本次 HTTPS open 的连接参数。
    def __init__(
        self,
        transport_options: _SplitTimeoutOptions,
    ):
        # 标准库 context=None 时每个 handler 都会重新加载整套 CA（约 0.7 MB、约 20 ms CPU），这里复用共享上下文。
        urllib.request.HTTPSHandler.__init__(self, context=keepalive_transport._tls_context())
        self.transport_options = transport_options

    # LLM: do_open 必须把同一 guard 和 SSL context 一起传给连接，不得在 handler 内另建取消 token。
    # 函数用途: 用自定义 HTTPSConnection 打开请求。
    def https_open(self, req):
        return self.do_open(
            _SplitTimeoutHTTPSConnection,
            req,
            context=self._context,
            transport_options=self.transport_options,
        )


# LLM: HTTP retry follows explicit status/quota facts; a missing explanation cannot upgrade 400
# into a transient failure or trigger repeated expensive model submissions.
# 函数用途: 根据 HTTP 状态决定现有有界退避；错误正文缺少说明不代表可以重试。
def _should_retry_http_error(exc: urllib.error.HTTPError, attempt: int, last_attempt: int) -> bool:
    code = int(getattr(exc, "code", 0) or 0)
    if code == 429 and _provider_error_indicates_quota_exhausted(_http_error_detail(exc)):
        return False
    return attempt < last_attempt and (code in _RETRYABLE_HTTP_STATUS_CODES or code >= 500)


# LLM: 陈旧复用连接仅交给现有循环重试；显式零重试和原网络错误策略仍限制物理发送次数。
# 函数用途: 按剩余尝试预算决定是否重试本次网络失败。
def _should_retry_network_error(exc: BaseException, attempt: int, last_attempt: int) -> bool:
    return attempt < last_attempt and (getattr(exc, "stale_reused_connection", False) is True
                                      or _is_transient_network_error(exc))


# LLM: 服务商 Retry-After 优先（按配置的上限封顶）；无头部时对本请求序列应用独立随机抖动。
# 函数用途: 算出 HTTP 重试等待，不跨请求阻塞且保持显式严格重试语义。
def _retry_delay_seconds(exc: urllib.error.HTTPError, attempt: int, *, request: GatewayRequest) -> float:
    header_delay = _retry_after_header_seconds(exc)
    local_delay = _network_retry_delay_seconds(attempt, request=request)
    if header_delay is not None:
        bounded = min(header_delay, max(0.0, float(request.retry_after_max_seconds)))
        if float(request.retry_jitter_ratio) > 0.0 and local_delay > 0.0:
            return max(local_delay, bounded)
        return bounded
    return local_delay


def _request_retry_schedule(request: GatewayRequest) -> tuple[float, ...]:
    return request.retry_backoff_seconds or _RETRYABLE_HTTP_DELAYS_SECONDS


def _request_retry_limit(request: GatewayRequest) -> int:
    """HTTP 和 WebSocket 握手共用请求级重试次数，显式零次优先。"""
    return len(_request_retry_schedule(request)) if request.max_retries is None else request.max_retries


def _network_retry_delay_seconds(attempt: int, *, request: GatewayRequest) -> float:
    """显式次数长于请求退避表时，后续沿用表中最后一个间隔，并叠加请求级抖动。"""
    schedule = _request_retry_schedule(request)
    base = max(0.0, float(schedule[min(attempt, len(schedule) - 1)]))
    ratio = max(0.0, float(request.retry_jitter_ratio))
    if base <= 0.0 or ratio <= 0.0:
        return base
    return apply_retry_jitter(base, jitter_ratio=ratio)


def _provider_retry_wait(delay_seconds: float) -> None:
    """Wait between transport retries while preserving the current task's /stop token."""
    from ..concurrency.interrupt import wait_interruptibly

    wait_interruptibly(delay_seconds)


def retry_after_seconds_from_headers(headers: object, *, now_epoch: float | None = None) -> float | None:
    """Parse Retry-After headers supporting numeric delta-seconds and RFC 7231 HTTP-dates."""
    if headers is None:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if raw is None:
        items_fn = getattr(headers, "raw_items", None) or getattr(headers, "items", None)
        if callable(items_fn):
            for name, val in items_fn():
                if str(name or "").strip().lower() == "retry-after":
                    raw = val
                    break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return max(0.0, numeric) if math.isfinite(numeric) else None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    now = time.time() if now_epoch is None else float(now_epoch)
    return max(0.0, parsed.timestamp() - now)


def _retry_after_header_seconds(exc: urllib.error.HTTPError) -> float | None:
    return retry_after_seconds_from_headers(getattr(exc, "headers", None))


def _require_api_key(api_key: str) -> None:
    """Fail fast for missing credentials before opening a network connection."""
    if not api_key:
        raise ValueError("api_key 为空：请在配置文件中填写 API Key。")


# LLM: Typed provider facts own recovery; unknown 4xx stays rejected with diagnostic details,
# LLM: 供应商 400 的 body 可能只是空洞对象(真机 2026-09-11: {"object":"error","model":...})，
# 结构化错误里拿不到原因；把响应头与 body 落到诊断文件，才能定位真实拒绝理由。
# 只在显式设置 MY_AGENT_PROVIDER_DUMP 时写；落盘前头值和正文都过统一凭据清洗（rejectdiag4：此前原样写盘，
#   服务端回显的 Authorization/Cookie 会进文件）。正文先取前 _DUMP_SCAN_CHARS 字清洗再截到 4000 字，
#   先清洗后截断，避免把密钥切成半截逃过匹配。写失败绝不反噬主链路。
# 函数用途: 按需记录一次被拒请求的供应商响应（已清洗），供后续定位。
def _dump_provider_rejection(exc: urllib.error.HTTPError) -> None:
    import os

    from ..common.log_redaction import redact_sensitive_text

    target = str(os.environ.get("MY_AGENT_PROVIDER_DUMP") or "").strip()
    if not target:
        return
    try:
        headers = {str(key): _dump_header_value(str(key), str(value))
                   for key, value in (getattr(exc, "headers", None) or {}).items()}
        record = {
            "kind": "provider_rejection",
            "status": int(getattr(exc, "code", 0) or 0),
            "response_headers": headers,
            "response_body": redact_sensitive_text(_http_error_detail(exc)[:_DUMP_SCAN_CHARS])[:4000],
        }
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(hot_json.dumps(record, ensure_ascii=False) + "\n")
    except InterruptedError:
        raise
    except Exception:
        return


# LLM: 头名作为上下文一起清洗（“authorization: …”“set-cookie: …”这类按键名认的规则才能命中），清洗后去掉头名前缀；
#   前缀被清洗改动时退回只清洗值，宁可多遮。只服务调试转储，不改诊断/回执的清洗口径。
# 函数用途: 返回一个响应头值的落盘安全形式。
def _dump_header_value(name: str, value: str) -> str:
    from ..common.log_redaction import redact_sensitive_text

    prefix = f"{name}: "
    line = redact_sensitive_text(prefix + value)
    return line[len(prefix):] if line.startswith(prefix) else redact_sensitive_text(value)


# LLM: 分类只读取结构化协议证据和集中登记的精确标记；普通400不因此变成可重试错误。
# 函数用途: 保留请求拒绝、额度、上下文超限与临时服务失败的区别，供主子代理同样处理。
def _sanitized_host(url_or_base: str) -> str:
    text = str(url_or_base or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    netloc = parsed.netloc.rsplit("@", 1)[-1].strip()
    if netloc:
        return redact_diagnostic_text(netloc)[:128]
    host = parsed.path.split("/", 1)[0].rsplit("@", 1)[-1].strip()
    return redact_diagnostic_text(host)[:128]


def _sanitized_http_provider_error(detail: str) -> dict[str, Any]:
    payload = _provider_error_payload(detail)
    if not isinstance(payload, dict) or not payload:
        return {}
    raw = payload.get("error")
    if isinstance(raw, dict) and raw:
        source = {**payload, **raw}
    elif isinstance(raw, str) and raw.strip():
        source = {**payload, "message": raw}
    else:
        source = payload
    sanitized: dict[str, Any] = {}
    limits = {"code": 64, "error_code": 64, "type": 64, "param": 128, "message": 500, "request_id": 128}
    for raw_key, limit in limits.items():
        value = source.get(raw_key)
        target_key = "code" if raw_key == "error_code" and "code" not in sanitized else raw_key
        if target_key == "error_code":
            continue
        if isinstance(value, str) and value.strip():
            sanitized[target_key] = redact_diagnostic_text(value).strip()[:limit]
        elif target_key == "code" and type(value) is int and not isinstance(value, bool):
            sanitized[target_key] = str(value)
    return sanitized


def _runtime_http_error(exc: urllib.error.HTTPError) -> RuntimeError:
    """Classify provider HTTP errors at the backend boundary."""
    from .rejection_diagnostics import provider_rejection_diagnostic

    detail = _http_error_detail(exc)
    code = int(getattr(exc, "code", 0) or 0)
    # LLM: 每个 HTTP 错误分支都携带同一份结构化拒绝诊断（状态码/白名单头/体量/摘要/原因码）；
    #   诊断只含白名单事实，供回执投影在“原因未定”时给出可行动方向（rejectdiag）。
    diagnostic = provider_rejection_diagnostic(
        status_code=code, headers=getattr(exc, "headers", None), body=detail)
    if code in _CONTEXT_WINDOW_HTTP_STATUS_CODES and _provider_error_indicates_context_window(
        detail
    ):
        err = ProviderContextWindowError(
            f"HTTP {exc.code}: {detail}",
            details={"status_code": code, "provider_error": _provider_error_payload(detail),
                     "rejection_diagnostic": diagnostic},
        )
        err.status_code = code
        return err
    if code == 429:
        payload = _provider_error_payload(detail)
        if _provider_error_indicates_quota_exhausted(detail):
            err = ProviderQuotaExhaustedError(
                f"HTTP {exc.code}: {detail}",
                details={"status_code": code, "provider_error": payload,
                         "rejection_diagnostic": diagnostic},
            )
            err.status_code = code
            err.provider_retry_after_seconds = _retry_after_header_seconds(exc)
            return err
        details: dict[str, Any] = {"status_code": code, "rejection_diagnostic": diagnostic}
        if sanitized_provider_error := _sanitized_http_provider_error(detail):
            details["provider_error"] = sanitized_provider_error
        return ProviderUsageLimitError(
            f"HTTP {exc.code}: {detail}",
            status_code=code,
            details=details,
        )
    if code in _RETRYABLE_HTTP_STATUS_CODES or code >= 500:
        details = {"status_code": code, "rejection_diagnostic": diagnostic}
        if sanitized_provider_error := _sanitized_http_provider_error(detail):
            details["provider_error"] = sanitized_provider_error
        return ProviderTransientError(
            f"HTTP {exc.code}: {detail}",
            status_code=code,
            details=details,
        )
    details = {'status_code': code, 'provider_error': _provider_error_payload(detail),
               'rejection_diagnostic': diagnostic}
    if code == 400 and _provider_error_rejects_response_format(details['provider_error']):
        details['rejected_feature'] = 'response_format'
    return ProviderRequestRejectedError(f'HTTP {exc.code}: {detail}', status_code=code, details=details)


# LLM: 只标记已知格式能力拒绝；异常仍不可通用重试，未知及schema内容错误不获重放许可。
# 函数用途: 从结构化供应商字段或集中精确标记识别response_format能力缺失。
def _provider_error_rejects_response_format(payload: object) -> bool:
    error = payload.get('error') if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return False
    param, code = error.get('param'), error.get('code')
    if isinstance(code, str):
        if code in _RESPONSE_FORMAT_ERROR_CODES:
            return param is None or isinstance(param, str) and param in _RESPONSE_FORMAT_PARAMS
        if code in _RESPONSE_FORMAT_CAPABILITY_CODES and isinstance(param, str) and param in _RESPONSE_FORMAT_PARAMS:
            return True
    message = error.get('message')
    return isinstance(message, str) and message in _RESPONSE_FORMAT_ERROR_MESSAGES


def _runtime_decode_error(exc: BaseException, request: GatewayRequest) -> ProviderResponseError:
    """Normalize undecodable / non-JSON provider response bodies into a recoverable error.

    坏字节(非 UTF-8)或非 JSON 响应体不是任务本身的 bug:归一为 ProviderResponseError
    (可恢复),携带 error_code 便于上游识别,而不是让 UnicodeDecodeError/JSONDecodeError
    裸奔崩掉整轮。"""
    host = _sanitized_host(request.url) or _sanitized_host(request.api_base)
    return ProviderResponseError(
        "模型接口返回了无法解码或非 JSON 的响应体: "
        f"url={request.url} 底层错误: {type(exc).__name__}: {exc}",
        error_code="MODEL_RESPONSE_NOT_DECODABLE",
        details={
            "host": host,
            "exception_type": type(exc).__name__,
            "reason": redact_diagnostic_text(str(exc))[:240],
        },
    )


# LLM: 网络错误分类只信异常类型/errno 和受控 marker；ECONNREFUSED 必须保持 provider-transient typed 语义供上层退避和恢复。
# 函数用途: 把底层网络异常归一为超时、瞬时供应故障或需要检查配置的连接错误。
def _runtime_network_error(exc: BaseException, request: GatewayRequest) -> RuntimeError:
    """Classify network exceptions into timeout, transient provider flake, or config failure."""
    host = _sanitized_host(request.url) or _sanitized_host(request.api_base)
    reason = _network_error_text(exc)
    if _is_timeout_exception(exc):
        return ProviderTimeoutError(
            "模型接口请求超时: "
            f"host={host} connect_timeout={_bounded_connect_timeout(request):g}s "
            f"request_timeout={request.timeout}s url={request.url} "
            f"底层错误: {reason}",
            stage="provider_declared",
            details={
                "host": host,
                "exception_type": type(exc).__name__,
                "timeout_seconds": request.timeout,
            },
        )
    if _is_transient_network_error(exc):
        socket_errno = _transient_socket_errno(exc)
        details: dict[str, Any] = {
            "host": host,
            "exception_type": type(exc).__name__,
        }
        if socket_errno is not None:
            details["socket_errno"] = socket_errno
            details["socket_errno_name"] = errno.errorcode.get(socket_errno, "")
        return ProviderTransientError(
            "网络请求失败: "
            f"模型接口 {host} 临时断开、拒绝连接或连接被重置（{request.url}）。"
            "本次请求可由重试/恢复/接管继续处理；"
            f"底层错误: {reason}",
            details=details,
        )
    return ProviderConnectionError(
        "网络请求失败: "
        f"无法连接模型接口 {host}（{request.url}）。"
        "请检查 DNS、网络/代理和 api_base 配置；"
        f"底层错误: {reason}",
        details={
            "host": host,
            "exception_type": type(exc).__name__,
        },
    )


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout))


# LLM: 瞬时判定只认结构化异常类型/errno与受控断连标记，绝不放行 ssl.SSLCertVerificationError 等真实配置/证书错。
# 函数用途: 将真实 HTTP framing 断流、SSL EOF/ZeroReturn 和瞬时连接错误送入有界重试。
def _is_transient_network_error(exc: BaseException) -> bool:
    if _is_timeout_exception(exc):
        return False
    chain = _network_exception_chain(exc)
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in chain):
        return False
    if any(isinstance(item, (*_TRANSIENT_HTTP_CLIENT_EXCEPTIONS, *_TRANSIENT_SSL_EXCEPTIONS)) for item in chain):
        return True
    if _is_dns_resolution_exception(exc):
        return True
    if _is_connection_refused_exception(exc):
        return True
    if _transient_socket_errno(exc) is not None:
        return True
    text = _network_error_text(exc).lower()
    return any(marker in text for marker in _RETRYABLE_NETWORK_ERROR_MARKERS)


# LLM: DNS 解析失败可能来自本机 resolver 短暂不可用；只认 typed gaierror 并复用现有有界退避，不能按错误正文扩大分类。
# 函数用途: 识别 urllib reason 或异常链里的 DNS 解析错误，让一次网络抖动不会直接终止长任务。
def _is_dns_resolution_exception(exc: BaseException) -> bool:
    return any(isinstance(item, socket.gaierror) for item in _network_exception_chain(exc))


# LLM: 连接拒绝必须遍历 urllib reason 与 Python exception chaining，但只接受系统异常类型或 ECONNREFUSED 数值。
# 函数用途: 识别被 urllib 等包装过的“端点主动拒绝连接”，避免依赖中英文错误字符串。
def _is_connection_refused_exception(exc: BaseException) -> bool:
    return any(
        isinstance(item, ConnectionRefusedError)
        or getattr(item, "errno", None) == errno.ECONNREFUSED
        for item in _network_exception_chain(exc)
    )


# LLM: 与 ECONNREFUSED 同一口径：遍历 urllib reason 与异常链，只认 OSError 的 errno 数值。这些 errno 描述连接或网络路径
#   的瞬时状态；真正的配置错误（URL/scheme 非法、证书校验失败、HTTP 401/403/404）各有类型化分支，不经过这里，
#   瞬时重试仍受原有有界预算约束，持续失败最终如实报重试耗尽而不是无限重试。SSLError 的 errno 是 OpenSSL
#   错误号而不是系统 errno，明确排除。
# 函数用途: 返回异常链里第一个属于瞬时套接字状态的 errno；没有时返回 None。
def _transient_socket_errno(exc: BaseException) -> int | None:
    for item in _network_exception_chain(exc):
        system_error = isinstance(item, OSError) and not isinstance(item, ssl.SSLError)
        value = getattr(item, "errno", None) if system_error else None
        if type(value) is int and value in _TRANSIENT_SOCKET_ERRNOS:
            return value
    return None


# LLM: 异常链遍历必须有 identity 去重和固定字段集合，不能递归读取任意用户对象属性。
# 函数用途: 展开网络异常本身、reason、cause 和 context，供结构化 errno 分类复用。
def _network_exception_chain(exc: BaseException) -> tuple[BaseException, ...]:
    pending = [exc]
    seen: set[int] = set()
    result: list[BaseException] = []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        result.append(current)
        for nested in (
            getattr(current, "reason", None),
            getattr(current, "__cause__", None),
            getattr(current, "__context__", None),
        ):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return tuple(result)


def _network_error_text(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    parts = [
        exc.__class__.__name__,
        str(reason or ""),
        reason.__class__.__name__ if reason is not None else "",
        str(exc),
    ]
    return " ".join(part for part in parts if part).strip() or exc.__class__.__name__


def _provider_error_indicates_context_window(detail: str) -> bool:
    payload = _provider_error_payload(detail)
    structured_text = hot_json.dumps(payload, ensure_ascii=False, sort_keys=True) if payload else ""
    text = f"{structured_text} {detail or ''}".lower()
    return any(marker in text for marker in _CONTEXT_WINDOW_ERROR_MARKERS)


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    cached = getattr(exc, "_my_agent_provider_error_detail", None)
    if isinstance(cached, str):
        return cached
    try:
        raw = exc.read()
    except InterruptedError:
        raise
    except Exception:
        raw = b""
    return _cache_http_error_detail(exc, raw)


def _cache_http_error_detail(exc: urllib.error.HTTPError, raw: object) -> str:
    if isinstance(raw, bytes):
        detail = raw.decode("utf-8", "replace")
    else:
        detail = str(raw or "")
    exc._my_agent_provider_error_detail = detail
    return detail


# LLM: 429 分类与传输层是否原地重试共用这一个判定；先看结构化错误码，再看供应商声明的限额窗口。
#   窗口规则只会把「明显等不到重置」的长窗口改判为额度用完，认不出的写法保持瞬时默认；
#   改这里要同步检查 _runtime_http_error、_should_retry_http_error 和 test_provider_quota_window.py。
# 函数用途: 判断一次 429 是不是「同一凭据短期内恢复不了」的额度用完，而不是按分钟的临时限流。
def _provider_error_indicates_quota_exhausted(detail: str) -> bool:
    """Recognize provider-declared hard quota using error payload facts, not user text."""
    payload = _provider_error_payload(detail)
    codes = _provider_error_codes(payload)
    if isinstance(payload, dict) and isinstance(base := payload.get("base_resp"), dict):
        if str(base.get("status_code")) == "2067":
            return True
    if codes & _HARD_QUOTA_ERROR_CODES:
        return True
    windows = _provider_quota_windows(payload)
    # 多个窗口时按最短的算：分不清撞的是哪一个，就保持瞬时默认，不把按分钟的限流升级成额度用完。
    if windows and min(windows) > _LONG_QUOTA_WINDOW_SECONDS:
        return True
    normalized = str(detail or "").lower().replace("-", "_").replace(" ", "_")
    if any(code in normalized for code in _HARD_QUOTA_ERROR_CODES):
        return True
    if codes & {"2056", "2067"}:
        return True
    return "token_plan" in normalized and any(
        marker in normalized for marker in ("用量上限", "购买积分", "upgrade", "exhausted")
    )


def _provider_error_codes(payload: object) -> set[str]:
    values: set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            normalized_key = str(key or "").strip().lower()
            if normalized_key in _PROVIDER_ERROR_CODE_KEYS and isinstance(value, str | int):
                values.add(str(value).strip().lower().replace("-", "_").replace(" ", "_"))
            if isinstance(value, dict | list):
                values.update(_provider_error_codes(value))
    elif isinstance(payload, list):
        for value in payload:
            values.update(_provider_error_codes(value))
    return values


# LLM: 只收集限额窗口键上的字符串值（递归到任意层，供应商会放在 metadata 里）；不读 message 文案。
# 函数用途: 从供应商错误体里读出它声明的限额窗口，换算成秒；一个都认不出时返回空列表。
def _provider_quota_windows(payload: object) -> list[float]:
    if isinstance(payload, list):
        return [seconds for value in payload for seconds in _provider_quota_windows(value)]
    if not isinstance(payload, dict):
        return []
    windows: list[float] = []
    for key, value in payload.items():
        windows.extend(_provider_quota_windows(value))
        if isinstance(value, str) and re.sub(r"[^a-z0-9]", "", str(key).lower()) in _QUOTA_WINDOW_KEYS:
            windows.extend(_quota_window_seconds(value))
    return windows


# LLM: 开放世界解析：认得的写法换算成秒，认不出返回空，调用方据此保持瞬时默认，绝不因为认不出而判额度用完。
# 函数用途: 把 "weekly"、"5h"、"5_hour"、"requests_per_day" 这类窗口写法换算成秒。
def _quota_window_seconds(text: str) -> list[float]:
    tokens = [token for token in re.split(r"[^a-z0-9.]+", text.lower()) if token]
    for index, token in enumerate(tokens):
        match = _QUOTA_WINDOW_TOKEN.fullmatch(token)
        if match is None or (len(match.group("unit")) == 1 and not match.group("count")):
            continue
        previous = tokens[index - 1] if index else ""
        count = match.group("count") or (previous if re.fullmatch(r"\d+(?:\.\d+)?", previous) else "1")
        return [float(count) * _quota_window_unit_seconds(match.group("unit"))]
    return []


# LLM: 单位只由正则放行的写法进入；month 必须先于 minute 判断（都以 m 开头）。
# 函数用途: 把一个时间单位词换算成秒。
def _quota_window_unit_seconds(unit: str) -> float:
    if unit.startswith("mo"):
        return 30 * 86400.0
    if unit.startswith(("y", "annual")):
        return 365 * 86400.0
    return _QUOTA_WINDOW_UNIT_SECONDS[unit[0]]


def _provider_error_payload(detail: str) -> object:
    try:
        return json.loads(detail)
    except (TypeError, ValueError, RecursionError):
        return {}


def _stream_deadline_offset(timeout: int | float) -> float:
    """预算秒数(浮点, 不截断): 最小 1.0s 防 0 预算死循环, 与门槛1/2 账本
    effective 值一致——dynamic 预算可带小数(如 303.1), int() 截断会放大
    0.05/0.5s 级预算(steward seq1533-2)。"""
    return max(1.0, float(timeout or 0))


def _stream_deadline(timeout: int | float) -> float:
    """Convert request timeout seconds into the next monotonic idle deadline."""
    return time.monotonic() + _stream_deadline_offset(timeout)


# LLM: Keep first-event timing request-local so concurrent main/subagent calls cannot overwrite a shared backend timeout.
# 函数用途: 返回当前请求等待首个 SSE data 的预算；未单独配置时沿用常规空闲窗口。
def _stream_first_event_timeout(request: GatewayRequest) -> float:
    """Return the request-local first SSE event budget."""
    return _stream_deadline_offset(request.first_event_timeout if request.first_event_timeout is not None
                                   else request.timeout)


# SSE 正文单次块读取的上限（字节）；与 read_response_body 的块大小一致，read1 一次至多一次底层读取。
_SSE_READ_BLOCK_BYTES = 65536


# LLM: 只对声明 io.BufferedIOBase 合同的真实二进制流（http.client.HTTPResponse 即是）走已解 chunked 的 read1，
#   不碰 .fp/socket；按 b"\n" 切行并保留残行——0x0A 不会出现在 UTF-8 多字节序列内，跨块的多字节字符随残行拼回整行
#   后才由调用方解码；CRLF 的 \r 由调用方 strip 去掉；EOF 交出无换行的尾行。其它对象（MagicMock 等测试替身、
#   逐行可迭代对象）退回原逐行迭代：替身自动生成的 read1 返回非 bytes 真值，块读会无界循环。块不是 bytes 即报错。
# 函数用途: 以块读取产出与逐行迭代相同的原始 SSE 行。
def _iter_sse_raw_lines(response) -> Iterator[bytes]:
    read1 = getattr(response, "read1", None) if isinstance(response, io.BufferedIOBase) else None
    if not callable(read1):
        yield from response
        return
    pending: list[bytes] = []
    while block := read1(_SSE_READ_BLOCK_BYTES):
        if not isinstance(block, (bytes, bytearray)):
            raise TypeError(f"SSE read1 返回 {type(block).__name__}，应为 bytes")
        pending.append(block)
        if b"\n" not in block:
            continue
        lines = b"".join(pending).split(b"\n")
        tail = lines.pop()
        pending = [tail] if tail else []
        yield from lines
    if pending:
        yield b"".join(pending)


# LLM: Check the current execution's interrupt flag at every SSE line before exposing provider data to higher layers;
#   block reads change only how bytes arrive, never how often stop/deadline are checked.
# 函数用途: 按块读取、逐行处理 SSE 数据，并在每个安全点检查超时与用户停止。
def _iter_sse_data_lines(
    response,
    *,
    timeout: int | float,
    url: str,
    on_data_line,
    initial_deadline: float | None = None,
    hard_deadline: float | None = None,
    post_ttft_max_seconds: float | None = None,
    first_event_timeout: float | None = None,
) -> Iterator[str]:
    if initial_deadline is None:
        initial_deadline = time.monotonic() + _stream_deadline_offset(timeout)
    idle_deadline = initial_deadline
    seen_data = False
    post_ttft_started_at: float | None = None
    post_ttft_deadline: float | None = None
    for raw_line in _iter_sse_raw_lines(response):
        if _provider_is_interrupted():
            raise InterruptedError("模型接口流式请求已被用户停止")
        now = time.monotonic()
        deadline, stage = _stream_effective_deadline_phase(
            idle_deadline,
            hard_deadline,
            post_ttft_deadline,
            "stream_idle" if seen_data else "first_event",
        )
        if now >= deadline:
            if stage == "wall_clock":
                remaining_deadline_seconds(hard_deadline)
            if stage == _POST_TTFT_WALL_CLOCK_STAGE:
                elapsed = (
                    max(0.0, now - post_ttft_started_at)
                    if post_ttft_started_at is not None
                    else float(post_ttft_max_seconds or 0.0)
                )
                raise PostTtftStreamBudgetExpired(
                    elapsed_seconds=elapsed,
                    max_seconds=float(post_ttft_max_seconds or 0.0),
                )
            label = "流式响应空闲" if seen_data else "等待首个流式事件"
            # 首事件阶段记真实首包预算（调用方传入），流空闲记滚动空闲窗口，总期限无单阶段预算。
            logged_budget: float | None = timeout
            if stage == "wall_clock":
                logged_budget = None
            elif stage == "first_event" and first_event_timeout is not None:
                logged_budget = first_event_timeout
            _log_stream_timeout(stage, logged_budget, None)
            raise ProviderTimeoutError(
                f"模型接口{label}超时: timeout={timeout}s url={url}",
                stage=stage,
                details={
                    "host": _sanitized_host(url),
                    "timeout_seconds": timeout,
                    "stage": stage,
                },
            )
        # provider 流里可能混入坏字节/非 UTF-8 切片(分块边界把多字节字符截断),
        # 用 errors="replace" 兜底,不让单行解码异常崩掉整条流式响应。
        line = raw_line.decode("utf-8", "replace").strip()
        if _is_sse_data_line(line):
            if not seen_data:
                seen_data = True
                if post_ttft_max_seconds is not None:
                    post_ttft_started_at = now
                    post_ttft_deadline = now + float(post_ttft_max_seconds)
            on_data_line()
            idle_deadline = _stream_deadline(timeout)
            yield line[5:].strip()


def _is_sse_data_line(line: str) -> bool:
    """只有非空的数据记录可以续期，注释和空 data 不算流进展。"""
    return line.startswith("data:") and bool(line[5:].strip())
