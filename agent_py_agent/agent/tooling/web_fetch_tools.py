# LLM: 缓存/批量必须有总容量；凭据选择仅来自原宿主并进入安全回执，refresh不改变网络或凭据权限。
# 模块用途: 提供可归档的单页/批量 HTTP 读取，准确报告缓存、失败和未完成 URL。
from __future__ import annotations

import http.client
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..common.cancellation import cancellation_requested
from ..common.log_redaction import configured_secret_redaction
from ..contracts.gates.network_safety import (
    GatewayEndpointConfig,
    NetworkEgressPolicy,
    NetworkSafetySettings,
    _canonical_ip,
)
from ..user_space.task_credential_storage import CredentialInputError
from .models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    TimeoutPolicy,
    ToolHandlerOutcome,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .web_fetch_runtime import (
    FetchFormatRequest,
    FetchRawRequest,
    PinResult,
    RawResponseParts,
    default_artifact_root,
    fetch_raw_response,
    format_fetch_result,
    normalize_fetch_format,
    normalize_url_list,
    page_payload_from_response,
)
from .web_http_helpers import (
    MAX_BODY_CHARS,
    HttpRequestParts,
    attach_http_advisory,
    normalize_headers,
    normalize_method,
    scalar_text,
)


# LLM: 注册时保存工具依赖和配置后备；每次解析时从当前工具副本读取热注入的私网授权。
# 类用途: 汇总 web_fetch 的超时、缓存、响应和 Gateway 配置后备，不冻结逐调用授权或保存凭据。
@dataclass(frozen=True)
class WebRuntimeDeps:
    max_chars: int
    timeout: int
    resolver: Any
    normalize_url: Any
    response_preview_chars: Any
    network_safety_error: Any
    format_http_error: Any
    artifact_root: Path | None = None
    cache_ttl_seconds: int = 900
    allowed_private_hosts: tuple[str, ...] = ()
    allowed_private_hosts_provider: Any = None
    allow_private_resolution: bool | None = None
    gateway_endpoint_config: GatewayEndpointConfig = GatewayEndpointConfig()
    # 仅可信宿主传输：每跳必须使用宿主 resolve_pin 的 IP，并遵守 timeout/max_bytes/取消。
    # 不接收插件/模型代码；外层事后校验不能中断任意 Python 实现，不能据此宣称可隔离恶意传输。
    raw_fetcher: Callable[..., RawResponseParts] | None = None


@dataclass(frozen=True)
class CachedFetch:
    expires_at: float
    response: RawResponseParts


# 4.3 接口：参数校验失败时按字段回给模型的期望格式；只用于回执提示，不参与校验规则本身。
WEB_FETCH_FIELD_EXPECTATIONS = {
    "url": "完整的 http/https 地址字符串（单页）；批量读取请改用 urls",
    "urls": "非空的 http/https 地址字符串数组，每次最多 16 个（等同 mode=extract）",
    "mode": "auto、markdown、text、html、json、raw、extract 之一",
    "format": "auto、markdown、text、html、json、raw、extract 之一，工具调用请用 mode",
    "method": "HTTP 方法名字符串，如 GET、POST",
    "headers": "请求头对象，或能解析成 JSON 对象的字符串",
    "body": "UTF-8 文本字符串",
    "credential_ref": "request_credentials 返回的引用，只用于单个 url 请求，不能与 urls 或同名认证头同用",
}


# LLM: 只给参数校验的 ValueError 记下出错字段，校验规则与原文案不变；仍是 ValueError，原有 except 分支照常接住。
# 类用途: 让 web_fetch 参数错误能指出具体字段和期望格式。
class WebFetchFieldError(ValueError):
    # 函数用途: 保存出错字段名与原校验文案。
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


# LLM: 已带字段的错误原样上抛，避免外层字段覆盖内层；其它异常类型不包装。
# 函数用途: 执行单个字段的校验，失败时把 ValueError 标上该字段。
def _checked_field(field: str, check: Callable[[], Any]) -> Any:
    try:
        return check()
    except WebFetchFieldError:
        raise
    except ValueError as exc:
        raise WebFetchFieldError(field, str(exc)) from exc


def web_fetch_invalid_argument(exc: WebFetchFieldError) -> ToolHandlerOutcome:
    """返回校验字段及仍未发送 HTTP 请求的证据。"""
    field = exc.field
    expected = WEB_FETCH_FIELD_EXPECTATIONS[field]
    message = (f"web_fetch 参数 {field} 无效：{exc}。期望：{expected}。"
               f"请求尚未发出（effect_outcome=not_started）；请只修正 {field} 后再调用，不要原样重试。")
    return ToolHandlerOutcome("web_fetch", False, message, error_code="TOOL_INVALID_ARGUMENTS",
        effect_outcome="not_started", result_envelope={"invalid_argument": {"field": field, "expected": expected}})


# LLM: 每跳审计后 pin 同一地址；共享缓存必须隔离授权且命中时仍重检端点。
# 类用途: 统一抓取网页/API，保存响应但不缓存网络权限。
class WebFetchTool(BaseTool):
    """Fetch URL content, extract several URLs, or call a simple HTTP API."""

    # LLM: 不冻结 registry 每次调用注入的网络授权；保留 Gateway 配置后备供每一跳重取运行端口。
    # 函数用途: 保存稳定运行依赖与配置后备，网络授权在真正检查时再读取。
    def __init__(self, deps: WebRuntimeDeps):
        self.max_chars = deps.max_chars
        self.timeout = deps.timeout
        self.resolver = deps.resolver
        self.normalize_url = deps.normalize_url
        self.response_preview_chars = deps.response_preview_chars
        self.network_safety_error = deps.network_safety_error
        self.format_http_error = deps.format_http_error
        self.artifact_root = deps.artifact_root or default_artifact_root()
        self.cache_ttl_seconds = max(0, int(deps.cache_ttl_seconds))
        self._allowed_private_hosts = tuple(deps.allowed_private_hosts)
        self._allowed_private_hosts_provider = deps.allowed_private_hosts_provider
        # Layer 3：registry 按本次 boundary 写入请求副本的 owner 出站策略；None 表示不施加 owner 出站层。
        self.network_agent = None
        self.network_egress_policy: NetworkEgressPolicy | None = None
        self._extra_private_hosts: tuple[str, ...] = ()
        self.allow_private_resolution = deps.allow_private_resolution
        self.gateway_endpoint_config = deps.gateway_endpoint_config
        self.raw_fetcher = deps.raw_fetcher
        self._cache: OrderedDict[tuple[object, ...], CachedFetch] = OrderedDict()
        self._cache_lock = threading.Lock()
        self.model_spec = _web_fetch_model_spec()
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy(
                "read_only",
                by_parameter=((
                    "method",
                    (
                        ("GET", "read_only"),
                        ("HEAD", "read_only"),
                        ("POST", "dangerous"),
                        ("PUT", "dangerous"),
                        ("DELETE", "dangerous"),
                        ("PATCH", "dangerous"),
                    ),
                ),),
            ),
            idempotency_policy=IdempotencyPolicy("operation"),
            timeout_policy=TimeoutPolicy(self.timeout),
            resource_scopes=ResourceScopePolicy(
                parameter_names=("url", "urls"),
                parameter_kinds={"url": "logical", "urls": "logical"},
            ),
            output_policy=OutputPolicy(trust="external_data"),
        )

    # LLM: 动态配置由 provider 实时提供，逐调用临时授权独立保存在 _extra_private_hosts 中合并读取。
    # 函数用途: 返回当前生效的私网白名单元组，保证撤权立即对后续请求生效。
    @property
    def allowed_private_hosts(self) -> tuple[str, ...]:
        provider = self._allowed_private_hosts_provider
        if not callable(provider):
            return self._allowed_private_hosts
        base = tuple(provider() or ())
        return tuple(dict.fromkeys([*base, *self._extra_private_hosts]))

    # LLM: 直接赋值仅在无动态 provider 时更新静态白名单；有 provider 时仅由 _extra_private_hosts 承载临时授权。
    # 函数用途: 兼容静态白名单属性写入，不将过期动态配置快照固化进临时授权字段。
    @allowed_private_hosts.setter
    def allowed_private_hosts(self, value: object) -> None:
        if isinstance(value, tuple) and all(isinstance(item, str) for item in value):
            items = value
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = tuple(item for item in value if isinstance(item, str))
        else:
            items = ()
        if callable(self._allowed_private_hosts_provider):
            base = set(self._allowed_private_hosts_provider() or ())
            self._extra_private_hosts = tuple(item for item in items if item not in base)
        else:
            self._allowed_private_hosts = items

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        # 直接调用不经注册表脱敏帧；自建拥有帧，发包期追加的凭据变体在返回或异常时随令牌复原。
        with configured_secret_redaction():
            return self._execute_with_context(params, None)

    def execute_scoped(self, params: dict[str, Any], context: ToolInvocationContext) -> ToolHandlerOutcome:
        return self._execute_with_context(params, getattr(context, "credential_use", None))

    def _execute_with_context(self, params: dict[str, Any], credential_use: object | None) -> ToolHandlerOutcome:
        max_chars = self.response_preview_chars(params, self.max_chars)
        mode_field = "format" if "mode" not in params and "format" in params else "mode"
        value = str(params.get(mode_field) or "auto").strip().lower()
        try:
            mode = "extract" if value == "extract" else _checked_field(mode_field, lambda: normalize_fetch_format(value))
            batch = mode == "extract" or params.get("urls") is not None
            if batch and params.get("credential_ref"):
                raise WebFetchFieldError("credential_ref", "凭据引用仅用于单接口请求")

            urls = _extract_urls(self, params) if batch else []
            request = self._request_parts(
                {**params, "url": urls[0]} if batch else params, "auto" if batch else mode, max_chars)
        except WebFetchFieldError as exc:
            return web_fetch_invalid_argument(exc)
        except CredentialInputError as exc:
            return _credential_input_error_outcome(exc)
        except (PermissionError, ValueError) as exc:
            return _credential_value_error_outcome(exc, sent_requests=0)
        # 参数校验已完成；发出任一请求后的异常不能投影成 not_started。
        if batch:
            return _execute_extract(self, urls, request)
        return _execute_single_request(self, request, max_chars, credential_use=credential_use)

    # LLM: 每跳重查端点；字面 IP 直接 canonical，不接受 resolver 对已审计地址的替换。
    # 函数用途: 解析 URL 并读取工具副本当前授权，逐跳检查后返回固定 IP 或结构化拒绝。
    def _resolve_pin(self, url: str, *, resolved_by_host: dict[str, tuple[str, ...]] | None = None) -> PinResult:
        """解析一次主机 → 用这"固定 IP 列表"过网关(避免与连接层二次解析的 TOCTOU)→ 返回校验过的 IP 来 pin。

        每个重定向跳也调本函数重新过网关,故内网/metadata 跳转会被拒。
        """
        policy = self.network_egress_policy
        owner = ""
        if self.network_agent is not None:
            from ..contracts.gates.network_safety import cap_network_egress
            from ..user_space.owner_policy import owner_network_scope

            enabled, live = owner_network_scope(self.network_agent)
            if not enabled:
                return PinResult(None, ToolHandlerOutcome("web_fetch", False,
                    "当前空间网络已关闭或授权不可读，未发请求。请核对网络授权。", error_code="NETWORK_ACCESS_DISABLED"))
            if live is not None:
                owner = self.network_agent.home_paths.owner_id or "local/main"
                policy = cap_network_egress(live, policy) if policy is not None and policy != live else live
        dns_error = ""
        try:
            host = (urlsplit(url).hostname or "").lower().strip("[]").rstrip(".")
            literal_ip = _canonical_ip(host)
            resolved = (literal_ip,) if literal_ip else tuple(str(ip) for ip in self.resolver(host))
        except Exception as exc:
            from ..runtime_errors import compact_error_message

            dns_error = compact_error_message(exc)
            host, literal_ip, resolved = "", "", ()
        previous = resolved_by_host.get(host, ()) if resolved_by_host is not None and host else ()
        err = self.network_safety_error(
            "web_fetch", url, lambda _h: resolved,
            replace(self._network_safety_settings(previous_resolved_ips=previous),
                    egress_policy=policy, http_owner=owner)
        )
        if err is not None:
            if dns_error:
                details = dict(err.result_envelope.get("error_details") or {})
                details.setdefault("dns_error", dns_error)
                err.result_envelope["error_details"] = details
                if dns_error not in err.output:
                    err = replace(err, output=f"{err.output} (dns_error: {dns_error})")
            return PinResult(None, err)
        if resolved_by_host is not None and host and not literal_ip and resolved:
            resolved_by_host.setdefault(host, resolved)
        return PinResult(resolved[0] if resolved else None, None)

    # LLM: registry 会在每次调用前把授权注入到工具副本属性；检查前必须从这些当前属性重建设置。
    # 函数用途: 生成这一跳使用的私网授权快照，不复用构造时的旧授权。
    def _network_safety_settings(self, *, previous_resolved_ips: tuple[str, ...] = ()) -> NetworkSafetySettings:
        return NetworkSafetySettings(
            allowed_private_hosts=tuple(self.allowed_private_hosts or ()),
            allow_private_resolution=self.allow_private_resolution,
            gateway_endpoint=self.gateway_endpoint_config,
            previous_resolved_ips=previous_resolved_ips,
            egress_policy=self.network_egress_policy,
        )

    # LLM: 凭据错误保留宿主code/stage，不混成发卡等待；净化覆盖成功/失败正文且在归档前，传输仍逐跳pin。
    # 函数用途: 发起一次HTTP请求，保留可行动的群凭据拒绝原因并移除秘密回显。
    def _fetch_raw_request(
        self,
        request: _WebFetchRequest,
        *,
        credential_use: object | None = None,
    ) -> RawResponseParts | ToolHandlerOutcome:
        raw = FetchRawRequest(tool="web_fetch", url=request.url, method=request.method,
            headers={"User-Agent": "MyAgent-WebFetch/1.0", **request.headers},
            data=None if request.body_text is None else request.body_text.encode("utf-8"), timeout=self.timeout)
        resolved_by_host: dict[str, tuple[str, ...]] = {}
        sent_requests = 0

        # LLM: send 固定原逐跳 pin，不接受任意脚本、库或模型提供的请求回调。
        # 函数用途: 为宿主登录和业务请求复用本工具的实际网络许可。
        def send(raw_request):
            nonlocal sent_requests
            sent_requests += 1
            return self._raw_response(
                raw_request,
                format_http_error=self.format_http_error,
                resolve_pin=lambda hop_url: self._resolve_pin(hop_url, resolved_by_host=resolved_by_host),
            )

        registered_secrets: list[str] = [s for s in request.secrets_to_redact if isinstance(s, str) and s]

        def _record_http_secrets(values, *, from_turn_redaction: bool = False) -> None:
            clean = tuple(dict.fromkeys(v for v in values if isinstance(v, str) and v and v.strip()))
            if not clean:
                return
            for item in clean:
                if item not in registered_secrets:
                    registered_secrets.append(item)
            if credential_use is None:
                return
            with_vals = getattr(getattr(credential_use, "redaction", None), "with_credential_values", None)
            if from_turn_redaction and callable(with_vals) and hasattr(credential_use, "_redaction"):
                credential_use._redaction = with_vals(clean)
                return
            register_values = getattr(credential_use, "register_values", None)
            if callable(register_values):
                register_values(clean)

        try:
            if request.credential_ref and getattr(self, "credential_authenticator", None):
                from ..user_space.task_credential_http import bind_http_credential_secret_sink

                with bind_http_credential_secret_sink(
                    lambda vals: _record_http_secrets(vals, from_turn_redaction=True),
                ):
                    response, secrets = self.credential_authenticator(request.credential_ref, raw, send)
                if secrets:
                    extra = [s for s in secrets if isinstance(s, str) and s and s not in registered_secrets]
                    if extra:
                        _record_http_secrets(extra, from_turn_redaction=False)
            else:
                if registered_secrets:
                    _record_http_secrets(registered_secrets, from_turn_redaction=False)
                response = send(raw)
        except CredentialInputError as exc:
            response = _credential_input_error_outcome(exc)
        except (PermissionError, ValueError) as exc:
            response = _credential_value_error_outcome(exc, sent_requests=sent_requests)
        except (KeyError, TypeError):
            effect = "not_started" if sent_requests == 0 else "failed"
            response = ToolHandlerOutcome(
                "web_fetch",
                False,
                "私人认证记录字段缺失或类型不匹配，无法完成 HTTP 注入；请用 request_credentials(operation=\"status\") 核对原引用。",
                error_code="CREDENTIAL_INPUT_UNAVAILABLE",
                effect_outcome=effect,
                next_action=(
                    f"本次 HTTP 请求状态 effect_outcome={effect}；"
                    "请用 request_credentials(operation=\"status\") 检查原引用后再决定，不要原样盲目重试。"
                ),
            )
        except (OSError, http.client.HTTPException) as exc:
            effect = "not_started" if sent_requests == 0 else "failed"
            code = "TOOL_TIMEOUT" if isinstance(exc, TimeoutError) else "NETWORK_REQUEST_FAILED"
            label = "请求超时" if code == "TOOL_TIMEOUT" else "请求失败"
            response = ToolHandlerOutcome(
                "web_fetch",
                False,
                f"{label}: {type(exc).__name__}",
                error_code=code,
                effect_outcome=effect,
                next_action=(
                    f"HTTP 传输中断（{type(exc).__name__}，effect_outcome={effect}）；"
                    "若请求为非幂等变更操作请先核实远端状态，禁止盲目重放写操作。"
                ),
            )
            if request.credential_ref:
                # 携凭据请求的 DNS/连接/超时只分类为不可达，明确未判定密码错误、未改写凭据状态。
                response.result_envelope["credential_authentication"] = {
                    "outcome": "unreachable", "status": "unreachable", "password_rejected": False,
                    "record_updated": False, "credential_ref": request.credential_ref,
                    "message": "目标不可达（DNS/连接/超时）；未判定密码错误",
                }
        active_secrets = tuple(registered_secrets)
        if isinstance(response, ToolHandlerOutcome) and active_secrets:
            response = replace(
                response,
                output=_redact_secret_echo(response.output, active_secrets),
                result_envelope=_redact_secret_echo(response.result_envelope, active_secrets),
                next_action=_redact_secret_echo(response.next_action, active_secrets),
            )
        elif isinstance(response, RawResponseParts) and active_secrets:
            variants = _secret_echo_variants(active_secrets)
            body = response.body
            for secret in variants:
                body = body.replace(secret.encode("utf-8"), b"[private]")
            headers = {str(k): str(v) for k, v in response.headers.items()}
            for key, value in headers.items():
                for secret in variants:
                    value = value.replace(secret, "[private]")
                headers[key] = value
            response = replace(response, body=body, headers=headers)
        return response

    # LLM: 仅可信宿主替换传输实现；仍须消费逐跳 pin/剩余预算，原默认实现保持晚绑定。
    # 函数用途: 在自定义抓取前核初始授权，并在归档前核取消、期限、最终端点及正文预算。
    def _raw_response(self, request: FetchRawRequest, *, format_http_error, resolve_pin):
        if self.raw_fetcher is None:
            return fetch_raw_response(request, format_http_error=format_http_error, resolve_pin=resolve_pin)
        deadline = time.monotonic() + max(0.0, float(request.timeout))

        def guarded_pin(url):
            from ..user_space.task_credentials import credential_origin

            if request.authorization_origin and credential_origin(url) != request.authorization_origin:
                return PinResult(None, ToolHandlerOutcome("web_fetch", False, "私人认证请求不能跨 origin 重定向", error_code="TOOL_PERMISSION_DENIED"))
            return resolve_pin(url)

        if cancellation_requested():
            return ToolHandlerOutcome("web_fetch", False, "HTTP 请求已取消。", error_code="CANCELLED")
        pin = guarded_pin(request.url)
        if pin.error is not None:
            return pin.error
        if not pin.ip:
            return ToolHandlerOutcome("web_fetch", False, "主机解析失败", error_code="NETWORK_REQUEST_FAILED")
        remaining = deadline - time.monotonic()
        if cancellation_requested() or remaining <= 0:
            code = "CANCELLED" if cancellation_requested() else "TOOL_TIMEOUT"
            return ToolHandlerOutcome("web_fetch", False, "HTTP 请求已取消或超时。", error_code=code)
        # 首跳仅消费一次预检 pin，回跳同一 URL 也必须重新核 DNS/当前授权。
        initial_pin = {request.url: pin}
        response = self.raw_fetcher(replace(request, timeout=remaining), format_http_error=format_http_error,
            resolve_pin=lambda url: initial_pin.pop(url) if url in initial_pin else guarded_pin(url))
        if cancellation_requested() or time.monotonic() >= deadline:
            code = "CANCELLED" if cancellation_requested() else "TOOL_TIMEOUT"
            return ToolHandlerOutcome("web_fetch", False, "HTTP 请求已取消或超时。", error_code=code)
        if isinstance(response, RawResponseParts):
            if len(response.body) > request.max_bytes:
                return ToolHandlerOutcome("web_fetch", False, "响应体过大", error_code="ARTIFACT_TOO_LARGE")
            final_pin = pin if response.url == request.url else guarded_pin(response.url)
            if final_pin.error is not None:
                return final_pin.error
            if not final_pin.ip:
                return ToolHandlerOutcome("web_fetch", False, "主机解析失败", error_code="NETWORK_REQUEST_FAILED")
        if cancellation_requested() or time.monotonic() >= deadline:
            code = "CANCELLED" if cancellation_requested() else "TOOL_TIMEOUT"
            return ToolHandlerOutcome("web_fetch", False, "HTTP 请求已取消或超时。", error_code=code)
        return response

    # LLM: 引用仅由宿主解析，本次 origin/scope 校验失败不发网络；认证头与同名显式头不能混用。
    # 函数用途: 校验 HTTP 参数并在内存中注入授权凭据，不把明文写进工具参数或回执。
    def _request_parts(self, params: dict[str, Any], mode: str, max_chars: int) -> _WebFetchRequest:
        body = params.get("body")
        body_text = None if body is None else _checked_field("body", lambda: scalar_text(
            body,
            name="body",
            max_chars=MAX_BODY_CHARS,
            allow_empty=True,
        ))
        url = _checked_field("url", lambda: self.normalize_url(params.get("url")))
        headers = {} if params.get("headers") is None else _checked_field(
            "headers", lambda: normalize_headers(params.get("headers")))
        secrets = ()
        reference = str(params.get("credential_ref") or "")
        if reference and not getattr(self, "credential_authenticator", None):
            resolver = getattr(self, "credential_resolver", None)
            if resolver is None:
                raise WebFetchFieldError("credential_ref", "凭据注入不可用")
            private_headers, secrets = resolver(reference, url)
            if {key.lower() for key in private_headers} & {key.lower() for key in headers}:
                raise WebFetchFieldError("credential_ref", "不能同时指定同名认证头和凭据引用")
            headers.update(private_headers)
        return _WebFetchRequest(
            url=url,
            method=_checked_field("method", lambda: normalize_method(params.get("method", "GET"))),
            headers=headers,
            secrets_to_redact=secrets,
            credential_ref=reference,
            body_text=body_text,
            fmt=mode,
            max_chars=max_chars,
            refresh=bool(params.get("refresh", False)),
        )

# LLM: 凭据仅存在于本次宿主请求内；secrets_to_redact 只供归档/模型输出前净化，不进入缓存键或工具回执。
# 类用途: 保存已校验 HTTP 请求和本次需要抹除的秘密回显，执行结束即释放。
@dataclass(frozen=True)
class _WebFetchRequest:
    url: str
    method: str
    headers: dict[str, str]
    body_text: str | None
    fmt: str
    max_chars: int
    refresh: bool = False
    secrets_to_redact: tuple[str, ...] = ()
    credential_ref: str = ""
    # 宿主空间池自动匹配结论（无秘密字段外露，仅宿主内部使用）；None 表示未做自动匹配。
    auto_selection: object | None = None


def _credential_input_error_next_action(exc: CredentialInputError) -> str:
    effect = str(exc.effect_outcome or "not_started")
    code = str(exc.code or "CREDENTIAL_INPUT_UNAVAILABLE")
    if exc.diagnostic.get("reason") == "target_not_granted":
        return exc.diagnostic["next_action"]
    if code == "CREDENTIAL_TASK_NOT_ACTIVE":
        return str(exc)
    if code == "TOOL_INVALID_ARGUMENTS":
        return f"本次 HTTP 请求未发送（effect_outcome={effect}）；请修正 credential_ref 或目标 URL 参数后再试。"
    if code in {"CREDENTIAL_NOT_AUTHORIZED", "CREDENTIAL_BINDING_INVALID"}:
        return (
            f"本次 HTTP 请求状态 effect_outcome={effect}；请在原授权会话由本人发起调用，"
            "或用 request_credentials(operation=\"find\", url=\"...\") 核实当前可用引用，禁止盲目原样重试。"
        )
    return (
        f"本次 HTTP 请求状态 effect_outcome={effect}；请先用 request_credentials(operation=\"status\") "
        "核实原引用状态或在新回合继续，勿在聊天发送密码。"
    )


def _credential_input_error_outcome(exc: CredentialInputError) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "web_fetch", False, str(exc), error_code=exc.code, effect_outcome=exc.effect_outcome,
        result_envelope={"credential_error": {"stage": exc.stage, "error_code": exc.code}},
        next_action=_credential_input_error_next_action(exc),
    )


def _credential_value_error_outcome(exc: Exception, *, sent_requests: int) -> ToolHandlerOutcome:
    """将宿主凭据预检或登录阶段的异常按结构化异常类型转为带副作用事实与下一步建议的回执，不匹配自然语言正文。"""
    effect = "not_started" if sent_requests == 0 else "failed"
    explicit_code = str(getattr(exc, "error_code", "") or "")
    if explicit_code in {"CREDENTIAL_INPUT_UNAVAILABLE", "CREDENTIAL_NOT_AUTHORIZED", "CREDENTIAL_BINDING_INVALID"}:
        code = explicit_code
    elif isinstance(exc, PermissionError):
        code = "CREDENTIAL_NOT_AUTHORIZED"
    else:
        code = "CREDENTIAL_INPUT_UNAVAILABLE"
    if code == "CREDENTIAL_NOT_AUTHORIZED":
        hint = "当前会话、发起人或目标站点与凭据授权范围不符；请核对目标 URL origin 或在原授权会话调用，不要猜其它引用。"
    else:
        hint = "请用 request_credentials(operation=\"status\") 检查原引用状态与认证参数（是否过期、已撤销或配置冲突），不要盲目原样重试。"
    message = str(exc)
    detail = message if message else "私人认证未完成、已失效或方案无效。"
    return ToolHandlerOutcome(
        "web_fetch",
        False,
        detail,
        error_code=code,
        effect_outcome=effect,
        result_envelope={
            "credential_error": {
                "stage": "http_preflight" if sent_requests == 0 else "http_login",
                "error_code": code,
                "side_effect_state": effect,
            }
        },
        next_action=f"{detail}（effect_outcome={effect}）{hint}",
    )


def _secret_echo_variants(secrets):
    from .host_output_redaction import credential_echo_variants

    return list(credential_echo_variants(secrets))


# LLM: 保持错误信封结构，只替换字符串值（保留旧 HTTP 对外标记 [private] 兼容）；不把外部响应当控制字段，也不泄露认证回显。
# 函数用途: 清理单条错误文字及嵌套错误证据里的本次秘密，不写文件或发送请求。
def _redact_secret_echo(value, secrets):
    variants = tuple(_secret_echo_variants(secrets))
    if not variants:
        return value
    return _replace_variants(value, variants, "[private]")


def _replace_variants(value, variants: tuple[str, ...], marker: str):
    if isinstance(value, str):
        for secret in variants:
            value = value.replace(secret, marker)
        return value
    if isinstance(value, dict):
        return {_replace_variants(key, variants, marker): _replace_variants(item, variants, marker) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_variants(item, variants, marker) for item in value]
    if isinstance(value, tuple):
        return tuple(_replace_variants(item, variants, marker) for item in value)
    return value


# LLM: 缓存按授权隔离；命中仍重查当前端点，防撤权或动态 Gateway 端口变化泄漏旧响应；锁不覆盖网络。
# 函数用途: 处理单页抓取和格式化，并把实际凭据选择交给原工具审计。
def _execute_single_request(
    tool: WebFetchTool,
    request: _WebFetchRequest,
    max_chars: int,
    *,
    credential_use: object | None = None,
) -> ToolHandlerOutcome:
    # 自动匹配必须在缓存判断之前：命中空间凭据的请求带 credential_ref，绝不读写公共缓存。
    try:
        request = _with_space_credential(tool, request, credential_use)
    except CredentialInputError as exc:
        return _credential_input_error_outcome(exc)
    cache_key = request.method == "GET" and not request.headers and request.body_text is None and not request.credential_ref
    cached = _cache_get(tool, request.url, request.fmt) if cache_key and not request.refresh else None
    cache_hit = cached is not None
    if cached is not None:
        for url in dict.fromkeys((request.url, cached.url)):
            pin = tool._resolve_pin(url)
            if pin.error is not None:
                return pin.error
    response = cached or tool._fetch_raw_request(request, credential_use=credential_use)
    if isinstance(response, ToolHandlerOutcome):
        return _space_credential_outcome(response, request)
    if cache_key and not cache_hit:
        _cache_put(tool, request.url, request.fmt, response)
    result = format_fetch_result(
        FetchFormatRequest(
            tool="web_fetch",
            artifact_root=tool.artifact_root,
            url=request.url,
            response=response,
            fmt=request.fmt,
            max_chars=max_chars,
            cache_hit=cache_hit,
        )
    )
    if response.credential_selection is not None:
        result = replace(result, result_envelope={**result.result_envelope, 'credential_selection': response.credential_selection})
    result = _space_credential_outcome(result, request)
    if response.protected_resource_check is not None:
        result = replace(result, result_envelope={
            **result.result_envelope, 'protected_resource_check': response.protected_resource_check,
        })
    attach_http_advisory(result, HttpRequestParts(
        url=request.url,
        method=request.method,
        headers=request.headers,
        body_text=request.body_text,
        max_chars=max_chars,
    ))
    return result


# LLM: 未给 credential_ref 时才从本空间池按同origin预选；显式同名认证头优先（不自动注入），解析失败按公开请求处理。
#   预选不授权、不解密：选中后仍经原 credential_authenticator 的全部身份/范围/代次门。
# 函数用途: 为单页 web_fetch 自动附加本空间凭据引用或记录“无凭据”结论供 401/403 诊断。
def _with_space_credential(tool: WebFetchTool, request: _WebFetchRequest, credential_use: object | None) -> _WebFetchRequest:
    if request.credential_ref or credential_use is None or not getattr(tool, "credential_authenticator", None):
        return request
    finder = getattr(credential_use, "space_credential_for_url", None)
    if not callable(finder):
        return request
    selection = finder(request.url)
    status = getattr(selection, "status", "")
    if selection is None or status == "disabled":
        return request
    if status == "selected":
        from ..user_space.task_credential_groups import credential_injected_header_names

        if credential_injected_header_names(selection.row) & {str(key).lower() for key in request.headers}:
            return request
        return replace(request, credential_ref=selection.credential_ref, auto_selection=selection)
    return replace(request, auto_selection=selection)


# LLM: 自动选中时只补充选择事实；无可用凭据且服务端回 401/403 时给出“本空间无该系统凭据”三要素诊断，其它结果原样返回。
# 函数用途: 把空间池自动匹配结论并入 web_fetch 回执。
def _space_credential_outcome(result: ToolHandlerOutcome, request: _WebFetchRequest) -> ToolHandlerOutcome:
    selection = request.auto_selection
    if selection is None or not isinstance(result, ToolHandlerOutcome):
        return result
    if getattr(selection, "status", "") == "selected":
        facts = dict(result.result_envelope.get("credential_selection") or {})
        facts.update(schema="credential-selection.v1", auto_resolved=True, requested_credential_ref="",
                     effective_credential_ref=facts.get("effective_credential_ref") or selection.credential_ref,
                     selection_reason=selection.reason, origin=selection.origin, alias=selection.alias,
                     pool_scope=selection.pool_scope)
        return replace(result, result_envelope={**result.result_envelope, "credential_selection": facts})
    status = result.result_envelope.get("http_status")
    if result.ok or status not in (401, 403):
        return result
    from ..user_space.task_credential_groups import space_credential_error

    error = space_credential_error(selection, stage="http_response", effect_outcome=result.effect_outcome or "succeeded")
    diagnostic = {**error.diagnostic, "http_status": status, "unauthenticated_request_sent": True,
                  "credential_attached": False, "message": str(error)}
    return replace(
        result,
        output=f"{error}（目标返回 HTTP {status}，本次为未携带凭据的普通请求。）\n{result.output}",
        error_code="CREDENTIAL_INPUT_UNAVAILABLE",
        result_envelope={**result.result_envelope, "credential_space": diagnostic},
        next_action=(f"本次已发送未携带凭据的普通请求并收到 HTTP {status}；"
                     f"请由本空间成员用 {diagnostic['card_guidance']} 发送安全凭据卡后重试，勿在聊天发送密码。"),
    )


def _extract_urls(tool: WebFetchTool, params: dict[str, Any]) -> list[str]:
    field = "urls" if params.get("urls") is not None else "url"
    urls = _checked_field(field, lambda: normalize_url_list(params.get(field), tool.normalize_url))
    if len(urls) > 16:
        raise WebFetchFieldError("urls", "批量抓取每次最多 16 个 URL，请分批读取")
    return urls


# 批量读取沿单页的逐跳网络闸，共享截止和字节预算。
def _execute_extract(tool: WebFetchTool, urls: list[str], parts: _WebFetchRequest) -> ToolHandlerOutcome:
    max_chars = parts.max_chars
    pages: list[dict[str, Any]] = []
    failures: list[dict[str, str | None]] = []
    deadline, remaining_bytes = time.monotonic() + tool.timeout, 8 * 1024 * 1024
    remaining_urls = []
    resolved_by_host: dict[str, tuple[str, ...]] = {}
    for url in urls:
        if cancellation_requested() or time.monotonic() >= deadline or remaining_bytes <= 0:
            remaining_urls = urls[urls.index(url):]
            break
        response = tool._raw_response(
            FetchRawRequest(
                tool="web_fetch",
                url=url,
                method=parts.method,
                headers={"User-Agent": "MyAgent-WebFetch/1.0", **parts.headers},
                data=None if parts.body_text is None else parts.body_text.encode("utf-8"),
                timeout=max(0.01, deadline - time.monotonic()),
                max_bytes=min(1_000_000, remaining_bytes),
            ),
            format_http_error=tool.format_http_error,
            resolve_pin=lambda hop_url: tool._resolve_pin(hop_url, resolved_by_host=resolved_by_host),
        )
        if isinstance(response, ToolHandlerOutcome):
            failures.append({"url": url, "error_code": response.error_code, "error": response.output})
            continue
        remaining_bytes -= len(response.body)
        try:
            pages.append(page_payload_from_response(tool.artifact_root, url, response, max_chars))
        except (OSError, ValueError) as exc:
            # 端点已响应。本地投影失败无法确认变更类请求的外部效果。
            effect = "failed" if parts.method in {"GET", "HEAD"} else "unknown"
            return ToolHandlerOutcome(
                "web_fetch", False, f"已收到 HTTP 响应，页面结果处理失败（{type(exc).__name__}）：{exc}",
                error_code="TOOL_RUNTIME_ERROR", effect_outcome=effect,
                result_envelope={"http_response_received": True, "pages": pages, "failures": failures},
                next_action="请先核对已返回的页面和目标端状态；变更请求禁止原样盲目重放。",
            )
    payload = {"pages": pages, "failures": failures, "mode": "extract",
               "complete": not failures and not remaining_urls, "remaining_urls": remaining_urls,
               "stop_reason": "cancelled" if cancellation_requested() else "budget" if remaining_urls else ""}
    return ToolHandlerOutcome(
        "web_fetch",
        bool(pages),
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
        result_envelope=payload,
    )


# LLM: 浅拷贝共享内存缓存不能共享授权，当前主机集合和私网开关均属于缓存身份。
# 函数用途: 构造响应缓存的权限隔离键，不保存凭据。
def _response_cache_key(tool: WebFetchTool, url: str, fmt: str) -> tuple[object, ...]:
    return url, fmt, tuple(tool.allowed_private_hosts or ()), tool.allow_private_resolution


# LLM: 按当前授权查缓存并清过期项；锁只保护字典，返回后调用者仍须重查网络门。
# 函数用途: 获取最近使用的缓存响应，并在使用时按 TTL 删除过期项。
def _cache_get(tool: WebFetchTool, url: str, fmt: str) -> RawResponseParts | None:
    if tool.cache_ttl_seconds <= 0:
        return None
    with tool._cache_lock:
        _expire_cache(tool)
        key = _response_cache_key(tool, url, fmt)
        item = tool._cache.get(key)
        if item is None:
            return None
        tool._cache.move_to_end(key)
        return item.response


# LLM: 每工具缓存最多 64 项与 8 MiB 正文，写入时绑定当前授权，不能变为跨权限响应库。
# 函数用途: 保存响应并按 LRU 淘汰超期或超容量内容。
def _cache_put(
    tool: WebFetchTool,
    url: str,
    fmt: str,
    response: RawResponseParts,
) -> None:
    if tool.cache_ttl_seconds <= 0:
        return
    with tool._cache_lock:
        _expire_cache(tool)
        key = _response_cache_key(tool, url, fmt)
        tool._cache[key] = CachedFetch(time.time() + tool.cache_ttl_seconds, response)
        tool._cache.move_to_end(key)
        while len(tool._cache) > 64 or sum(len(item.response.body) for item in tool._cache.values()) > 8 * 1024 * 1024:
            tool._cache.popitem(last=False)


# LLM: 调用方必须已获取缓存锁；此函数不操作文件或网络，只删除 TTL 到期的内存条目。
# 函数用途: 清除过期缓存，避免缓存正文无限期留在工具实例中。
def _expire_cache(tool: WebFetchTool) -> None:
    now = time.time()
    for key in list(tool._cache):
        if tool._cache[key].expires_at <= now:
            del tool._cache[key]


def _web_fetch_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name="web_fetch",
        description="抓网页或调 HTTP API。单页用 url，批量用 urls，大内容存为产物。",
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "完整 HTTP(S) 地址"},
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "最多 16 个地址，自动 extract",
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "markdown", "text", "html", "json", "raw", "extract"],
                    "description": "默认 auto，extract 批量抽取",
                },
                "method": {
                    "type": "string",
                    "enum": ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"],
                    "description": "默认 GET，写操作须过审批门",
                },
                "headers": {"type": "object", "description": "请求头，勿填明文凭据"},
                "credential_ref": {"type": "string", "description": "仅单页用 request_credentials 的引用，勿同时传同名认证头。省略时可匹配本空间同源凭据"},
                "body": {"type": "string", "description": "UTF-8 请求体"},
                "refresh": {"type": "boolean", "default": False, "description": "绕过本地缓存"},
                "max_chars": {"type": "integer", "minimum": 1, "description": "仅限预览字符数"},
            },
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="web",
            use_cases=(
                "已经知道 URL，需要读取网页、在线文档、PDF 或文本内容",
                "搜索后读取候选来源正文，保留可恢复的 artifact 引用",
                "需要 GET/POST/PUT/DELETE 等 HTTP/API 请求",
            ),
            avoid_when=("不知道 URL 时先用 web_search",),
            deferred_summary="按网址读网页",
            keywords=("网页", "打开URL", "fetch", "web_fetch", "markdown", "正文", "在线文档", "PDF", "API", "HTTP", "POST", "GET"),
            examples=(
                '{"tool": "web_fetch", "url": "https://example.com/docs", "mode": "markdown"}',
                '{"tool": "web_fetch", "urls": ["https://example.com/a", "https://example.com/b"], "mode": "extract"}',
                '{"tool": "web_fetch", "url": "https://example.com/api", "method": "POST", "headers": {"Content-Type": "application/json"}, "body": "{\\"name\\": \\"demo\\"}", "mode": "json"}',
            ),
        ),
    )


__all__ = ["WebFetchTool", "WebRuntimeDeps"]
