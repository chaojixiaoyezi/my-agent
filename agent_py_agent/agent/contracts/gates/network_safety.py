# LLM: 所有宿主 HTTP 出站目标都经此结构化闸；G6 仅依靠端口、本机探针事实，不能与私网授权合并。
# 模块用途: 集中判定 DNS、私网及本机 Gateway 端口边界，任何放行调整都要同步覆盖 web_fetch。
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import urlparse

from ...common.value_parsing import text_value as _text
from .models import GateDecision, GateFinding

NetworkResolver = Callable[[str], Iterable[object]]
LocalAddressProbe = Callable[[str], bool | None]
GatewayPortState = Literal["known", "not_applicable", "unavailable"]

_GATE = "network_safety"
_DEFAULT_GATEWAY_PROTOCOL_PORT = 8420
_DEFAULT_PROTECTED_GATEWAY_PORT = _DEFAULT_GATEWAY_PROTOCOL_PORT
_PRIVATE_HOSTS = frozenset({"localhost"})
_ALWAYS_BLOCKED_HOSTS = frozenset({"metadata.google.internal", "metadata.goog"})
_ALWAYS_BLOCKED_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::ffff:169.254.0.0/112"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
PERMANENT_BLOCKED_HOSTS = _ALWAYS_BLOCKED_HOSTS
PERMANENT_BLOCKED_NETWORKS = _ALWAYS_BLOCKED_NETWORKS
PERMANENT_LOOPBACK_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::ffff:127.0.0.0/104"),
)
DEFAULT_PROTECTED_GATEWAY_PORT = _DEFAULT_PROTECTED_GATEWAY_PORT
_IPV4_PART_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)$")
PrivateAllowlistEntry = str | ipaddress.IPv4Network | ipaddress.IPv6Network
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_RFC2544_BENCHMARK_NETWORK = ipaddress.ip_network("198.18.0.0/15")


# LLM: 配置端口只作进程内 G4 注册表的补充事实；不要把进程状态或本机地址发现藏进这个配置对象。
# 类用途: 传递 TUI/跨进程部署使用的 Gateway 配置端口，运行端口由调用层动态读取。
@dataclass(frozen=True)
class GatewayEndpointConfig:
    configured_port: object = None


# LLM: 私网授权与 Gateway 端点来源是两条独立事实；不要把允许访问私网解释成可访问本机 Gateway。
# 类用途: 将网络工具的 allowlist、开关和 Gateway 配置作为一次请求的不可变策略输入。
@dataclass(frozen=True)
class NetworkSafetySettings:
    allowed_private_hosts: Iterable[str] = ()
    allow_private_resolution: bool | None = None
    gateway_endpoint: GatewayEndpointConfig = GatewayEndpointConfig()
    previous_resolved_ips: Iterable[str] = ()
    # Layer 3：本次调用 owner 的出站策略（宿主下发）；None 表示无 owner 层，原闸逐字节不变。
    egress_policy: NetworkEgressPolicy | None = None
    http_owner: str = ""


# LLM: G6 仅用结构化端口状态和逐目标本机探针；N/A 不查，未知端口只拒已确认本机地址。
# 类用途: 汇总网络请求、DNS 回答、受保护端口和本机探测回调，供纯安全闸判断。
@dataclass(frozen=True)
class NetworkSafetyFacts:
    url: object
    resolver: NetworkResolver
    allowed_private_hosts: Iterable[str] = ()
    previous_resolved_ips: Iterable[str] = ()
    allow_private_resolution: bool = False
    allow_benchmark_resolution: bool = True
    gateway_ports: Iterable[int] = ()
    gateway_port_state: GatewayPortState = "not_applicable"
    gateway_port_source: str = "none"
    local_address_probe: LocalAddressProbe | None = None
    egress_policy: NetworkEgressPolicy | None = None
    http_owner: str = ""
    private_resolution_disabled: bool = False


# LLM: 无 owner 出站策略时直接走原闸（逐字节不变）；有策略时 owner allow 中与本端口相符的条目先并入私网授权，
#   原闸放行后再叠加 owner 层（mode/allow/deny/denied_ports），元数据与 Gateway 端口仍由原闸先拒。
# 函数用途: 统一决定 URL 是否可访问，宿主 HTTP 工具与出站代理对同一 owner 策略得出相同结论。
def evaluate_network_safety_gate(facts: NetworkSafetyFacts) -> GateDecision:
    policy = facts.egress_policy
    if policy is None:
        return _evaluate_baseline_network_safety_gate(facts)
    try:
        port = _url_port(facts.url)
    except ValueError:
        # 与原闸同一结构化拒绝：非法/越界端口不能以异常形式逃出闸门（被调用方误归为凭据或参数错误）。
        return _deny("NETWORK_PORT_INVALID", {"url": _text(facts.url)})
    grants = _egress_private_grants(policy, port)
    if grants:
        facts = replace(facts, allowed_private_hosts=(*_string_items(facts.allowed_private_hosts), *grants))
    # 受管 HTTP 的私网判定只由 egress_decision 执行（显式关闭 allow_private_resolution=False 时保留私网拦截）。
    if facts.http_owner and not facts.private_resolution_disabled:
        facts = replace(facts, allow_private_resolution=True)
    decision = _evaluate_baseline_network_safety_gate(facts)
    if not decision.allowed:
        return decision
    return _owner_egress_gate(facts, policy, decision, port)


# LLM: 端口先严格校验；私网匹配复用纯解析器，G6 与永久元数据禁止项不受授权影响。
# 函数用途: 原有宿主网络闸本体，判断 URL 的 scheme、主机、私网、重绑定与 Gateway 端口。
def _evaluate_baseline_network_safety_gate(facts: NetworkSafetyFacts) -> GateDecision:
    try:
        parsed = urlparse(_text(facts.url))
        if parsed.port == 0:
            return _deny("NETWORK_PORT_INVALID", {"url": _text(facts.url)})
    except ValueError:
        return _deny("NETWORK_PORT_INVALID", {"url": _text(facts.url)})
    scheme = _text(parsed.scheme).lower()
    if scheme == "file":
        return _deny("NETWORK_FILE_URL_BLOCKED", {"scheme": scheme})
    if scheme not in {"http", "https"}:
        return _deny("NETWORK_SCHEME_BLOCKED", {"scheme": scheme})

    host = _normalize_host(parsed.hostname)
    if not host:
        return _deny("NETWORK_HOST_REQUIRED", {"scheme": scheme})
    if _is_always_blocked_hostname(host):
        return _deny("NETWORK_ALWAYS_BLOCKED_HOST", {"host": host})

    allowed_private_hosts = _parse_private_allowlist(facts.allowed_private_hosts)
    private_host_allowed = private_host_or_ip_is_allowlisted(host, facts.allowed_private_hosts)
    literal_ip = _canonical_ip(host)
    if literal_ip:
        return _literal_host_decision(host, literal_ip, facts, private_host_allowed)

    if _is_private_hostname(host) and not private_host_allowed and not facts.allow_private_resolution:
        return _deny("NETWORK_PRIVATE_HOST_BLOCKED", {"host": host})
    return _resolved_host_decision(host, facts, _host_is_allowlisted(host, allowed_private_hosts))


# LLM: 域名 DNS 结果会被 pin；永久拦截与旧私网策略先保留，之后叠加独立 Gateway 端口检查。
# 函数用途: 校验一个域名解析结果，拒绝重绑定和本机 Gateway 端口目标。
def _resolved_host_decision(host: str, facts: NetworkSafetyFacts, private_host_allowed: bool) -> GateDecision:
    resolved = _resolve_host(facts.resolver, host)
    if isinstance(resolved, GateDecision):
        return resolved

    previous = _canonical_ip_list(facts.previous_resolved_ips)
    code, blocked_ip = _resolved_block(host, resolved, previous, private_host_allowed, facts)
    if blocked_ip:
        return _deny(code, _resolved_evidence(host, resolved, previous, blocked_ip))
    gateway_denial = _gateway_port_denial(facts, resolved)
    if gateway_denial is not None:
        return gateway_denial
    return _allow_resolved_host(host, resolved, previous, facts)


# LLM: 永久禁止先判；非显式域名的公网到私网翻转即使开启总开关或网段授权也必须拒绝。
# 函数用途: 找出 DNS 结果中违反授权或重绑定规则的第一个地址。
def _resolved_block(
    host: str,
    resolved: tuple[str, ...],
    previous: tuple[str, ...],
    private_host_allowed: bool,
    facts: NetworkSafetyFacts,
) -> tuple[str, str]:
    always_blocked_ip = _first_always_blocked_ip(resolved)
    if always_blocked_ip:
        return "NETWORK_ALWAYS_BLOCKED_IP", always_blocked_ip
    if previous and not private_host_allowed and not any(_is_private_ip(ip) for ip in previous):
        rebound = next((ip for ip in resolved if _is_private_ip(ip)), "")
        if rebound:
            return "NETWORK_DNS_REBINDING_BLOCKED", rebound
    blocked_ip = _first_blocked_ip(
        resolved,
        private_host_allowed,
        facts.allow_private_resolution,
        facts.allow_benchmark_resolution,
        _parse_private_allowlist(facts.allowed_private_hosts),
        host=host,
    )
    code = "NETWORK_DNS_REBINDING_BLOCKED" if previous else "NETWORK_PRIVATE_IP_BLOCKED"
    return (code, blocked_ip) if blocked_ip else ("", "")


# LLM: 回执记录域名显式授权，不把 localhost 的 IP 预检例外误记为域名总授权。
# 函数用途: 返回本次已检查 DNS 地址与授权事实。
def _allow_resolved_host(
    host: str,
    resolved: tuple[str, ...],
    previous: tuple[str, ...],
    facts: NetworkSafetyFacts,
) -> GateDecision:
    return GateDecision.allow(
        _GATE,
        evidence={
            "host": host,
            "resolved_ips": list(resolved),
            "previous_resolved_ips": list(previous),
            "dns_rechecked": bool(previous),
            "private_host_allowed": _host_is_allowlisted(host, _parse_private_allowlist(facts.allowed_private_hosts)),
            "allow_private_resolution": bool(facts.allow_private_resolution),
            "allow_benchmark_resolution": bool(facts.allow_benchmark_resolution),
            "benchmark_resolution_allowed_ips": _benchmark_ips(resolved, facts.allow_benchmark_resolution),
        },
    )


# LLM: 字面 IP 仍先保留永久地址和普通私网拒绝语义；仅在旧规则放行后叠加独立 Gateway 端口判断。
# 函数用途: 检查 URL 直接写出的 IP，并让私网授权不能绕过本机 Gateway 端口保护。
def _literal_host_decision(
    host: str,
    ip: str,
    facts: NetworkSafetyFacts,
    private_host_allowed: bool,
) -> GateDecision:
    if _is_always_blocked_ip(ip):
        return _deny("NETWORK_ALWAYS_BLOCKED_IP", {"host": host, "ip": ip})
    if _is_private_ip(ip) and not private_host_allowed and not facts.allow_private_resolution:
        return _deny("NETWORK_PRIVATE_HOST_BLOCKED", {"host": host, "ip": ip})
    gateway_denial = _gateway_port_denial(facts, (ip,))
    if gateway_denial is not None:
        return gateway_denial
    return GateDecision.allow(
        _GATE,
        evidence={
            "host": host,
            "resolved_ips": [ip],
            "previous_resolved_ips": [],
            "dns_rechecked": False,
            "private_host_allowed": private_host_allowed,
            "allow_private_resolution": bool(facts.allow_private_resolution),
        },
    )


# LLM: 8420 永久受保护；整组已确认本机优先于未知探针，unavailable 拒绝不因地址顺序变化。
# 函数用途: 把受保护端口、本机探针结果和解析后的 IP 组合为 G6 的结构化拒绝。
def _gateway_port_denial(
    facts: NetworkSafetyFacts,
    resolved: Iterable[str],
) -> GateDecision | None:
    endpoint_port = _url_port(facts.url)
    gateway_ports = _valid_gateway_ports(facts.gateway_ports)
    evidence = {
        "target_port": endpoint_port,
        "gateway_ports": list(gateway_ports),
        "gateway_port_state": facts.gateway_port_state,
        "gateway_port_source": facts.gateway_port_source,
        "resolved_ips": list(resolved),
    }
    port_unknown = not gateway_ports and facts.gateway_port_state == "unavailable"
    if not port_unknown and endpoint_port not in gateway_ports and endpoint_port != _DEFAULT_PROTECTED_GATEWAY_PORT:
        return None
    if endpoint_port == _DEFAULT_PROTECTED_GATEWAY_PORT and not gateway_ports:
        evidence["gateway_ports"] = [_DEFAULT_PROTECTED_GATEWAY_PORT]
    local_unknown = False
    for ip in resolved:
        local = _local_address_status(ip, facts.local_address_probe)
        if local is True:
            code = "NETWORK_GATEWAY_PORT_UNAVAILABLE" if port_unknown else "NETWORK_GATEWAY_LOCAL_PORT_BLOCKED"
            return _deny(code, {**evidence, "ip": ip})
        if local is None:
            local_unknown = True
    if local_unknown:
        return _deny("NETWORK_GATEWAY_LOCAL_ADDRESS_UNAVAILABLE", evidence)
    return None


# LLM: 端口注册表和配置只收正整数 TCP 端口；非法值不能变成误匹配或字符串比较。
# 函数用途: 清理受保护端口集合，消除重复项并排除布尔、越界和非整数值。
def _valid_gateway_ports(values: Iterable[object]) -> tuple[int, ...]:
    ports = {
        value
        for value in values
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535
    }
    return tuple(sorted(ports))


# LLM: 默认 HTTP/HTTPS 端口和显式 URL 端口走同一结构化值，与传输层默认端口完全对齐。
# 函数用途: 取出 URL 实际连接端口，供每一跳的 Gateway 目标判断复用。
def _url_port(url: object) -> int | None:
    parsed = urlparse(_text(url))
    if parsed.port is not None:
        return parsed.port
    if not parsed.hostname:
        return None
    return 443 if _text(parsed.scheme).lower() == "https" else 80


# LLM: 回环/未指定地址由 IP 属性直接识别；其他地址（含 NAT64 等 IPv4 投影候选）必须通过调用方逐目标 bind 事实分类。
# 函数用途: 返回本机、非本机或无法确认，原地址或嵌入 IPv4 投影任一确认本机即返回 True，异常或未知返回 None。
def _local_address_status(value: str, probe: LocalAddressProbe | None) -> bool | None:
    address = ip_address_or_none(value)
    if address is None:
        return None
    if address.is_loopback or address.is_unspecified:
        return True
    projected = ipv4_projected(address) or address
    if projected.is_loopback or projected.is_unspecified:
        return True
    if probe is None:
        return None
    candidates = (address,) if projected == address else (address, projected)
    unknown = False
    for candidate in candidates:
        try:
            result = probe(str(candidate))
        except Exception:
            unknown = True
            continue
        if result is True:
            return True
        if not isinstance(result, bool):
            unknown = True
    return None if unknown else False


def _resolve_host(resolver: NetworkResolver, host: str) -> tuple[str, ...] | GateDecision:
    try:
        answers = tuple(_address_text(item) for item in resolver(host))
    except Exception as exc:  # pragma: no cover - defensive boundary normalization
        return _deny("NETWORK_HOST_RESOLUTION_FAILED", {"host": host, "error_type": type(exc).__name__})

    resolved_entries = tuple(_canonical_ip(answer) for answer in answers)
    if any(not entry for entry in resolved_entries):
        return _deny("NETWORK_RESOLVED_IP_INVALID", {"host": host, "answers": list(answers)})
    resolved = _dedupe_ips(resolved_entries)
    if not resolved:
        return _deny("NETWORK_HOST_RESOLUTION_FAILED", {"host": host})
    return resolved


def _first_always_blocked_ip(resolved: Iterable[str]) -> str:
    return next((ip for ip in resolved if _is_always_blocked_ip(ip)), "")


# LLM: 域名/通配符仅能解除内网网段拒绝，非localhost域名不得借此放行回环或未指定地址。
# 函数用途: 返回第一个未被 IP/网段授权、非回环域名授权或基准代理例外覆盖的私网地址。
def _first_blocked_ip(
    resolved: Iterable[str],
    private_host_allowed: bool,
    allow_private_resolution: bool,
    allow_benchmark_resolution: bool,
    parsed_allowlist: tuple[PrivateAllowlistEntry, ...] = (),
    *,
    host: str = "",
) -> str:
    if allow_private_resolution:
        return ""
    for ip in resolved:
        if not _is_private_ip(ip) or _ip_is_allowlisted(ip, parsed_allowlist) or _benchmark_allowed(ip, allow_benchmark_resolution):
            continue
        if private_host_allowed and (host == "localhost" or not _is_loopback_or_unspecified_ip(ip)):
            continue
        return ip
    return ""


# LLM: 原生地址与转换投影任一命中回环或未指定即视为本机特殊地址，避免 ::1 被当作普通内网放行。
# 函数用途: 判断地址或其 IPv4 投影是否属于回环或未指定地址。
def _is_loopback_or_unspecified_ip(value: str) -> bool:
    address = ip_address_or_none(value)
    if address is None:
        return True
    return any(
        candidate.is_loopback or candidate.is_unspecified
        for candidate in _address_candidates(address)
    )


def _resolved_evidence(host: str, resolved: Iterable[str], previous: Iterable[str], blocked_ip: str) -> dict[str, Any]:
    return {
        "host": host,
        "ip": blocked_ip,
        "resolved_ips": list(resolved),
        "previous_resolved_ips": list(previous),
    }


def _canonical_ip_list(values: Iterable[object]) -> tuple[str, ...]:
    return _dedupe_ips(_canonical_ip(_address_text(value)) for value in values)


def _dedupe_ips(values: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    for ip in values:
        if not ip or ip in result:
            continue
        result.append(ip)
    return tuple(result)


def _benchmark_ips(resolved: Iterable[str], allow_benchmark_resolution: bool) -> list[str]:
    return [ip for ip in resolved if allow_benchmark_resolution and _is_benchmark_proxy_ip(ip)]


def _benchmark_allowed(ip: str, allow_benchmark_resolution: bool) -> bool:
    return bool(allow_benchmark_resolution and _is_benchmark_proxy_ip(ip))


def _canonical_ip(host: object) -> str:
    normalized = _normalize_host(host)
    if not normalized:
        return ""
    numeric = _numeric_ipv4_host(normalized)
    if numeric:
        normalized = numeric
    shorthand = _shorthand_ipv4_host(normalized)
    if shorthand:
        normalized = shorthand
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return ""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(address)


# LLM: 基准网段例外只适用原生 IPv4 与固定前缀转换（::ffff:0:0/96、::ffff:0:0:0/96、64:ff9b::/96、64:ff9b:1::/96），禁止 ULA/ISATAP 借低位投影绕过。
# 函数用途: 判断解析地址是否为合法 RFC2544 基准代理地址。
def _is_benchmark_proxy_ip(value: str) -> bool:
    address = ip_address_or_none(value)
    if address is None:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        parts = _ipv6_hextets(address)
        if not (
            address.ipv4_mapped is not None
            or parts[:6] == (0, 0, 0, 0, 0xFFFF, 0)
            or (parts[:2] == (0x0064, 0xFF9B) and parts[2:6] in {(0, 0, 0, 0), (1, 0, 0, 0)})
        ):
            return False
    projected = ipv4_projected(address)
    return isinstance(projected, ipaddress.IPv4Address) and projected in _RFC2544_BENCHMARK_NETWORK


# LLM: 保留原生 IPv6 属性与嵌入 IPv4 投影（Well-Known NAT64 64:ff9b::/96 按其嵌入 IPv4 分类，避免公网投影被标为私网）。
# 函数用途: 返回原地址及其有效 IPv4 投影候选集合，供私网与永久拦截判定共用。
def _address_candidates(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    projected = ipv4_projected(address)
    if projected is None or projected == address:
        return (address,)
    if isinstance(address, ipaddress.IPv6Address) and _ipv6_hextets(address)[:6] == (0x0064, 0xFF9B, 0, 0, 0, 0):
        return (projected,)
    return (address, projected)


# LLM: 原生地址或嵌入投影任一落入私网、回环、链路本地、保留或 CGNAT 范围即按私网处理。
# 函数用途: 判定字面或解析出的 IP 是否需要私网授权。
def _is_private_ip(value: str) -> bool:
    address = ip_address_or_none(value)
    if address is None:
        return True
    return any(
        candidate.is_private
        or candidate.is_loopback
        or candidate.is_link_local
        or candidate.is_reserved
        or candidate.is_multicast
        or candidate.is_unspecified
        or (isinstance(candidate, ipaddress.IPv4Address) and candidate in _CGNAT_NETWORK)
        for candidate in _address_candidates(address)
    )


# LLM: 永久拦截网段同时检查原生 IPv6（如 fe80::/10）与嵌入 IPv4 投影，任一命中即硬拒绝。
# 函数用途: 判断 IP 是否属于不可被白名单放行的元数据或链路本地网段。
def _is_always_blocked_ip(value: str) -> bool:
    address = ip_address_or_none(value)
    if address is None:
        return True
    return any(
        candidate in network
        for candidate in _address_candidates(address)
        for network in _ALWAYS_BLOCKED_NETWORKS
    )


def _is_private_hostname(host: str) -> bool:
    return _normalize_host(host) in _PRIVATE_HOSTS


# LLM: 仅接受字符串序列/集合，裸字符串、字典、生成器和非字符串成员不产生授权。
# 函数用途: 纯解析精确主机、子域通配符、IP 与非零前缀网段，忽略非法或永久禁止的条目。
def _parse_private_allowlist(values: object) -> tuple[PrivateAllowlistEntry, ...]:
    if isinstance(values, (str, bytes, Mapping)) or not isinstance(values, (Sequence, Set)):
        return ()
    entries: list[PrivateAllowlistEntry] = []
    for value in values:
        if not isinstance(value, str):
            continue
        entry = _normalize_host(value.strip())
        if "/" in entry:
            network = _private_allowlist_network(entry)
            if network is not None:
                entries.append(network)
            continue
        literal = _canonical_ip(entry)
        if literal:
            if not _is_always_blocked_ip(literal):
                entries.append(literal)
        elif _valid_allowlist_hostname(entry):
            entries.append(entry)
    return tuple(dict.fromkeys(entries))


# LLM: IPv4 映射网段投影到与字面 IP 相同的 IPv4 空间，投影后的 /0 也不能充当全放行。
# 函数用途: 规范化 CIDR，拒绝非法与全地址空间网段。
def _private_allowlist_network(entry: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        network = ipaddress.ip_network(entry, strict=False)
        if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped and network.prefixlen >= 96:
            network = ipaddress.ip_network((network.network_address.ipv4_mapped, network.prefixlen - 96), strict=False)
        return network if network.prefixlen else None
    except ValueError:
        return None


# LLM: 通配符只能位于开头 *.，后缀至少两级；URI 分隔符和 *.local 等不能产生域名授权。
# 函数用途: 校验精确域名与严格子域通配符格式，永久禁止域名不产生授权。
def _is_always_blocked_hostname(host: str) -> bool:
    return host in _ALWAYS_BLOCKED_HOSTS or any(
        host.endswith(f".{blocked}") for blocked in _ALWAYS_BLOCKED_HOSTS
    )


def _valid_allowlist_hostname(entry: str) -> bool:
    suffix = entry[2:] if entry.startswith("*.") else entry
    return bool(suffix and not any(char.isspace() or char in ":/*@?#\\[]" for char in suffix)
                and all(suffix.split(".")) and not _is_always_blocked_hostname(suffix)
                and (not entry.startswith("*.") or "." in suffix))


# LLM: 只表示显式域名授权；localhost 的网段预检例外不允许跳过实际 DNS 地址检查。
# 函数用途: 精确或按点分隔的子域边界匹配主机名。
def _host_is_allowlisted(host: str, allowlist: tuple[PrivateAllowlistEntry, ...]) -> bool:
    return host in allowlist or any(isinstance(entry, str) and entry.startswith("*.")
                                   and host.endswith(entry[1:]) for entry in allowlist)


# LLM: IP 和网段匹配都使用 canonical 地址；元数据在此也先拒绝，调用者不能以宽网段覆盖它。
# 函数用途: 判断地址是否落在精确 IP 或同地址族的允许网段内。
def _ip_is_allowlisted(ip: str, parsed_allowlist: tuple[PrivateAllowlistEntry, ...]) -> bool:
    canonical = _canonical_ip(ip)
    if not canonical or _is_always_blocked_ip(canonical):
        return False
    address = ipaddress.ip_address(canonical)
    return canonical in parsed_allowlist or any(
        not isinstance(entry, str) and address.version == entry.version and address in entry
        for entry in parsed_allowlist
    )


# LLM: 共享预检入口不解析 DNS；localhost 的回环网段例外只放过预检，DNS 门仍逐个核地址。
# 函数用途: 对 URL 主机执行统一的域名、通配符、IP 与 CIDR 白名单匹配。
def private_host_or_ip_is_allowlisted(host: str, allowlist: object) -> bool:
    host = _normalize_host(host)
    if always_blocked_host(host):
        return False
    parsed = _parse_private_allowlist(allowlist)
    literal = _canonical_ip(host)
    if literal:
        return _ip_is_allowlisted(literal, parsed)
    return _host_is_allowlisted(host, parsed) or (host == "localhost" and any(
        _ip_is_allowlisted(ip, parsed) for ip in ("127.0.0.1", "::1")
    ))


def _parse_ipv4_part(part: str) -> int | None:
    if not _IPV4_PART_RE.match(part):
        return None
    try:
        if part.startswith(("0x", "0X")):
            return int(part, 16)
        if part.startswith("0") and len(part) > 1:
            return int(part, 8)
        return int(part, 10)
    except ValueError:
        return None


def _numeric_ipv4_host(host: str) -> str:
    value = _parse_ipv4_part(host)
    if value is None or not 0 <= value <= 0xFFFFFFFF:
        return ""
    return ".".join(str((value >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _shorthand_ipv4_host(host: str) -> str:
    parts = host.split(".")
    if not 1 < len(parts) <= 4:
        return ""
    nums: list[int] = []
    for part in parts:
        parsed = _parse_ipv4_part(part)
        if parsed is None or not 0 <= parsed <= 255:
            return ""
        nums.append(parsed)
    if len(nums) == 2:
        nums = [nums[0], 0, 0, nums[1]]
    elif len(nums) == 3:
        nums = [nums[0], nums[1], 0, nums[2]]
    return ".".join(str(num) for num in nums)


def _address_text(value: object) -> str:
    if isinstance(value, Mapping):
        return _text(value.get("address"))
    address = getattr(value, "address", None)
    return _text(address if address is not None else value)

def _normalize_host(value: object) -> str:
    return _text(value).lower().strip("[]").rstrip(".")


def _deny(code: str, evidence: dict[str, Any]) -> GateDecision:
    return GateDecision(
        _GATE,
        "DENY",
        False,
        (GateFinding(code, evidence=evidence),),
        "repair_network_request",
        {},
    )


def always_blocked_host(host: object) -> bool:
    """该主机是否属于「永久拦截」段(云 metadata / link-local 凭证端点)。
    这类端点即使进入 allowed_private_hosts 也不放行——写进闸内也无效,
    早拒绝比落一条永远无效的授权诚实。"""
    normalized = _normalize_host(host)
    if _is_always_blocked_hostname(normalized):
        return True
    ip = _canonical_ip(normalized)
    return bool(ip) and _is_always_blocked_ip(ip)


# LLM: 统一识别预检和离线合同中的私网主机或字面私网IP（含末尾点、CGNAT、简写及IPv4投影）。
# 函数用途: 判断URL主机是否属于私网、回环、保留或永久禁止范围，供多处预检复用。
def is_private_host_or_ip(host: object) -> bool:
    normalized = _normalize_host(host)
    if not normalized:
        return False
    if _is_private_hostname(normalized) or _is_always_blocked_hostname(normalized):
        return True
    ip = _canonical_ip(normalized)
    return bool(ip) and (_is_private_ip(ip) or _is_always_blocked_ip(ip))


# ---- Layer 3：每 owner 出站策略（permissions.v1 network.egress）----
# LLM: 出站策略是 owner 权限文档里的纯数据；宿主 HTTP 工具与出站代理共用这一套校验、封顶和判定，
#   不另建第二套权限。永久拦截（云 metadata、本机 Gateway 端口）在任何模式、任何 allow 下都先拒绝。
#   条目语法：host、*.suffix、IP、CIDR，以及各自带端口的 host:port / IP:port / [IPv6]:port / CIDR:port。

EGRESS_MODES: tuple[str, ...] = ("open", "public_only", "allowlist")
_EGRESS_MODE_RANK = {"open": 0, "public_only": 1, "allowlist": 2}
_EGRESS_KEYS = frozenset({"mode", "allow", "deny", "denied_ports"})
# owner 出站策略 allow、deny 各自允许的最大条目数；超出按策略无效处理（关网），防止超大文档拖慢每次连接判定。
_EGRESS_RULE_MAX_ENTRIES = 512


class NetworkEgressInvalid(ValueError):
    """owner network.egress 不合法；消息指出具体字段或条目，调用方按 OWNER_PERMISSIONS_INVALID 关网。"""


# LLM: 规范化后的不可变策略；条目保存规范文本（可序列化、可哈希），判定时再解析并缓存。
#   source 只区分文档显式给出与按 owner 身份取默认，不参与判定。
# 类用途: 承载一个 owner（或已封顶子代理）的出站模式、白名单、黑名单和整端口拒绝。
@dataclass(frozen=True)
class NetworkEgressPolicy:
    mode: str = "open"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    denied_ports: tuple[int, ...] = ()
    source: str = "default"

    # 函数用途: 判断策略是否需要强制出站经代理裁决；纯 open 且无黑名单/拒绝端口时保持旧行为。
    @property
    def restricts(self) -> bool:
        return self.mode != "open" or bool(self.deny) or bool(self.denied_ports)

    # 函数用途: 生成宿主边界记录（JSON 可序列化），供工具入口下发到进程与宿主工具。
    def to_record(self) -> dict[str, object]:
        return {"mode": self.mode, "allow": list(self.allow), "deny": list(self.deny),
                "denied_ports": list(self.denied_ports), "source": self.source}

    # 函数用途: 返回策略内容的短摘要，用作出站代理路由键；source 不影响摘要。
    def fingerprint(self) -> str:
        payload = json.dumps([self.mode, list(self.allow), list(self.deny), list(self.denied_ports)],
                             separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    # LLM: 记录来自宿主边界/子代理快照，仍按同一逐条严格校验重建（source 不是授权依据）；任何不合法都返回 None，由调用方
    #   失败关闭。条目数不套 owner 单份文档上限：合法封顶结果（deny 并集、allow 交集）必须能原样回读。
    # 函数用途: 从宿主边界记录还原策略对象。
    @classmethod
    def from_record(cls, record: object) -> NetworkEgressPolicy | None:
        if not isinstance(record, Mapping):
            return None
        try:
            normalized = _normalized_network_egress({key: record[key] for key in _EGRESS_KEYS if key in record},
                                                    max_entries=None)
        except NetworkEgressInvalid:
            return None
        if normalized is None or normalized["mode"] is None:
            return None
        source = record.get("source")
        return cls(normalized["mode"], normalized["allow"], normalized["deny"], normalized["denied_ports"],
                   source if isinstance(source, str) and source else "explicit")


# LLM: 解析后的单条规则；host/suffix/network 三选一，port 为 None 表示任意端口。
# 类用途: 表示一条已校验的出站规则，供判定与封顶比较。
@dataclass(frozen=True)
class _EgressRule:
    text: str
    host: str = ""
    suffix: str = ""
    network: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None
    port: int | None = None


# LLM: 严格校验，不静默丢条目：任何非法值都抛 NetworkEgressInvalid（含字段与条目），由读取端整体按无效策略关网。
#   mode 缺省且 allow 非空即 allowlist；mode 与 allow 都缺省时返回 mode=None，交给调用方按 owner 身份取默认。
# 函数用途: 校验并规范化 permissions.v1 network.egress，返回规范字典；字段缺失返回 None。
def validate_network_egress(value: object) -> dict[str, Any] | None:
    return _normalized_network_egress(value, max_entries=_EGRESS_RULE_MAX_ENTRIES)


# LLM: owner 文档与宿主内部快照共用同一份逐条严格校验；条目数上限只约束 owner 手写文档（max_entries），宿主由合法文档
#   封顶得到的有效快照（deny 并集、allow 交集）可以超过单份文档上限，回读时不能因此判为损坏而关网。
# 函数用途: 校验并规范化出站策略对象，max_entries 为 None 时不限制条目数。
def _normalized_network_egress(value: object, *, max_entries: int | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise NetworkEgressInvalid("network.egress 必须是对象")
    unknown = sorted(str(key) for key in value if key not in _EGRESS_KEYS)
    if unknown:
        raise NetworkEgressInvalid(f"network.egress 含未知字段: {', '.join(unknown)}")
    mode = value.get("mode")
    if "mode" in value and (type(mode) is not str or mode not in EGRESS_MODES):
        raise NetworkEgressInvalid("network.egress.mode 只能是 open、public_only 或 allowlist")
    allow = _validated_egress_rules(value.get("allow", []), "allow", max_entries=max_entries)
    deny = _validated_egress_rules(value.get("deny", []), "deny", max_entries=max_entries)
    ports = _validated_denied_ports(value.get("denied_ports", []))
    if mode is None and allow:
        mode = "allowlist"
    return {"mode": mode, "allow": allow, "deny": deny, "denied_ports": ports}


# LLM: 未声明 egress（source=default）时所有 owner 缺省 open（内网部署用户决策 2）；永久基线（metadata、本机 Gateway
#   端口）与显式 deny/denied_ports 不随模式放开：普通 owner 的 open 仍由 owner_egress_record 下发记录、经出站代理/netns 裁决。
#   显式块的规则不变：普通 owner 显式配置 egress 后省略 mode 表示只按 allow 放行，本机管理员省略 mode 仍为 open。
# 函数用途: 由原始 network.egress 与身份事实得到 owner 自身的出站策略；非法时抛 NetworkEgressInvalid。
def resolve_network_egress_policy(raw: object, *, local_admin: bool) -> NetworkEgressPolicy:
    normalized = validate_network_egress(raw)
    if normalized is None:
        return NetworkEgressPolicy(mode="open", source="default")
    return NetworkEgressPolicy(
        mode=normalized["mode"] or ("open" if local_admin else "allowlist"),
        allow=normalized["allow"],
        deny=normalized["deny"],
        denied_ports=normalized["denied_ports"],
        source="explicit",
    )


# LLM: 子代理只能更严：模式取更严一档（open < public_only < allowlist），deny/端口取并集。allow 在 allowlist 下是可达集合、
#   在 public_only/open 下是私网授权，两种含义都只能取交集：只有一边是“open 且无条目”（不施加任何限制）时取另一边原样；
#   其余情况经地址与端口索引求精确交集（地址维：主机/通配/网段取更窄者；端口维：不限 ∩ 端口 = 端口），去重并去掉被其它结果覆盖的
#   冗余条目，结果恰为双方可达集合之交；任一边为空即为空。主机名规则与 IP 规则不同维，交集无法用单条规则表达时舍弃（保守）。
#   public_only 与 allowlist 混合时结果是 allowlist + 交集条目（保守：丢掉另一边未覆盖的公网条目，宁可少放不可多放）。
# 函数用途: 用父级策略给子级出站策略封顶；父级为 None 时原样返回。
def cap_network_egress(child: NetworkEgressPolicy, parent: NetworkEgressPolicy | None) -> NetworkEgressPolicy:
    if parent is None:
        return child
    mode = max((child.mode, parent.mode), key=lambda item: _EGRESS_MODE_RANK.get(item, 2))
    if child.mode == "open" and not child.allow:
        allow = parent.allow
    elif (parent.mode == "open" and not parent.allow) or child.allow == parent.allow:
        allow = child.allow
    else:
        allow = _allow_intersection(_parsed_egress_rules(child.allow), _parsed_egress_rules(parent.allow))
    return NetworkEgressPolicy(
        mode=mode,
        allow=allow,
        deny=tuple(dict.fromkeys((*child.deny, *parent.deny))),
        denied_ports=tuple(sorted({*child.denied_ports, *parent.denied_ports})),
        source="parent_capped" if parent.restricts else child.source,
    )


# LLM: 判定结果只含结构化字段；拒绝文案由 message() 统一生成：原因码、目标、模式、可执行的下一步。
# 类用途: 承载一次出站判定（放行/拒绝原因、目标、解析地址、固定连接 IP 与命中条目）。
@dataclass(frozen=True)
class EgressDecision:
    allowed: bool
    code: str
    host: str
    port: int
    mode: str
    resolved_ips: tuple[str, ...] = ()
    pinned_ip: str = ""
    matched: str = ""

    # 函数用途: 返回 host:port 形式的目标文本，IPv6 加方括号。
    @property
    def destination(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"

    # 函数用途: 返回结构化证据，供 GateDecision、审计与 403 响应复用。
    def evidence(self) -> dict[str, Any]:
        return {"code": self.code, "destination": self.destination, "host": self.host, "port": self.port,
                "mode": self.mode, "resolved_ips": list(self.resolved_ips), "pinned_ip": self.pinned_ip,
                "matched": self.matched}

    # 函数用途: 生成面向模型和用户的拒绝说明：原因码、目标、策略模式与下一步。
    def message(self) -> str:
        resolved = f"（解析为 {', '.join(self.resolved_ips)}）" if self.resolved_ips and self.resolved_ips != (self.host,) else ""
        return (f"出站被拒绝 [{self.code}]：目标 {self.destination}{resolved}；owner 出站策略 mode={self.mode}。"
                f"下一步：{_egress_next_step(self)}")

    # 函数用途: 生成只含 ASCII 的简短原因（HTTP 状态行与日志用），不含换行。
    def reason_phrase(self) -> str:
        return f"my-agent egress denied: {self.code} {self.destination} mode={self.mode}"


# LLM: 判定顺序固定：目标合法 → 永久 metadata → 整端口拒绝 → 主机名黑名单 → 解析（字面 IP 不查 DNS）→ 解析结果中的
#   metadata → 本机 Gateway 端口 → IP 黑名单 → 显式 allow →（非 open）主机名条目命中但解析到回环则单独拒绝 →
#   allowlist 全拒 → public_only 私网拒绝 → 放行。
#   解析结果必须整组通过，放行时给出第一个地址作为固定连接 IP（调用方只连这个 IP，避免二次解析的重绑定窗口）。
#   主机名/通配 allow 可放行私网段，但除 localhost 外不能放行回环/未指定地址，与原私网白名单语义一致。
#   block_loopback 在 Gateway 端口之后拒绝回环/未指定目标；loopback_grants 为 None 时一律拒绝（SOCKS5 通道），否则这些
#   宿主授权按 public_only 同一私网授权判定放行的目标不拒（出站代理的非管理员 open 路由）。metadata 与 Gateway 端口已先拒。
def _is_always_blocked_loopback_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    literal = _canonical_ip(host)
    return bool(literal) and _is_loopback_or_unspecified_ip(literal)


# LLM: public_only 私网拒绝与 open 路由回环授权共用这一判定，保证两种模式对同一宿主授权的口径完全一致：每个私网地址须被
#   授权 IP/网段覆盖或属基准段；主机名授权只放行非回环地址，以及 localhost 自身的回环解析。
# 函数用途: 判断解析出的私网地址是否全部被宿主 allowed_private_hosts 显式放行。
def _private_ips_granted(name: str, ips: tuple[str, ...], allowed_private_hosts: Iterable[str],
                         allow_benchmark_resolution: bool) -> bool:
    parsed_grants = _parse_private_allowlist(tuple(_string_items(allowed_private_hosts)))
    host_granted = _host_is_allowlisted(name, parsed_grants)
    for ip in ips:
        if not _is_private_ip(ip) or _ip_is_allowlisted(ip, parsed_grants) or _benchmark_allowed(ip, allow_benchmark_resolution):
            continue
        if host_granted and (name == "localhost" or not _is_loopback_or_unspecified_ip(ip)):
            continue
        return False
    return True


# 函数用途: 对一个 host:port 目标按 owner 出站策略做纯判定，宿主工具与出站代理共用。
def egress_decision(
    host: object,
    port: object,
    policy: NetworkEgressPolicy,
    *,
    resolver: NetworkResolver | None = None,
    resolved_ips: Iterable[object] | None = None,
    allowed_private_hosts: Iterable[str] = (),
    allow_private_resolution: bool = False,
    allow_benchmark_resolution: bool = True,
    gateway_ports: Iterable[int] = (),
    gateway_port_state: GatewayPortState = "not_applicable",
    local_address_probe: LocalAddressProbe | None = None,
    block_loopback: bool = False,
    loopback_grants: Iterable[str] | None = None,
) -> EgressDecision:
    name = _normalize_host(host)
    mode = policy.mode if policy.mode in _EGRESS_MODE_RANK else "allowlist"
    valid_port = isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535
    target_port = port if valid_port else 0

    def decide(allowed: bool, code: str, ips: tuple[str, ...] = (), matched: str = "") -> EgressDecision:
        return EgressDecision(allowed, code, name, target_port, mode, ips, ips[0] if allowed and ips else "", matched)

    if not valid_port or not _valid_egress_destination_host(name):
        return decide(False, "EGRESS_DESTINATION_INVALID")
    if _is_always_blocked_hostname(name):
        return decide(False, "EGRESS_METADATA_BLOCKED")
    if target_port in policy.denied_ports:
        return decide(False, "EGRESS_PORT_DENIED", matched=str(target_port))
    deny_rules = _parsed_egress_rules(policy.deny)
    hit = next((rule for rule in deny_rules if _host_rule_matches(rule, name, target_port)), None)
    if hit is not None:
        return decide(False, "EGRESS_DENYLISTED", matched=hit.text)
    ips = _egress_resolved_ips(name, resolver, resolved_ips)
    if not ips:
        if block_loopback and _is_always_blocked_loopback_host(name):
            return decide(False, "EGRESS_LOOPBACK_BLOCKED")
        return decide(False, "EGRESS_DNS_FAILED")
    if any(_is_always_blocked_ip(ip) for ip in ips):
        return decide(False, "EGRESS_METADATA_BLOCKED", ips)
    gateway_code = _egress_gateway_block(target_port, ips, gateway_ports, gateway_port_state, local_address_probe)
    if gateway_code:
        return decide(False, gateway_code, ips)
    if (block_loopback
            and (_is_always_blocked_loopback_host(name) or any(_is_loopback_or_unspecified_ip(ip) for ip in ips))
            and (loopback_grants is None
                 or not _private_ips_granted(name, ips, loopback_grants, allow_benchmark_resolution))):
        return decide(False, "EGRESS_LOOPBACK_BLOCKED", ips)
    hit = next((rule for rule in deny_rules for ip in ips if _ip_rule_matches(rule, ip, target_port, projections=True)),
               None)
    if hit is not None:
        return decide(False, "EGRESS_DENYLISTED", ips, hit.text)
    allow_rules = _parsed_egress_rules(policy.allow)
    matched = _explicit_allow_match(allow_rules, name, target_port, ips)
    if matched:
        return decide(True, "EGRESS_ALLOWLISTED", ips, matched)
    host_hit = next((rule for rule in allow_rules if _host_rule_matches(rule, name, target_port)), None)
    if host_hit is not None and mode != "open":
        return decide(False, "EGRESS_HOSTNAME_LOOPBACK_BLOCKED", ips, host_hit.text)
    if mode == "allowlist":
        return decide(False, "EGRESS_NOT_ALLOWLISTED", ips)
    if (mode == "public_only" and not allow_private_resolution
            and not _private_ips_granted(name, ips, allowed_private_hosts, allow_benchmark_resolution)):
        return decide(False, "EGRESS_PRIVATE_BLOCKED", ips)
    return decide(True, "EGRESS_ALLOWED", ips)


# LLM: 只给宿主 HTTP 闸用：owner allow 中端口相符（或不限端口）的条目去掉端口后并入原私网白名单语法，让显式授权的内网
#   服务在宿主工具与命令代理上一致可达；永久拦截仍由原闸先拒。
# 函数用途: 返回可并入 allowed_private_hosts 的 owner 授权条目。
def _egress_private_grants(policy: NetworkEgressPolicy, port: int | None) -> tuple[str, ...]:
    grants: list[str] = []
    for rule in _parsed_egress_rules(policy.allow):
        if rule.port is not None and rule.port != port:
            continue
        if rule.network is not None:
            grants.append(str(rule.network.network_address) if rule.network.num_addresses == 1 else str(rule.network))
        else:
            grants.append(rule.host or f"*.{rule.suffix}")
    return tuple(dict.fromkeys(grants))


# LLM: 原闸已放行后再叠加 owner 层；解析地址取原闸证据中已核过的那组，不重新解析。
# 函数用途: 对宿主 HTTP 工具应用 owner 出站策略，拒绝时返回带原因码与下一步的结构化决定。
def _owner_egress_gate(facts: NetworkSafetyFacts, policy: NetworkEgressPolicy, decision: GateDecision,
                       port: int | None) -> GateDecision:
    host = _normalize_host(urlparse(_text(facts.url)).hostname)
    resolved = tuple(str(item) for item in (decision.evidence.get("resolved_ips") or ()))
    egress = egress_decision(
        host, port, policy, resolved_ips=resolved,
        allowed_private_hosts=_string_items(facts.allowed_private_hosts),
        allow_private_resolution=not facts.http_owner and bool(facts.allow_private_resolution),
        block_loopback=bool(facts.http_owner and facts.http_owner != "local/main"),
        loopback_grants=_string_items(facts.allowed_private_hosts),
        allow_benchmark_resolution=bool(facts.allow_benchmark_resolution),
        gateway_ports=facts.gateway_ports, gateway_port_state=facts.gateway_port_state,
        local_address_probe=facts.local_address_probe,
    )
    if not egress.allowed:
        return _deny(egress.code, {**egress.evidence(), "message": egress.message()})
    return GateDecision.allow(_GATE, evidence={**decision.evidence, "owner_egress": egress.evidence()})


# LLM: 结构化原因码到下一步的固定映射；永久拦截明确说明不可授权，可授权项给出准确的 permissions.json 字段与条目写法。
# 函数用途: 生成拒绝说明里的“下一步”文本。
def _egress_next_step(decision: EgressDecision) -> str:
    suggest = decision.destination
    code = decision.code
    if code == "EGRESS_METADATA_BLOCKED":
        return "云 metadata / 链路本地地址永久禁止访问，任何白名单都不能放行；请改用其它来源。"
    if code == "EGRESS_LOOPBACK_BLOCKED":
        return "当前出站通道未获准访问这个回环或未指定地址。请改用非回环目标，或请宿主管理员核对该通道是否支持显式主机回环授权。"
    if code in {"EGRESS_GATEWAY_PORT_BLOCKED", "EGRESS_GATEWAY_LOCAL_ADDRESS_UNAVAILABLE"}:
        return "本机 Gateway 端口永久禁止从沙箱和工具访问，白名单不能放行；请改用 Gateway 之外的服务。"
    if code == "EGRESS_PORT_DENIED":
        return (f"端口 {decision.port} 在本 owner 的 network.egress.denied_ports 中；"
                "确需访问时请宿主管理员修改该 owner 的 permissions.json。")
    if code == "EGRESS_DENYLISTED":
        return (f"目标命中 network.egress.deny 条目 \"{decision.matched}\"；"
                "确需访问时请宿主管理员修改该 owner 的 permissions.json。")
    if code == "EGRESS_DNS_FAILED":
        return "出站代理无法解析该域名；请确认域名拼写，或改用可解析的公开来源。"
    if code == "EGRESS_DESTINATION_INVALID":
        return "目标主机或端口不合法；请检查 URL / 代理请求中的 host:port。"
    if code == "EGRESS_HOSTNAME_LOOPBACK_BLOCKED":
        loopback = next((ip for ip in decision.resolved_ips if _is_loopback_or_unspecified_ip(ip)), "127.0.0.1")
        target = f"[{loopback}]:{decision.port}" if ":" in loopback else f"{loopback}:{decision.port}"
        return (f"主机名条目 \"{decision.matched}\" 命中，但该域名解析到本机回环地址；为防 DNS 重绑定，主机名条目不能放行"
                f"本机回环。确需访问本机服务时，请宿主管理员在 network.egress.allow 中加入 IP:端口 条目 \"{target}\"。")
    if code == "EGRESS_NOT_ALLOWLISTED":
        return (f"目标不在本 owner 的出站白名单（mode=allowlist）中；请宿主管理员在 permissions.json 的 "
                f"network.egress.allow 中加入 \"{suggest}\"，或改用白名单内的来源。")
    if code == "EGRESS_PRIVATE_BLOCKED":
        # 未写 network.egress 的 owner（升级前已有的 owner）按宿主白名单放行；只写 allow 不写 mode 会变成 allowlist 切断公网。
        return ("目标是本机回环或内网地址，mode=public_only 默认禁止；如确是任务需要的内部服务，请宿主管理员在宿主配置 "
                f"agent_config.yaml 的 allowed_private_hosts 中加入 \"{decision.host}\"（对 public_only owner 生效，含未写 "
                "network.egress 的 owner），或在该 owner permissions.json 的 network.egress 中保留 \"mode\": \"public_only\" "
                f"并在 network.egress.allow 中加入 \"{suggest}\"（支持 IP:端口、主机名:端口、CIDR；省略 mode 会变成 allowlist）。")
    return "请检查目标后重试。"


# LLM: 规则文本先做长度/ASCII/空白检查，再拆端口；IPv6 带端口必须用方括号；/0 网段与永久禁止目标不能进 allow。
# 函数用途: 校验一组 allow/deny 条目并返回去重后的规范文本元组。
def _validated_egress_rules(values: object, field_name: str, *,
                            max_entries: int | None = _EGRESS_RULE_MAX_ENTRIES) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise NetworkEgressInvalid(f"network.egress.{field_name} 必须是字符串列表")
    if max_entries is not None and len(values) > max_entries:
        raise NetworkEgressInvalid(f"network.egress.{field_name} 超过 {max_entries} 条")
    texts: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise NetworkEgressInvalid(f"network.egress.{field_name} 只能包含字符串")
        rule = _parse_egress_rule(value, field_name)
        if field_name == "allow" and _rule_targets_always_blocked(rule):
            raise NetworkEgressInvalid(f"network.egress.allow 条目 {value!r} 指向永久禁止的 metadata 地址")
        texts.append(rule.text)
    return tuple(dict.fromkeys(texts))


# 函数用途: 校验 denied_ports 为 1..65535 的整数列表（拒绝布尔），返回排序去重元组。
def _validated_denied_ports(values: object) -> tuple[int, ...]:
    if not isinstance(values, (list, tuple)):
        raise NetworkEgressInvalid("network.egress.denied_ports 必须是整数列表")
    ports: set[int] = set()
    for value in values:
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
            raise NetworkEgressInvalid(f"network.egress.denied_ports 含非法端口 {value!r}")
        ports.add(value)
    return tuple(sorted(ports))


# LLM: 解析单条规则；返回值的 text 是规范写法（小写主机、规范 IP/网段、IPv6 带端口用方括号）。
# 函数用途: 把一条 allow/deny 文本解析成 _EgressRule，非法抛 NetworkEgressInvalid。
def _parse_egress_rule(value: str, field_name: str = "allow") -> _EgressRule:
    raw = value.strip()
    if not raw or len(raw) > 300 or not raw.isascii() or any(char.isspace() or ord(char) < 33 for char in raw):
        raise NetworkEgressInvalid(f"network.egress.{field_name} 条目 {value!r} 格式不合法")
    body, port = _split_egress_port(raw, field_name)
    suffix_text = f":{port}" if port is not None else ""
    network = _egress_network(body)
    if network is not None:
        address = str(network.network_address) if network.num_addresses == 1 else str(network)
        shown = f"[{address}]" if network.version == 6 and port is not None else address
        return _EgressRule(text=f"{shown}{suffix_text}", network=network, port=port)
    host = body.lower().rstrip(".")
    if "/" in host or _canonical_ip(host) or not _valid_egress_hostname(host):
        raise NetworkEgressInvalid(f"network.egress.{field_name} 条目 {value!r} 不是合法的主机名、通配、IP 或 CIDR")
    if host.startswith("*."):
        return _EgressRule(text=f"{host}{suffix_text}", suffix=host[2:], port=port)
    return _EgressRule(text=f"{host}{suffix_text}", host=host, port=port)


# 函数用途: 拆出条目末尾端口；[IPv6]:port 用方括号，恰好一个冒号视为 host:port，其余（含裸 IPv6）不带端口。
def _split_egress_port(raw: str, field_name: str) -> tuple[str, int | None]:
    if raw.startswith("["):
        end = raw.find("]")
        inner, rest = (raw[1:end], raw[end + 1:]) if end > 0 else ("", "")
        if not inner or ":" not in inner or (rest and not rest.startswith(":")):
            raise NetworkEgressInvalid(f"network.egress.{field_name} 条目 {raw!r} 的方括号只用于 IPv6")
        return inner, (_egress_port_text(rest[1:], raw, field_name) if rest else None)
    if raw.count(":") == 1:
        head, tail = raw.split(":")
        return head, _egress_port_text(tail, raw, field_name)
    return raw, None


# 函数用途: 把端口文本解析为 1..65535 的整数，非法抛 NetworkEgressInvalid。
def _egress_port_text(text: str, raw: str, field_name: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise NetworkEgressInvalid(f"network.egress.{field_name} 条目 {raw!r} 的端口必须是 1-65535")
    return int(text)


# LLM: IP 视为单地址网段；IPv4 映射地址/网段投影回 IPv4，与字面 IP 判定同一空间；/0 不能当全放行或全拒绝。
# 函数用途: 把条目主体解析成网段，不是 IP/CIDR 时返回 None，非法 CIDR 抛 NetworkEgressInvalid。
def _egress_network(body: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    if "/" not in body:
        try:
            address = ipaddress.ip_address(body)
        except ValueError:
            return None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return ipaddress.ip_network(address)
    network = _private_allowlist_network(body)
    if network is None:
        raise NetworkEgressInvalid(f"network.egress 条目 {body!r} 不是合法 CIDR（/0 不允许）")
    return network


# 函数用途: 判断 allow 规则是否落在永久禁止范围（metadata 主机或完全位于永久禁止网段内）。
def _rule_targets_always_blocked(rule: _EgressRule) -> bool:
    if rule.host:
        return _is_always_blocked_hostname(rule.host)
    if rule.suffix:
        return _is_always_blocked_hostname(rule.suffix)
    network = rule.network
    return network is not None and any(
        network.version == blocked.version and network.subnet_of(blocked) for blocked in _ALWAYS_BLOCKED_NETWORKS
    )


# LLM: 规则元组不可变，按内容缓存解析结果；只缓存已通过校验的规范文本，非法文本不会进入策略对象。
# 函数用途: 把规范规则文本元组解析为 _EgressRule 元组。
@lru_cache(maxsize=256)
def _parsed_egress_rules(texts: tuple[str, ...]) -> tuple[_EgressRule, ...]:
    return tuple(_parse_egress_rule(text) for text in texts)


EgressRule = _EgressRule
parsed_egress_rules = _parsed_egress_rules


def parsed_private_egress_grants(grants: object) -> tuple[EgressRule, ...]:
    """将宿主已有的私网授权转换为同一种规则，供地址层规划使用。"""
    return _parsed_egress_rules(tuple(str(entry) for entry in _parse_private_allowlist(grants)))
is_always_blocked_hostname = _is_always_blocked_hostname
is_always_blocked_ip = _is_always_blocked_ip
is_loopback_or_unspecified_ip = _is_loopback_or_unspecified_ip


# 函数用途: 判断主机名级规则（精确或子域通配）是否命中目标主机与端口。
def _host_rule_matches(rule: _EgressRule, host: str, port: int) -> bool:
    if rule.network is not None or (rule.port is not None and rule.port != port):
        return False
    return host == rule.host if rule.host else bool(rule.suffix) and host.endswith("." + rule.suffix)


# LLM: 黑名单同时核原地址及其 IPv4 投影（映射/NAT64/6to4 等），防止换写法绕过；白名单只认规范地址本身。
# 函数用途: 判断 IP/网段规则是否命中一个解析地址与端口。
def _ip_rule_matches(rule: _EgressRule, ip: str, port: int, *, projections: bool = False) -> bool:
    network = rule.network
    if network is None or (rule.port is not None and rule.port != port):
        return False
    address = ip_address_or_none(ip)
    if address is None:
        return False
    candidates = _address_candidates(address) if projections else (address,)
    return any(candidate.version == network.version and candidate in network for candidate in candidates)


# LLM: 主机名规则命中时，回环/未指定地址只对 localhost 放行；IP 规则必须覆盖整组解析地址。
# 函数用途: 返回命中的 allow 规则文本，未命中返回空串。
def _explicit_allow_match(rules: tuple[_EgressRule, ...], host: str, port: int, ips: tuple[str, ...]) -> str:
    host_hit = next((rule for rule in rules if _host_rule_matches(rule, host, port)), None)
    if host_hit is not None and (host == "localhost" or not any(_is_loopback_or_unspecified_ip(ip) for ip in ips)):
        return host_hit.text
    covering = [next((rule for rule in rules if _ip_rule_matches(rule, ip, port)), None) for ip in ips]
    if ips and all(rule is not None for rule in covering):
        return covering[0].text  # type: ignore[union-attr]
    return ""


_EgressRanks = tuple[dict[int | None, int], dict[int | None, int]]


@dataclass
class _EgressAddressNode:
    """地址包含树的节点，保留两侧规则各自的首次出现位置。"""

    children: dict[str, _EgressAddressNode] = field(default_factory=dict)
    ranks: _EgressRanks = field(default_factory=lambda: ({}, {}))
    start: int | None = None
    scopes: dict[str | None, _EgressRanks] = field(default_factory=dict)


def _index_egress_addresses(
    child: tuple[_EgressRule, ...], parent: tuple[_EgressRule, ...],
) -> _EgressAddressNode:
    root = _EgressAddressNode()
    networks: dict[int, dict[tuple[int, int], _EgressAddressNode]] = {4: {}, 6: {}}
    for side, rules in enumerate((child, parent)):
        for rank, rule in enumerate(rules):
            if rule.network is not None:
                intervals = networks[rule.network.version]
                address = rule.network.network_address
                start = int(address)
                end = start + rule.network.num_addresses
                node = intervals.setdefault((start, end), _EgressAddressNode(start=start))
                scope = address.scope_id if isinstance(address, ipaddress.IPv6Address) else None
                node.scopes.setdefault(scope, ({}, {}))[side].setdefault(rule.port, rank)
            else:
                labels = (rule.host or rule.suffix).split(".")
                node = root
                for label in reversed(labels[1:] if rule.host else labels):
                    node = node.children.setdefault(label, _EgressAddressNode())
                if rule.host:
                    # *.example.test 只覆盖其严格子域。精确同名主机挂在通配节点的同级。
                    node = node.children.setdefault("." + labels[0], _EgressAddressNode())
            node.ranks[side].setdefault(rule.port, rank)

    for version, intervals in networks.items():
        stack: list[tuple[int, _EgressAddressNode]] = []
        family = _EgressAddressNode()
        root.children[f"{version}:"] = family
        # 同协议族的 CIDR 数值区间要么包含，要么分离。先扫宽段，栈顶即最窄的父段。
        for (start, end), node in sorted(intervals.items(), key=lambda item: (item[0][0], -item[0][1])):
            while stack and start >= stack[-1][0]:
                stack.pop()
            container = stack[-1][1] if stack else family
            container.children[f"{start}:{end}"] = node
            stack.append((end, node))
    return root


@dataclass(frozen=True)
class _EgressPortSet:
    """显式端口是有界位图，不限端口另有布尔位。"""

    bits: int = 0
    any_port: bool = False

    def union(self, other: _EgressPortSet) -> _EgressPortSet:
        return _EgressPortSet(self.bits | other.bits, self.any_port or other.any_port)

    def overlap(self, other: _EgressPortSet) -> _EgressPortSet:
        bits = (self.bits & other.bits) | (other.bits if self.any_port else 0) | (self.bits if other.any_port else 0)
        return _EgressPortSet(bits, self.any_port and other.any_port)

    @classmethod
    def from_ranks(cls, ranks: dict[int | None, int], port_bits: dict[int, int]) -> _EgressPortSet:
        bits = 0
        for port in ranks:
            if port is not None:
                bits |= 1 << port_bits[port]
        return cls(bits, None in ranks)


@dataclass(frozen=True)
class _EgressPortState:
    left: _EgressPortSet = field(default_factory=_EgressPortSet)
    right: _EgressPortSet = field(default_factory=_EgressPortSet)
    covered: _EgressPortSet = field(default_factory=_EgressPortSet)

    def union(self, other: _EgressPortState) -> _EgressPortState:
        return _EgressPortState(self.left.union(other.left), self.right.union(other.right),
                                self.covered.union(other.covered))


def _first_egress_pair(
    path: list[_EgressAddressNode], local: _EgressRanks, scope: str | None, port: int | None,
    limits: tuple[int, int],
) -> tuple[int, int]:
    """在至少一侧使用当前地址的配对中，找旧双重循环最早访问的位置。"""
    active = list(limits)
    active_any = list(limits)
    start = path[-1].start
    for node in path:
        # IPv6 scope 只影响数值起点相等时的包含关系。同一起点只读同一 scope 的规则。
        ranks_at_node = node.scopes.get(scope) if start is not None and node.start == start else node.ranks
        if ranks_at_node is None:
            continue
        for side, ranks in enumerate(ranks_at_node):
            active[side] = min(active[side], ranks.get(port, limits[side]))
            active_any[side] = min(active_any[side], ranks.get(None, limits[side]))
    left, right = local
    child_limit, parent_limit = limits
    candidates = (
        (left.get(port, child_limit), min(active[1], active_any[1])),
        (left.get(None, child_limit), active[1]),
        (min(active[0], active_any[0]), right.get(port, parent_limit)),
        (active[0], right.get(None, parent_limit)),
    )
    return min(pair for pair in candidates if pair[0] < child_limit and pair[1] < parent_limit)


def _allow_intersection(child_rules: tuple[_EgressRule, ...], parent_rules: tuple[_EgressRule, ...]) -> tuple[str, ...]:
    """先消除被覆盖的地址/端口，再按旧配对顺序发射剩余规则。

    地址排序之外只扫描规则与发射结果。地址深度由规则文本和 IP 位数约束，
    端口位图受协议端口空间约束，同一批输入内按出现的端口紧凑编号。
    """
    if not child_rules or not parent_rules:
        return ()
    root = _index_egress_addresses(child_rules, parent_rules)
    ports = tuple(dict.fromkeys(
        rule.port for rules in (child_rules, parent_rules) for rule in rules if rule.port is not None
    ))
    port_bits = {port: bit for bit, port in enumerate(ports)}
    limits = (len(child_rules), len(parent_rules))
    by_parent: list[list[tuple[int, str]]] = [[] for _ in parent_rules]
    path: list[_EgressAddressNode] = []

    def emit(local: _EgressRanks, scope: str | None, port: int | None) -> None:
        left, right = _first_egress_pair(path, local, scope, port, limits)
        child_rule = child_rules[left]
        # 交集沿用当前节点的较窄地址。同地址时沿用旧算法的左侧优先。
        rule = child_rule if local[0].get(child_rule.port) == left else parent_rules[right]
        text = rule.text
        if rule.port != port:
            body = f"[{text}]" if rule.network is not None and rule.network.version == 6 else text
            text = _parse_egress_rule(f"{body}:{port}").text
        by_parent[right].append((left, text))

    def visit(node: _EgressAddressNode, earlier: _EgressPortState, aggregate: _EgressPortState,
              same_start: dict[str | None, _EgressPortState]) -> None:
        path.append(node)
        for scope, local in (node.scopes.items() if node.scopes else ((None, node.ranks),)):
            prior = earlier
            if scope in same_start:
                prior = prior.union(same_start[scope])
            left, right = (_EgressPortSet.from_ranks(ranks, port_bits) for ranks in local)
            overlaps = left.overlap(prior.right.union(right)).union(prior.left.overlap(right))
            if not prior.covered.any_port:
                if overlaps.any_port:
                    emit(local, scope, None)
                else:
                    new = overlaps.bits & ~prior.covered.bits
                    while new:
                        bit = new & -new
                        emit(local, scope, ports[bit.bit_length() - 1])
                        new ^= bit
            introduced = _EgressPortState(left, right, overlaps)
            if node.start is not None:
                # 同起点只有一个更窄的孩子，可以共享并增量更新本组 scope 索引。
                same_start[scope] = (same_start[scope].union(introduced)
                                     if scope in same_start else introduced)
            aggregate = aggregate.union(introduced)

        # 相同起点的更窄节点会修改 same_start。其它分支只读不可变的 aggregate。
        for descendant in node.children.values():
            if node.start is not None and node.start == descendant.start:
                visit(descendant, earlier, aggregate, same_start)
            elif not aggregate.covered.any_port:
                visit(descendant, aggregate, aggregate, {})
        path.pop()

    initial = _EgressPortState()
    visit(root, initial, initial, {})
    # 旧顺序按配对的左、右位置排列。先入右桶，再稳定分配到左桶，避免比较排序。
    by_child: list[list[str]] = [[] for _ in child_rules]
    for bucket in by_parent:
        for left, body in bucket:
            by_child[left].append(body)
    return tuple(body for bucket in by_child for body in bucket)


# LLM: 与原白名单主机名语法相同（通配只在开头 *.、后缀至少两级、无 URI 分隔符），但不在语法层排除 metadata 主机：
#   deny 写 metadata 只是冗余，allow 写 metadata 由 _validated_egress_rules 单独拒绝并说明原因。
# 函数用途: 校验出站规则里的精确主机名或子域通配写法。
def _valid_egress_hostname(entry: str) -> bool:
    suffix = entry[2:] if entry.startswith("*.") else entry
    return bool(suffix and not any(char.isspace() or char in ":/*@?#\\[]" for char in suffix)
                and all(suffix.split(".")) and (not entry.startswith("*.") or "." in suffix))


# 函数用途: 判断目标主机文本是否可作为出站目标（非空、ASCII、无空白与 URI 分隔符）。
def _valid_egress_destination_host(host: str) -> bool:
    return bool(host) and host.isascii() and len(host) <= 253 and not any(
        char.isspace() or char in "/@?#\\[]" or ord(char) < 33 for char in host
    )


# LLM: 字面 IP（含简写/数值/映射形式）直接规范化不查 DNS；调用方给出的解析结果优先，其次才调用 resolver。
# 函数用途: 返回目标的规范 IP 列表；解析失败或任一回答非法时返回空元组。
def _egress_resolved_ips(host: str, resolver: NetworkResolver | None, resolved: Iterable[object] | None) -> tuple[str, ...]:
    literal = _canonical_ip(host)
    if literal:
        return (literal,)
    if resolved is not None:
        answers = tuple(_canonical_ip(_address_text(item)) for item in resolved)
    elif resolver is not None:
        try:
            answers = tuple(_canonical_ip(_address_text(item)) for item in resolver(host))
        except Exception:  # noqa: BLE001 - 解析器异常统一归为 DNS 失败
            return ()
    else:
        return ()
    if not answers or any(not answer for answer in answers):
        return ()
    return _dedupe_ips(answers)


# LLM: 与原闸 _gateway_port_denial 同一规则（8420 永久受保护、未知端口拒已确认本机、本机探测未知按拒绝），但按显式端口判断。
# 函数用途: 返回本机 Gateway 端口拒绝的出站原因码，未命中返回空串。
def _egress_gateway_block(port: int, ips: tuple[str, ...], gateway_ports: Iterable[int],
                          state: GatewayPortState, probe: LocalAddressProbe | None) -> str:
    ports = _valid_gateway_ports(gateway_ports)
    port_unknown = not ports and state == "unavailable"
    if not port_unknown and port not in ports and port != _DEFAULT_PROTECTED_GATEWAY_PORT:
        return ""
    unknown = False
    for ip in ips:
        local = _local_address_status(ip, probe)
        if local is True:
            return "EGRESS_GATEWAY_PORT_BLOCKED"
        if local is None:
            unknown = True
    return "EGRESS_GATEWAY_LOCAL_ADDRESS_UNAVAILABLE" if unknown else ""


# 函数用途: 把可迭代对象中的字符串成员取出为元组；裸字符串、映射和非字符串成员不产生条目。
def _string_items(values: object) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, Mapping)) or not isinstance(values, Iterable):
        return ()
    return tuple(item for item in values if isinstance(item, str))


__all__ = [
    "DEFAULT_PROTECTED_GATEWAY_PORT",
    "EGRESS_MODES",
    "EgressDecision",
    "EgressRule",
    "GatewayEndpointConfig",
    "NetworkEgressInvalid",
    "NetworkEgressPolicy",
    "NetworkResolver",
    "NetworkSafetyFacts",
    "NetworkSafetySettings",
    "PERMANENT_BLOCKED_HOSTS",
    "PERMANENT_BLOCKED_NETWORKS",
    "PERMANENT_LOOPBACK_NETWORKS",
    "always_blocked_host",
    "cap_network_egress",
    "egress_decision",
    "evaluate_network_safety_gate",
    "is_always_blocked_hostname",
    "is_always_blocked_ip",
    "is_loopback_or_unspecified_ip",
    "is_private_host_or_ip",
    "parsed_egress_rules",
    "parsed_private_egress_grants",
    "private_host_or_ip_is_allowlisted",
    "resolve_network_egress_policy",
    "validate_network_egress",
]


# ---- 原 network/address_projection.py 并入 ----
import ipaddress


def ip_address_or_none(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def ipv4_projected(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if isinstance(address, ipaddress.IPv4Address):
        return address
    return address.ipv4_mapped or embedded_ipv4_from_ipv6(address)


# LLM: 直接从16字节packed二进制展开8个16位段，兼容Python 3.10-3.14的IPv4映射展示差异与带zone id的IPv6地址。
# 函数用途: 将IPv6Address稳定拆解为8个无符号16位整数元组供前缀与嵌入IPv4规则匹配。
def _ipv6_hextets(address: ipaddress.IPv6Address) -> tuple[int, ...]:
    packed = address.packed
    return tuple(int.from_bytes(packed[index : index + 2], "big") for index in range(0, 16, 2))


# LLM: 按已知转换前缀（含RFC 6052 64:ff9b::/96、64:ff9b:1::/96、6to4、Teredo、ISATAP）提取嵌入IPv4地址。
# 函数用途: 从过渡/转换机制IPv6地址中还原目标IPv4地址，供私网、元数据与基准代理门统一判定。
def embedded_ipv4_from_ipv6(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    return _matching_ipv4_projection(_ipv4_projection_candidates(_ipv6_hextets(address)))


def _ipv4_projection_candidates(parts: tuple[int, ...]) -> tuple[tuple[bool, int, int], ...]:
    return (
        (parts[:6] == (0, 0, 0, 0, 0, 0) and (parts[6], parts[7]) not in {(0, 0), (0, 1)}, parts[6], parts[7]),
        (parts[:6] == (0, 0, 0, 0, 0xFFFF, 0), parts[6], parts[7]),
        (parts[:6] == (0x0064, 0xFF9B, 0, 0, 0, 0), parts[6], parts[7]),
        (parts[:3] == (0x0064, 0xFF9B, 0x0001) and parts[3:6] == (0, 0, 0), parts[6], parts[7]),
        (parts[0] == 0x2002, parts[1], parts[2]),
        (parts[0] == 0x2001 and parts[1] == 0, parts[6] ^ 0xFFFF, parts[7] ^ 0xFFFF),
        ((parts[4] & 0xFCFF) == 0 and parts[5] == 0x5EFE, parts[6], parts[7]),
    )


def _matching_ipv4_projection(candidates: tuple[tuple[bool, int, int], ...]) -> ipaddress.IPv4Address | None:
    for matches, high, low in candidates:
        if matches:
            return ipaddress.IPv4Address(((high & 0xFFFF) << 16) | (low & 0xFFFF))
    return None
