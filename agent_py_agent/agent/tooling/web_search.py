# LLM: 搜索候选仅是 provider/parser 观察，query_evidence 记录真实条件和覆盖未知，不把 HTML 空结果当来源真空。
# 模块用途: 查询公开搜索来源并回传候选及实际过滤/失败事实；复查仍由模型在原权限和预算内选择。

from __future__ import annotations

import base64
import http.client
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from typing import Any

from ..backends.gateway_request_limits import stdlib_response_socket
from ..common.cancellation import (
    ToolCancelled,
    cancellation_requested,
    register_cancellation_callback,
)
from ..contracts.gates.network_safety import (
    GatewayEndpointConfig,
    NetworkEgressPolicy,
    NetworkSafetySettings,
    _canonical_ip,
    egress_decision,
)
from .models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    TimeoutPolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .web import (
    _default_network_resolver,
    _has_control_chars,
    _network_safety_error,
    _normalize_url,
)
from .web_fetch_runtime import FetchRawRequest, PinResult, fetch_raw_response
from .web_http_helpers import scalar_text

# 搜索查询词最多 512 字符：超长拒绝，防畸形查询。
_MAX_QUERY_CHARS = 512
# 搜索最多返回 10 条结果：够用又不刷屏。
_MAX_SEARCH_RESULT_COUNT = 10
# 搜索页面读取上限 2 MiB：与抓取正文一样有界，超过即报告该来源失败。
_SEARCH_RESPONSE_MAX_BYTES = 2 * 1024 * 1024

# LLM: 本次 provider 调用的宿主出站范围，仅在 owner 出站策略收窄时由 _search_with_providers 设置（按调用上下文隔离，
#   不改共享 provider 对象）；内置 provider 的读取口据此改走与 web_fetch 相同的逐跳校验、固定 IP 传输。
_SEARCH_EGRESS_SCOPE: ContextVar[NetworkSafetySettings | None] = ContextVar("web_search_egress_scope", default=None)


# LLM: 逐跳校验传输拒绝某一跳（owner 出站策略或宿主网络闸）时携带原因码与说明，作为该 provider 的失败记录，不发请求。
# 类用途: 表示一次搜索请求的某跳被网络闸拒绝。
class _SearchEgressDenied(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code, self.message = code, message


@dataclass(frozen=True)
class _SearchResult:
    title: str
    url: str
    snippet: str
    source: str = "duckduckgo_html"


@dataclass(frozen=True)
class _SearchRequest:
    query: str
    limit: int
    allowed_domains: list[str]
    blocked_domains: list[str]


# LLM: observations 只记实际 provider/parser 返回窗口，不携带网络认证或把候选窗口声明成互联网总数。
# 类用途: 保留当前搜索候选、逐来源失败与有界观察。
@dataclass(frozen=True)
class _ProviderSearchResult:
    provider_name: str
    rows: list[dict[str, str]]
    failures: list[dict[str, str]]
    observations: list[dict[str, Any]] = field(default_factory=list)


class WebSearchProvider:
    """Small provider interface for web_search backends.

    这只是搜索来源的“插槽”。DuckDuckGo、Exa、Parallel、Tavily 这类来源都应该长得像
    `search(query, limit) -> list[dict]`，这样以后加来源不用改主工具流程。
    """

    name = "base"
    # Layer 3 传输能力：为 True 表示该 provider 的全部请求都经 _read_search_response（owner 出站策略收窄时逐跳校验、
    #   固定 IP 连接）；自带传输的 provider 不能证明这一点，策略收窄时不使用。
    checked_transport = False

    def search(self, query: str, limit: int) -> list[dict[str, str]]:
        raise NotImplementedError


class DuckDuckGoHtmlProvider(WebSearchProvider):
    """Built-in DuckDuckGo HTML provider that needs no external API key."""

    name = "duckduckgo_html"
    parser_version = "duckduckgo_html.v1"
    # Layer 3：provider 固定出站目标，owner 出站策略按它裁决（与命令代理同一判定）。
    endpoint = ("duckduckgo.com", 443)
    checked_transport = True

    def __init__(self, *, timeout: int):
        self.timeout = timeout

    def search(self, query: str, limit: int) -> list[dict[str, str]]:
        url = "https://duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"User-Agent": "MyAgent-WebSearch/1.0"},
        )
        body = _read_search_response(req, self.timeout)

        parser = _DuckDuckGoHtmlResultParser()
        parser.feed(body)
        return [
            {
                "source": item.source,
                "title": item.title,
                "url": item.url,
                "snippet": item.snippet,
            }
            for item in _dedupe_search_results(parser.results, limit)
        ]


# LLM: Bing HTML 搜索后端(R12-R15 实锤:唯一后端 DuckDuckGo 在常见网络环境
#   对脚本返回 202 反爬挑战页〔0 结果〕→ web_search 全程 TOOL_UNAVAILABLE → 模型
#   被迫退化成抓页面/瞎推断。Bing HTML 在同环境稳定返回真结果,免 API key)。
#   解析按 b_algo 结果块逐块进行——块内取 h2>a(标题+跳转链接)与块内 snippet,
#   保证标题/URL/摘要一一对应,不会跨结果错位(github 产物错位病的同源教训)。
#   provider 插槽设计不变,本类与 DuckDuckGo 并列,_search_with_providers 按序
#   fallback,任一可用即可。
class BingHtmlProvider(WebSearchProvider):
    """Built-in Bing HTML provider that needs no external API key."""

    name = "bing_html"
    parser_version = "bing_html.v1"
    endpoint = ("www.bing.com", 443)
    checked_transport = True

    def __init__(self, *, timeout: int):
        self.timeout = timeout

    def search(self, query: str, limit: int) -> list[dict[str, str]]:
        url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query, "setlang": "en"})
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        body = _read_search_response(req, self.timeout)
        return _parse_bing_results(body, limit)


# 函数用途: Bing 的结果链接是 /ck/a 跳转(真实 URL 在 u 参数,a1+base64url),
#   解出真实 URL;非跳转链接原样返回;解不出返回空串(由调用方丢弃)。
def _decode_bing_redirect(href: str) -> str:
    href = unescape(href or "").strip()
    if "bing.com/ck/a" not in href:
        return href
    encoded = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query).get("u", [""])[0]
    if not encoded.startswith("a1"):
        return ""
    payload = encoded[2:]
    try:
        return base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8", "replace")
    except (ValueError, UnicodeDecodeError):
        return ""


# 函数用途: 把 Bing 结果页按 b_algo 块切开,块内提取标题/真实URL/摘要(逐块对应,
#   绝不跨结果错位);URL 过 _normalize_url 安全校验,解不出的块跳过。
def _parse_bing_results(html: str, limit: int) -> list[dict[str, str]]:
    starts = [m.start() for m in re.finditer(r'<li class="b_algo"', html)]
    rows: list[dict[str, str]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(html)
        block = html[start:end]
        link = re.search(r'<h2[^>]*>\s*<a[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not link:
            continue
        url = _decode_bing_redirect(link.group(1))
        try:
            url = _normalize_url(url) if url else ""
        except ValueError:
            url = ""
        title = _clean_search_text(re.sub(r"<[^>]+>", " ", link.group(2)))
        if not url or not title:
            continue
        snippet_match = re.search(
            r'<p class="b_lineclamp[^"]*"[^>]*>(.*?)</p>', block, re.DOTALL
        ) or re.search(r'<div class="b_caption"[^>]*>.*?<p[^>]*>(.*?)</p>', block, re.DOTALL)
        snippet = _clean_search_text(re.sub(r"<[^>]+>", " ", snippet_match.group(1))) if snippet_match else ""
        rows.append({"source": "bing_html", "title": title, "url": url, "snippet": snippet})
        if len(rows) >= limit:
            break
    return rows


class _DuckDuckGoHtmlResultParser(HTMLParser):

    def __init__(self) -> None:
        super().__init__()
        self.results: list[_SearchResult] = []
        self._active_link_url = ""
        self._active_link_text: list[str] = []
        self._active_snippet = False
        self._snippet_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = {key: value or "" for key, value in attrs}
        classes = set(attrs_map.get("class", "").split())
        if tag == "a" and "result__a" in classes:
            self._active_link_url = _search_result_url(attrs_map.get("href", ""))
            self._active_link_text = []
            return
        if "result__snippet" in classes:
            self._active_snippet = True
            self._snippet_text = []

    def handle_data(self, data: str) -> None:
        if self._active_link_url:
            self._active_link_text.append(data)
        elif self._active_snippet:
            self._snippet_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._active_link_url:
            title = _clean_search_text(" ".join(self._active_link_text))
            if title:
                self.results.append(_SearchResult(title=title, url=self._active_link_url, snippet=""))
            self._active_link_url = ""
            self._active_link_text = []
            return
        if self._active_snippet and tag in {"a", "div", "span"}:
            snippet = _clean_search_text(" ".join(self._snippet_text))
            if snippet and self.results and not self.results[-1].snippet:
                last = self.results[-1]
                self.results[-1] = _SearchResult(title=last.title, url=last.url, snippet=snippet)
            self._active_snippet = False
            self._snippet_text = []


def _normalize_query(value: Any) -> str:
    query = scalar_text(value, name="query", max_chars=_MAX_QUERY_CHARS)
    if _has_control_chars(query):
        raise ValueError("query 包含不支持的控制字符")
    return query


def _search_limit(value: Any, configured_max: int) -> int:
    try:
        limit = int(value) if value not in (None, "") else configured_max
    except (TypeError, ValueError):
        limit = configured_max
    return max(1, min(configured_max, _MAX_SEARCH_RESULT_COUNT, limit))


def _normalize_domain_filter(value: Any, *, name: str) -> list[str]:
    if value in (None, ""):
        return []
    raw_items = value if isinstance(value, list) else [value]
    domains: list[str] = []
    for raw in raw_items:
        domain = scalar_text(raw, name=name, max_chars=253).lower()
        if _has_control_chars(domain):
            raise ValueError(f"{name} 包含不支持的控制字符")
        if "://" in domain:
            host = urllib.parse.urlsplit(domain).hostname or ""
            domain = host.lower()
        domain = domain.strip(".")
        if not domain or "/" in domain or " " in domain:
            raise ValueError(f"{name} 必须是域名列表")
        domains.append(domain)
    return list(dict.fromkeys(domains))


def _domain_matches(hostname: str, domains: list[str]) -> bool:
    host = hostname.lower().strip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def _filter_search_results(
    results: list[_SearchResult],
    *,
    allowed_domains: list[str],
    blocked_domains: list[str],
) -> list[_SearchResult]:
    if not allowed_domains and not blocked_domains:
        return results
    filtered: list[_SearchResult] = []
    for item in results:
        hostname = urllib.parse.urlsplit(item.url).hostname or ""
        if blocked_domains and _domain_matches(hostname, blocked_domains):
            continue
        if allowed_domains and not _domain_matches(hostname, allowed_domains):
            continue
        filtered.append(item)
    return filtered


def _search_result_url(value: str) -> str:
    if not value:
        return ""
    url = unescape(value.strip())
    parsed = urllib.parse.urlsplit(url)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        query = urllib.parse.parse_qs(parsed.query)
        url = str((query.get("uddg") or [""])[0])
    elif url.startswith("/l/"):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        url = str((query.get("uddg") or [""])[0])
    try:
        return _normalize_url(url)
    except ValueError:
        return ""


def _clean_search_text(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(value or "")).strip()


def _dedupe_search_results(results: list[_SearchResult], limit: int) -> list[_SearchResult]:
    seen: set[str] = set()
    deduped: list[_SearchResult] = []
    for item in results:
        if not item.url or item.url in seen:
            continue
        seen.add(item.url)
        deduped.append(item)
        if len(deduped) >= limit:
            break
    return deduped


class WebSearchTool(BaseTool):

    def __init__(self, *, max_results: int = 5, timeout: int, providers: list[WebSearchProvider] | None = None,
                 gateway_endpoint_config: GatewayEndpointConfig | None = None, allowed_private_hosts: object = ()):
        # 宿主部署 allowed_private_hosts（与 web_fetch 同源，可为实时读取回调）：owner 出站收窄时预检与逐跳判定同一私网授权。
        provider = allowed_private_hosts if callable(allowed_private_hosts) else None
        self._allowed_private_hosts_provider = provider
        self._extra_private_hosts: tuple[str, ...] = ()
        self._allowed_private_hosts: tuple[str, ...] = () if provider is not None else tuple(
            item for item in (allowed_private_hosts or ()) if isinstance(item, str))
        self.max_results = max(1, min(_MAX_SEARCH_RESULT_COUNT, max_results))
        self.timeout = timeout
        # 本机 Gateway 端点配置（与 web_fetch 同源）；owner 出站策略收窄时逐跳 G6 判定使用。
        self.gateway_endpoint_config = gateway_endpoint_config or GatewayEndpointConfig()
        # 多后端冗余(Bing 首选,DuckDuckGo 兜底):任一可用即可,告别单点故障。
        self.providers = providers or [
            BingHtmlProvider(timeout=timeout),
            DuckDuckGoHtmlProvider(timeout=timeout),
        ]
        # Layer 3：registry 写入请求副本的 owner 出站策略；None 表示不施加 owner 出站层（旧行为）。
        self.network_egress_policy = None
        self.model_spec = ToolModelSpec(
            name="web_search",
            description="搜网页链接、标题和摘要。域名筛选互斥，正文用 web_fetch。",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "公开搜索词",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": self.max_results,
                        "description": "结果数上限",
                    },
                    "allowed_domains": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "仅这些域名及子域",
                    },
                    "blocked_domains": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "排除这些域名及子域",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            hints=ToolModelHints(
                category="web",
                use_cases=(
                    "不知道具体 URL 时，先搜索公开来源候选，再用 web_fetch 读取",
                    "研究论文、项目资料、文档和新闻入口时获取可核验链接",
                ),
                avoid_when=("已经有确定 URL 或 API 地址时，直接用 web_fetch",),
                deferred_summary="搜公开网页",
                keywords=("搜索", "网页搜索", "查找来源", "search", "web_search", "公开来源", "候选链接"),
                examples=(
                    '{"tool": "web_search", "query": "open model reasoning paper arxiv", "limit": 5}',
                    '{"tool": "web_search", "query": "project weekly ranking 20260105", "allowed_domains": ["example.com"]}',
                ),
            ),
        )
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy("read_only"),
            timeout_policy=TimeoutPolicy(self.timeout),
            concurrency_policy=ConcurrencyPolicy("parallel_safe"),
            resource_scopes=ResourceScopePolicy(
                parameter_names=("query",),
                parameter_kinds={"query": "logical"},
            ),
            output_policy=OutputPolicy(trust="external_data"),
        )

    # LLM: 实际条件及查询观察进入原结果/归档，复查不自动执行；失败仍使用原工具错误码。
    # 函数用途: 执行一次已声明网页搜索并如实报告覆盖未知。
    # LLM: 与 web_fetch 同一合同：动态配置由 provider 实时提供（撤权对下一次请求立即生效），逐调用临时授权独立保存在
    #   _extra_private_hosts 中合并读取；无 provider 时为静态元组。
    # 函数用途: 返回当前生效的宿主私网白名单元组。
    @property
    def allowed_private_hosts(self) -> tuple[str, ...]:
        provider = self._allowed_private_hosts_provider
        if not callable(provider):
            return self._allowed_private_hosts
        return tuple(dict.fromkeys([*(provider() or ()), *self._extra_private_hosts]))

    # LLM: 直接赋值仅在无动态 provider 时更新静态白名单；有 provider 时仅由 _extra_private_hosts 承载临时授权。
    # 函数用途: 兼容注册表逐调用热注入与还原私网授权。
    @allowed_private_hosts.setter
    def allowed_private_hosts(self, value: object) -> None:
        items = tuple(item for item in value if isinstance(item, str)) if isinstance(
            value, (list, tuple, set, frozenset)) else ()
        if callable(self._allowed_private_hosts_provider):
            base = set(self._allowed_private_hosts_provider() or ())
            self._extra_private_hosts = tuple(item for item in items if item not in base)
        else:
            self._allowed_private_hosts = items

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        try:
            request = _search_request_from_params(params, self.max_results)
        except ValueError as exc:
            return ToolHandlerOutcome("web_search", False, str(exc), error_code="TOOL_INVALID_ARGUMENTS")

        try:
            provider_result = _search_with_providers(
                self.providers,
                request.query,
                request.limit,
                allowed_domains=request.allowed_domains,
                blocked_domains=request.blocked_domains,
                egress_policy=self.network_egress_policy,
                gateway_endpoint=self.gateway_endpoint_config,
                allowed_private_hosts=self.allowed_private_hosts,
            )
        except ToolCancelled:
            return ToolHandlerOutcome(
                "web_search",
                False,
                "CANCELLED: 网页搜索已取消。",
                error_code="CANCELLED",
            )
        if not provider_result.rows:
            payload = {"query": request.query, "provider_failures": provider_result.failures,
                       "query_evidence": _web_query_evidence(provider_result, request, 0)}
            payload["query"] = payload["query_evidence"]["conditions"]["query"]
            if provider_result.failures:
                # 所有 provider 都抛异常(网络/HTTP/反爬挑战)→ 工具暂时不可用,可重试或改用 web_fetch
                return ToolHandlerOutcome("web_search", False, json.dumps(payload, ensure_ascii=False), error_code="TOOL_UNAVAILABLE",
                                          result_envelope={"query_evidence": payload["query_evidence"]})
            # provider 正常响应但查询无匹配→不是工具故障,是"搜索无结果";ok=True 避免被当成工具坏了而放弃
            payload["query"] = payload["query_evidence"]["conditions"]["query"]
            payload["results"] = []
            payload["note"] = "搜索无匹配结果(也可能是来源限流返回空)。换更具体/不同关键词重试,或改用 web_fetch 直接抓已知 URL。"
            return ToolHandlerOutcome("web_search", True, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                                      result_envelope={"query_evidence": payload["query_evidence"]})
        results = _normalized_provider_results(provider_result)
        results = _filter_search_results(results, allowed_domains=request.allowed_domains, blocked_domains=request.blocked_domains)
        payload = _search_payload(provider_result, request, _dedupe_search_results(results, request.limit))
        return ToolHandlerOutcome("web_search", True, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                                      result_envelope={"query_evidence": payload["query_evidence"]})


def _search_request_from_params(params: dict[str, Any], max_results: int) -> _SearchRequest:
    allowed_domains = _normalize_domain_filter(params.get("allowed_domains"), name="allowed_domains")
    blocked_domains = _normalize_domain_filter(params.get("blocked_domains"), name="blocked_domains")
    if allowed_domains and blocked_domains:
        raise ValueError("allowed_domains 和 blocked_domains 不能同时使用")
    return _SearchRequest(
        query=_normalize_query(params.get("query")),
        limit=_search_limit(params.get("limit"), max_results),
        allowed_domains=allowed_domains,
        blocked_domains=blocked_domains,
    )


# LLM: provider 是否命中必须在域名过滤之后判断；未满足用户范围时继续下个真实来源。宿主下发了 owner 出站层（普通 owner
#   一律下发，open 也不例外；管理员只在收窄时下发）就走逐跳校验传输，永久基线（metadata、本机 Gateway 端口）每跳都裁决。
# 函数用途: 搜索并过滤来源，避免第一家返回无关域名就挡住后面的有效结果。
def _search_with_providers(
    providers: list[WebSearchProvider], query: str, limit: int, *,
    allowed_domains: list[str] | None = None, blocked_domains: list[str] | None = None,
    egress_policy: NetworkEgressPolicy | None = None,
    gateway_endpoint: GatewayEndpointConfig | None = None,
    allowed_private_hosts: tuple[str, ...] = (),
) -> _ProviderSearchResult:
    failures: list[dict[str, str]] = []
    observations: list[dict[str, Any]] = []
    restricted = egress_policy is not None
    scope = (NetworkSafetySettings(gateway_endpoint=gateway_endpoint or GatewayEndpointConfig(), egress_policy=egress_policy,
                                   allowed_private_hosts=allowed_private_hosts)
             if restricted else None)
    for provider in providers:
        if cancellation_requested():
            raise ToolCancelled("cancelled")
        denied = _provider_egress_denial(provider, egress_policy, allowed_private_hosts)
        if denied is not None:
            failures.append(denied)
            continue
        token = _SEARCH_EGRESS_SCOPE.set(scope)
        try:
            rows = provider.search(query, limit)
        except ToolCancelled:
            raise
        except _SearchEgressDenied as exc:
            failures.append({"provider": provider.name, "error": exc.code, "message": exc.message})
            continue
        except urllib.error.HTTPError as exc:
            failures.append({"provider": provider.name, "error": f"HTTP {exc.code}"})
            continue
        except (urllib.error.URLError, TimeoutError, Exception) as exc:
            failures.append({"provider": provider.name, "error": exc.__class__.__name__})
            continue
        finally:
            _SEARCH_EGRESS_SCOPE.reset(token)
        observations.append({"provider": provider.name, "returned_count": len(rows),
                             "parser_version": str(getattr(provider, "parser_version", "unknown"))})
        if rows:
            candidate = _ProviderSearchResult(provider.name, rows, failures)
            valid = _filter_search_results(_normalized_provider_results(candidate),
                                            allowed_domains=allowed_domains or [], blocked_domains=blocked_domains or [])
            urls = {item.url for item in valid}
            filtered = [row for row in rows if str(row.get("url", "")) in urls]
            if filtered:
                return _ProviderSearchResult(provider.name, filtered, failures, observations)
    return _ProviderSearchResult("", [], failures, observations)


# LLM: 宿主下发 owner 出站层时（含普通 owner 的 open），每个 provider 的固定目标先过同一判定；未声明目标的 provider 按目标
#   不合法拒绝（失败关闭），自带传输的 provider 不能逐跳执行永久基线，同样拒绝。
#   宿主部署 allowed_private_hosts 与宿主抓取工具、出站代理同一私网授权口径一并传入（只在 public_only 下作私网授权）。
#   拒绝作为该 provider 的失败记录（原因码 + 完整说明），全部被拒时工具按既有 TOOL_UNAVAILABLE 如实返回。
# 函数用途: 返回 provider 被 owner 出站策略拒绝时的失败记录，放行时返回 None。
def _provider_egress_denial(provider: WebSearchProvider, policy: NetworkEgressPolicy | None,
                            allowed_private_hosts: tuple[str, ...] = ()) -> dict[str, str] | None:
    if policy is None:
        return None
    if getattr(provider, "checked_transport", False) is not True:
        # 自带传输的 provider 无法让每一跳都经宿主判定与固定 IP 连接：收窄策略下不使用（失败关闭）。
        return {"provider": provider.name, "error": "EGRESS_TRANSPORT_UNCHECKED",
                "message": "该搜索来源不经宿主逐跳出站校验传输；owner 出站策略收窄时不能使用，请改用内置搜索来源或 web_fetch。"}
    endpoint = getattr(provider, "endpoint", None)
    host, port = endpoint if isinstance(endpoint, tuple) and len(endpoint) == 2 else ("", 0)
    decision = egress_decision(host, port, policy, resolver=_default_network_resolver,
                               allowed_private_hosts=allowed_private_hosts)
    if decision.allowed:
        return None
    return {"provider": provider.name, "error": decision.code, "message": decision.message()}


# LLM: 由停止线程调用，只断开 socket 让读取立刻返回；关闭留给读取线程。响应的 close 要等读取线程放开缓冲锁，
#   在停止线程里 close 会一直等到读超时，对端慢慢发时没有尽头。正文已读完时没有 socket，无需唤醒。
# 函数用途: 唤醒正在等搜索来源数据的读取线程。
def _wake_search_reader(response: Any) -> None:
    transport = stdlib_response_socket(response)
    if transport is not None:
        transport.shutdown(socket.SHUT_RDWR)


# LLM: 搜索 HTML 与抓取正文一样必须有读取上限；超过容量报告来源失败，不能先读完再切片。有 owner 出站层时改走逐跳
#   校验传输（每跳含重定向都过同一网络闸并固定连接 IP）；无 owner 出站层（管理员未收窄）时 urlopen 路径逐字节不变。
# 函数用途: 可取消地读取最多 2 MiB 搜索页面，避免异常上游撑爆内存。
def _read_search_response(request: urllib.request.Request, timeout: int) -> str:
    if cancellation_requested():
        raise ToolCancelled("cancelled")
    scope = _SEARCH_EGRESS_SCOPE.get()
    if scope is not None:
        return _read_checked_search_response(request, timeout, scope)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        with register_cancellation_callback(lambda: _wake_search_reader(response)):
            try:
                body = response.read(_SEARCH_RESPONSE_MAX_BYTES + 1)
                if len(body) > _SEARCH_RESPONSE_MAX_BYTES:
                    raise ValueError("搜索响应超过 2 MiB 上限")
            except (OSError, ValueError, http.client.HTTPException) as exc:
                if cancellation_requested():
                    raise ToolCancelled("cancelled") from exc
                raise
    if cancellation_requested():
        raise ToolCancelled("cancelled")
    return body.decode("utf-8", "replace")


# LLM: 复用 web_fetch 的逐跳传输：每跳（含重定向）先过同一网络闸（owner 出站策略、Gateway 端口与本机探针、DNS 重绑定），
#   再由宿主连接器直连或通过代理连接固定 IP，TLS 仍用原主机名。结构化失败转回原 provider 失败口径。
# 函数用途: 在 owner 出站策略收窄时读取一次搜索页面。
def _read_checked_search_response(request: urllib.request.Request, timeout: int, settings: NetworkSafetySettings) -> str:
    resolved_by_host: dict[str, tuple[str, ...]] = {}
    raw = fetch_raw_response(
        FetchRawRequest("web_search", request.full_url, request.get_method(), dict(request.header_items()), None,
                        timeout, max_bytes=_SEARCH_RESPONSE_MAX_BYTES),
        format_http_error=_search_http_error,
        resolve_pin=lambda url: _search_pin(url, settings, resolved_by_host),
    )
    if not isinstance(raw, ToolHandlerOutcome):
        if cancellation_requested():
            raise ToolCancelled("cancelled")
        return raw.body.decode("utf-8", "replace")
    code = raw.reported_error_code or raw.error_code
    status = raw.result_envelope.get("http_status")
    if code == "CANCELLED" or cancellation_requested():
        raise ToolCancelled("cancelled")
    if isinstance(status, int):
        raise urllib.error.HTTPError(request.full_url, status, "", None, None)  # type: ignore[arg-type]
    if "network_safety_gate" in raw.result_envelope or code.startswith("EGRESS_UPSTREAM_"):
        raise _SearchEgressDenied(code, raw.output)
    if code == "TOOL_TIMEOUT":
        raise TimeoutError("搜索请求超时")
    if code == "ARTIFACT_TOO_LARGE":
        raise ValueError("搜索响应超过 2 MiB 上限")
    raise urllib.error.URLError(code or "NETWORK_REQUEST_FAILED")


# LLM: 与 WebFetchTool._resolve_pin 同一做法：只解析一次并用这组地址过闸，同主机后续跳带上首次解析结果防重绑定。
# 函数用途: 返回搜索请求某一跳的固定连接 IP 或结构化拒绝。
def _search_pin(url: str, settings: NetworkSafetySettings, resolved_by_host: dict[str, tuple[str, ...]]) -> PinResult:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().strip("[]").rstrip(".")
        literal_ip = _canonical_ip(host)
        resolved = (literal_ip,) if literal_ip else tuple(str(ip) for ip in _default_network_resolver(host))
    except Exception:
        host, literal_ip, resolved = "", "", ()
    previous = resolved_by_host.get(host, ()) if host else ()
    hop_settings = NetworkSafetySettings(gateway_endpoint=settings.gateway_endpoint, egress_policy=settings.egress_policy,
                                         allowed_private_hosts=settings.allowed_private_hosts,
                                         previous_resolved_ips=previous)
    error = _network_safety_error("web_search", url, lambda _host: resolved, hop_settings)
    if error is not None:
        return PinResult(None, error)
    if host and not literal_ip and resolved:
        resolved_by_host.setdefault(host, resolved)
    return PinResult(resolved[0] if resolved else None, None)


# 函数用途: 逐跳传输遇到 HTTP 错误状态时返回结构化失败（状态码由传输层写入 http_status），交回 provider 失败口径。
def _search_http_error(tool: str, error: urllib.error.HTTPError, _preview_chars: int) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(tool, False, f"HTTP {error.code}", error_code="NETWORK_REQUEST_FAILED")


def _normalized_provider_results(provider_result: _ProviderSearchResult) -> list[_SearchResult]:
    return [
        _SearchResult(
            title=str(item.get("title", "")),
            url=str(item.get("url", "")),
            snippet=str(item.get("snippet") or item.get("description") or ""),
            source=str(item.get("source") or provider_result.provider_name),
        )
        for item in provider_result.rows
    ]


# LLM: 公开查询条件脱敏后与原候选共用一个回执，不另存解析账本。
# 函数用途: 渲染网页搜索候选及实际查询观察。
def _search_payload(
    provider_result: _ProviderSearchResult,
    request: _SearchRequest,
    results: list[_SearchResult],
) -> dict[str, Any]:
    return {
        "query_evidence": _web_query_evidence(provider_result, request, len(results)),
        "engine": provider_result.provider_name,
        "query": _web_query_evidence(provider_result, request, len(results))["conditions"]["query"],
        "provider_failures": provider_result.failures,
        "results": [
            {"source": item.source, "title": item.title, "url": item.url, "snippet": item.snippet}
            for item in results
        ],
    }


# LLM: provider 的返回窗口不是互联网总数；未知 parser/失败单列，不从页面正文断言完整空集合。
# 函数用途: 汇总真实网页搜索条件和 provider 窗口观察，不额外执行网络查询。
def _web_query_evidence(provider_result: _ProviderSearchResult, request: _SearchRequest, returned: int) -> dict:
    from .query_evidence import QueryObservation, query_evidence
    evidence = query_evidence(QueryObservation(
        source="web_search", conditions={"query": request.query, "limit": request.limit,
            "allowed_domains": request.allowed_domains, "blocked_domains": request.blocked_domains},
        returned_count=returned, observed_count=len(provider_result.rows), coverage="provider_window",
        parser_version="web_search_provider_projection.v1",
        error_code="TOOL_UNAVAILABLE" if not returned and provider_result.failures else '',
        count_unit="candidate_urls",
    ))
    evidence["provider_observations"] = provider_result.observations
    evidence["provider_failures"] = provider_result.failures
    return evidence
