"""Linux netns + veth + nftables 可选 L2 出站策略与入站默认拒绝后端。

提供：
- 宿主能力就绪探测（非 Linux、缺少 ip/nft 或缺少 CAP_NET_ADMIN 时 fail-closed，不影响现有 L1 沙箱执行）；
- 兼容 permissions.json（network.enabled / network.egress）与 NetworkEgressPolicy 的结构化规划；
- 确定性 nftables 策略渲染（严格 default-deny inbound 仅保留 ct state established,related accept；
  不可覆盖的永久基线阻断；端口规则与 CIDR allow/deny 规则）；
- 有界超时、部分失败回滚与幂等回收的 netns / veth / nftables 生命周期管理。
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import platform
import re
import secrets
import shutil
import subprocess
import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..contracts.gates.network_safety import (
    DEFAULT_PROTECTED_GATEWAY_PORT,
    PERMANENT_BLOCKED_NETWORKS,
    PERMANENT_LOOPBACK_NETWORKS,
    EgressRule,
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    NetworkResolver,
    is_always_blocked_hostname,
    is_always_blocked_ip,
    is_loopback_or_unspecified_ip,
    parsed_egress_rules,
)

# Linux IFNAMSIZ（16 字节含结尾 NUL）决定网络接口名最长 15 个 ASCII 字符。
_IFNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,15}$")
_IDENT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_PRIVATE_AND_RESERVED_V4 = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
)
_BENCHMARK_V4 = ipaddress.ip_network("198.18.0.0/15")
_PRIVATE_AND_RESERVED_V6 = (
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::ffff:0:0/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)
_UNSPECIFIED_BASELINE_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::/128"),
)

NetnsCommandRunner = Callable[..., subprocess.CompletedProcess]


class NetnsEgressError(RuntimeError):
    """L2 Linux netns/veth/nftables 规划或部署失败（fail-closed）。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class NetnsEgressConfig:
    """L2 netns/veth/nftables 后端配置。"""

    veth_ipv4_pool: str = "10.200.0.0/16"
    veth_ipv6_pool: str = "fd42:195::/48"
    table_name: str = "my_agent_egress"
    command_timeout_seconds: float = 5.0
    ipv6_enabled: bool = True
    benchmark_resolution_allowed: bool = True
    gateway_port_drop_mode: str = "strict"

    def __post_init__(self) -> None:
        if not _IDENT_RE.fullmatch(self.table_name):
            raise ValueError("NETNS_CONFIG_INVALID: table_name")
        timeout = float(self.command_timeout_seconds)
        if not (0.1 <= timeout <= 120.0):
            raise ValueError("NETNS_CONFIG_INVALID: command_timeout_seconds")
        v4 = ipaddress.ip_network(self.veth_ipv4_pool, strict=False)
        if v4.version != 4 or v4.prefixlen > 29:
            raise ValueError("NETNS_CONFIG_INVALID: veth_ipv4_pool")
        if any(v4.overlaps(net) for net in (*PERMANENT_BLOCKED_NETWORKS, *PERMANENT_LOOPBACK_NETWORKS) if net.version == 4):
            raise ValueError("NETNS_CONFIG_INVALID: veth_ipv4_pool_overlaps_baseline")
        if self.ipv6_enabled:
            v6 = ipaddress.ip_network(self.veth_ipv6_pool, strict=False)
            if v6.version != 6 or v6.prefixlen > 124:
                raise ValueError("NETNS_CONFIG_INVALID: veth_ipv6_pool")
            if any(v6.overlaps(net) for net in (*PERMANENT_BLOCKED_NETWORKS, *PERMANENT_LOOPBACK_NETWORKS) if net.version == 6):
                raise ValueError("NETNS_CONFIG_INVALID: veth_ipv6_pool_overlaps_baseline")
        if self.gateway_port_drop_mode not in ("strict", "local_only"):
            raise ValueError("NETNS_CONFIG_INVALID: gateway_port_drop_mode")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> NetnsEgressConfig:
        source = os.environ if environ is None else environ
        kwargs: dict[str, object] = {}
        if raw := str(source.get("MY_AGENT_NETNS_VETH_POOL") or "").strip():
            kwargs["veth_ipv4_pool"] = raw
        if raw := str(source.get("MY_AGENT_NETNS_VETH_V6_POOL") or "").strip():
            kwargs["veth_ipv6_pool"] = raw
        if raw := str(source.get("MY_AGENT_NETNS_TABLE") or "").strip():
            kwargs["table_name"] = raw
        if raw := str(source.get("MY_AGENT_NETNS_TIMEOUT_SECONDS") or "").strip():
            try:
                kwargs["command_timeout_seconds"] = float(raw)
            except ValueError as exc:
                raise ValueError("NETNS_CONFIG_INVALID: MY_AGENT_NETNS_TIMEOUT_SECONDS") from exc
        if raw := str(source.get("MY_AGENT_NETNS_IPV6") or "").strip().lower():
            if raw in ("1", "true", "yes", "on"):
                kwargs["ipv6_enabled"] = True
            elif raw in ("0", "false", "no", "off"):
                kwargs["ipv6_enabled"] = False
            else:
                raise ValueError("NETNS_CONFIG_INVALID: MY_AGENT_NETNS_IPV6")
        if raw := str(source.get("MY_AGENT_NETNS_GATEWAY_DROP_MODE") or "").strip():
            kwargs["gateway_port_drop_mode"] = raw
        return cls(**kwargs)


@dataclass(frozen=True)
class NetnsEgressReadiness:
    """L2 Linux netns/veth/nftables 宿主能力就绪诊断。"""

    ready: bool
    code: str
    detail: str
    ip_path: str = ""
    nft_path: str = ""
    checks: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _read_effective_cap_hex() -> str | None:
    try:
        text = Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("CapEff:"):
            return line.split(":", 1)[1].strip()
    return None


def _has_cap_net_admin(cap_eff_hex: str | None) -> bool:
    if not cap_eff_hex:
        return False
    try:
        mask = int(cap_eff_hex, 16)
    except ValueError:
        return False
    cap_net_admin_bit = 12
    return bool(mask & (1 << cap_net_admin_bit))


def _default_runner(argv: list[str], *, input_text: str | None = None,
                    timeout: float = 5.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def probe_netns_egress_readiness(
    *,
    platform_name: str | None = None,
    ip_path: str | None = None,
    nft_path: str | None = None,
    euid: int | None = None,
    cap_eff_hex: str | None = None,
    runner: NetnsCommandRunner | None = None,
    config: NetnsEgressConfig | None = None,
) -> NetnsEgressReadiness:
    """只读探测当前宿主是否具备运行 L2 netns+veth+nftables 隔离的条件。"""
    cfg = config or NetnsEgressConfig()
    selected = platform_name or platform.system()
    if selected != "Linux":
        return NetnsEgressReadiness(
            False,
            "NETNS_NOT_LINUX",
            f"L2 netns/nftables 仅支持 Linux，当前平台: {selected}",
        )
    resolved_ip = ip_path if ip_path is not None else (shutil.which("ip") or "")
    if not resolved_ip:
        return NetnsEgressReadiness(False, "NETNS_IPROUTE2_MISSING", "缺少 ip (iproute2) 可执行文件")
    resolved_nft = nft_path if nft_path is not None else (shutil.which("nft") or "")
    if not resolved_nft:
        return NetnsEgressReadiness(
            False, "NETNS_NFTABLES_MISSING", "缺少 nft (nftables) 可执行文件", ip_path=resolved_ip,
        )
    effective_uid = os.geteuid() if (euid is None and hasattr(os, "geteuid")) else euid
    effective_caps = _read_effective_cap_hex() if cap_eff_hex is None else cap_eff_hex
    if effective_uid != 0 and not _has_cap_net_admin(effective_caps):
        return NetnsEgressReadiness(
            False,
            "NETNS_CAP_NET_ADMIN_REQUIRED",
            "创建 netns/veth 与加载 nftables 需要 root 或 CAP_NET_ADMIN 权限",
            ip_path=resolved_ip,
            nft_path=resolved_nft,
        )
    exec_runner = runner or _default_runner
    try:
        ip_probe = exec_runner([resolved_ip, "-V"], timeout=cfg.command_timeout_seconds)
        nft_probe = exec_runner([resolved_nft, "--version"], timeout=cfg.command_timeout_seconds)
    except (OSError, subprocess.SubprocessError) as exc:
        return NetnsEgressReadiness(
            False,
            "NETNS_PROBE_FAILED",
            f"ip/nft 工具探针异常: {type(exc).__name__}",
            ip_path=resolved_ip,
            nft_path=resolved_nft,
        )
    if ip_probe.returncode != 0 or nft_probe.returncode != 0:
        return NetnsEgressReadiness(
            False,
            "NETNS_PROBE_FAILED",
            f"ip/nft 工具探针返回非零退出码 (ip={ip_probe.returncode}, nft={nft_probe.returncode})",
            ip_path=resolved_ip,
            nft_path=resolved_nft,
        )
    return NetnsEgressReadiness(
        True,
        "NETNS_READY",
        "Linux netns/veth/nftables 宿主环境就绪",
        ip_path=resolved_ip,
        nft_path=resolved_nft,
        checks=("platform", "binaries", "cap_net_admin", "tool_version"),
    )


@dataclass(frozen=True)
class NetnsTopology:
    """一对隔离网络命名空间与宿主机 veth 拓扑参数。"""

    netns_name: str
    veth_host: str
    veth_ns: str
    host_ipv4: str
    ns_ipv4: str
    ipv4_prefixlen: int
    host_ipv6: str = ""
    ns_ipv6: str = ""
    ipv6_prefixlen: int = 126
    table_name: str = "my_agent_egress"
    host_table_name: str = ""

    def __post_init__(self) -> None:
        if not _IDENT_RE.fullmatch(self.netns_name):
            raise ValueError(f"invalid netns_name: {self.netns_name!r}")
        if not _IFNAME_RE.fullmatch(self.veth_host) or not _IFNAME_RE.fullmatch(self.veth_ns):
            raise ValueError("veth interface name must be 1..15 ASCII [a-zA-Z0-9_-]")
        if self.veth_host == self.veth_ns:
            raise ValueError("veth_host and veth_ns must differ")
        if not _IDENT_RE.fullmatch(self.table_name):
            raise ValueError(f"invalid table_name: {self.table_name!r}")
        host_tbl = self.host_table_name or f"{self.table_name}_{self.veth_host}"[:32]
        if not _IDENT_RE.fullmatch(host_tbl):
            raise ValueError(f"invalid host_table_name: {host_tbl!r}")
        object.__setattr__(self, "host_table_name", host_tbl)
        ipaddress.IPv4Address(self.host_ipv4)
        ipaddress.IPv4Address(self.ns_ipv4)
        if not 1 <= self.ipv4_prefixlen <= 31:
            raise ValueError("invalid ipv4_prefixlen")
        if self.host_ipv6 or self.ns_ipv6:
            ipaddress.IPv6Address(self.host_ipv6)
            ipaddress.IPv6Address(self.ns_ipv6)
            if not 64 <= self.ipv6_prefixlen <= 127:
                raise ValueError("invalid ipv6_prefixlen")


_SLOT_LOCK = threading.Lock()
_SLOT_STATE = [0]


def allocate_netns_topology(
    *,
    slot_index: int | None = None,
    token: str | None = None,
    config: NetnsEgressConfig | None = None,
) -> NetnsTopology:
    """为单次沙箱分配不冲突且满足 IFNAMSIZ 限制的 netns/veth/IP 拓扑。"""
    cfg = config or NetnsEgressConfig()
    if slot_index is None:
        with _SLOT_LOCK:
            _SLOT_STATE[0] += 1
            index = _SLOT_STATE[0]
    else:
        index = max(1, int(slot_index))
    suffix = (token or secrets.token_hex(6)).lower()
    if not re.fullmatch(r"[a-z0-9]{4,16}", suffix):
        suffix = hashlib.sha256(suffix.encode("utf-8")).hexdigest()[:12]
    v4_pool = ipaddress.ip_network(cfg.veth_ipv4_pool, strict=False)
    v4_subnets = max(1, (v4_pool.num_addresses // 4) - 1)
    v4_offset = ((index - 1) % v4_subnets) + 1
    v4_base = int(v4_pool.network_address) + v4_offset * 4
    host_ipv4 = str(ipaddress.IPv4Address(v4_base + 1))
    ns_ipv4 = str(ipaddress.IPv4Address(v4_base + 2))
    host_ipv6 = ""
    ns_ipv6 = ""
    if cfg.ipv6_enabled:
        v6_pool = ipaddress.ip_network(cfg.veth_ipv6_pool, strict=False)
        v6_subnets = max(1, (v6_pool.num_addresses // 4) - 1)
        v6_offset = ((index - 1) % v6_subnets) + 1
        v6_base = int(v6_pool.network_address) + v6_offset * 4
        host_ipv6 = str(ipaddress.IPv6Address(v6_base + 1))
        ns_ipv6 = str(ipaddress.IPv6Address(v6_base + 2))
    return NetnsTopology(
        netns_name=f"myagent-{suffix[:16]}",
        veth_host=f"vh{suffix[:11]}",
        veth_ns=f"vn{suffix[:11]}",
        host_ipv4=host_ipv4,
        ns_ipv4=ns_ipv4,
        ipv4_prefixlen=30,
        host_ipv6=host_ipv6,
        ns_ipv6=ns_ipv6,
        ipv6_prefixlen=126,
        table_name=cfg.table_name,
    )


@dataclass(frozen=True)
class _CompiledCidrRule:
    cidr: str
    version: int
    port: int | None = None

    def nft_match(self) -> str:
        family = "ip" if self.version == 4 else "ip6"
        return f"{family} daddr {self.cidr}"


@dataclass(frozen=True)
class NetnsEgressPlan:
    """L2 Linux netns + veth + nftables 出站与入站默认拒绝完整规划。"""

    network_access: bool
    mode: str
    code: str
    owner_id: str = ""
    topology: NetnsTopology | None = None
    gateway_ports: tuple[int, ...] = (DEFAULT_PROTECTED_GATEWAY_PORT,)
    denied_ports: tuple[int, ...] = ()
    allow_rules: tuple[_CompiledCidrRule, ...] = ()
    deny_rules: tuple[_CompiledCidrRule, ...] = ()
    unresolved_allow_rules: tuple[str, ...] = ()
    unresolved_deny_rules: tuple[str, ...] = ()
    netns_nftables_policy: str = ""
    host_nftables_policy: str = ""
    config: NetnsEgressConfig = field(default_factory=NetnsEgressConfig)

    @property
    def policy_text(self) -> str:
        return self.netns_nftables_policy


def _canonical_gateway_ports(gateway_ports: Iterable[int]) -> tuple[int, ...]:
    ports = {DEFAULT_PROTECTED_GATEWAY_PORT}
    for port in gateway_ports:
        if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
            ports.add(port)
    return tuple(sorted(ports))


def _is_baseline_blocked_network(network: ipaddress.IPv4Network | ipaddress.IPv6Network) -> bool:
    for blocked in (*PERMANENT_BLOCKED_NETWORKS, *PERMANENT_LOOPBACK_NETWORKS, *_UNSPECIFIED_BASELINE_NETS):
        if network.version == blocked.version and (network.overlaps(blocked) if network.subnet_of(blocked) else False):
            return True
    if network.version == 6 and network.network_address.ipv4_mapped is not None and network.prefixlen >= 96:
        mapped = ipaddress.ip_network((network.network_address.ipv4_mapped, network.prefixlen - 96), strict=False)
        return _is_baseline_blocked_network(mapped)
    return False


def _matching_host_ips(
    rule: EgressRule,
    resolved_ips_by_host: Mapping[str, Iterable[str]],
    resolver: NetworkResolver | None,
) -> tuple[str, ...]:
    ips: list[str] = []
    if rule.host:
        if is_always_blocked_hostname(rule.host):
            return ()
        candidates = resolved_ips_by_host.get(rule.host)
        if candidates is None and resolver is not None:
            try:
                candidates = tuple(str(item) for item in resolver(rule.host))
            except Exception:
                candidates = None
        if candidates:
            ips.extend(str(item) for item in candidates)
    elif rule.suffix:
        if is_always_blocked_hostname(rule.suffix):
            return ()
        suffix_dot = "." + rule.suffix
        for host, values in resolved_ips_by_host.items():
            normalized = str(host).lower().rstrip(".")
            if normalized.endswith(suffix_dot) and not is_always_blocked_hostname(normalized):
                ips.extend(str(item) for item in values)
    deduped: list[str] = []
    for raw in ips:
        try:
            addr = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            continue
        text = str(addr.ipv4_mapped) if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped else str(addr)
        if text not in deduped:
            deduped.append(text)
    return tuple(deduped)


def _compile_rules(
    rules: tuple[EgressRule, ...],
    *,
    is_allow: bool,
    resolved_ips_by_host: Mapping[str, Iterable[str]],
    resolver: NetworkResolver | None,
    gateway_ports: tuple[int, ...],
) -> tuple[tuple[_CompiledCidrRule, ...], tuple[str, ...]]:
    compiled: dict[tuple[str, int, int | None], _CompiledCidrRule] = {}
    unresolved: list[str] = []
    for rule in rules:
        if rule.network is not None:
            if is_allow and (_is_baseline_blocked_network(rule.network) or rule.port in gateway_ports):
                continue
            cidr = str(rule.network)
            key = (cidr, rule.network.version, rule.port)
            compiled[key] = _CompiledCidrRule(cidr, rule.network.version, rule.port)
            continue
        ips = _matching_host_ips(rule, resolved_ips_by_host, resolver)
        if not ips:
            unresolved.append(rule.text)
            continue
        for ip in ips:
            if is_allow and (is_always_blocked_ip(ip) or is_loopback_or_unspecified_ip(ip) or rule.port in gateway_ports):
                continue
            addr = ipaddress.ip_address(ip)
            net = ipaddress.ip_network(addr)
            cidr = str(net)
            key = (cidr, net.version, rule.port)
            compiled[key] = _CompiledCidrRule(cidr, net.version, rule.port)
    ordered = tuple(sorted(compiled.values(), key=lambda item: (item.version, item.cidr, item.port or 0)))
    return ordered, tuple(dict.fromkeys(unresolved))


def _nft_port_set(ports: tuple[int, ...]) -> str:
    return "{ " + ", ".join(str(port) for port in ports) + " }"


def _emit_cidr_rule(rule: _CompiledCidrRule, verdict: str, *, prefix: str = "") -> list[str]:
    head = f"{prefix} " if prefix else ""
    base = rule.nft_match()
    if rule.port is None:
        return [f"{head}{base} {verdict}"]
    return [
        f"{head}{base} tcp dport {rule.port} {verdict}",
        f"{head}{base} udp dport {rule.port} {verdict}",
    ]


def _baseline_drop_lines(*, include_non_lo_guard: bool, gateway_ports: tuple[int, ...],
                         gateway_port_drop_mode: str, host_veth_ip4: str = "",
                         host_veth_ip6: str = "", prefix: str = "") -> list[str]:
    head = f"{prefix} " if prefix else ""
    non_lo = 'oifname != "lo" ' if include_non_lo_guard else ""
    lines = [
        "# Permanent non-overridable metadata & link-local blocklist",
        f"{head}ip daddr 169.254.0.0/16 drop",
        f"{head}ip6 daddr ::ffff:169.254.0.0/112 drop",
        f"{head}ip6 daddr fe80::/10 drop",
        f"{head}ip daddr 100.100.100.200/32 drop",
        f"{head}ip6 daddr fd00:ec2::254/128 drop",
        "# Permanent non-overridable loopback & unspecified blocklist",
        f"{head}{non_lo}ip daddr 127.0.0.0/8 drop",
        f"{head}{non_lo}ip6 daddr ::1/128 drop",
        f"{head}{non_lo}ip6 daddr ::ffff:127.0.0.0/104 drop",
        f"{head}{non_lo}ip daddr 0.0.0.0/8 drop",
        f"{head}{non_lo}ip6 daddr ::/128 drop",
    ]
    if gateway_ports:
        port_set = _nft_port_set(gateway_ports)
        lines.append("# Permanent non-overridable my-agent Gateway bound port drops")
        if gateway_port_drop_mode == "strict":
            lines.append(f"{head}{non_lo}tcp dport {port_set} drop")
            lines.append(f"{head}{non_lo}udp dport {port_set} drop")
        else:
            if host_veth_ip4:
                lines.append(f"{head}ip daddr {host_veth_ip4} tcp dport {port_set} drop")
                lines.append(f"{head}ip daddr {host_veth_ip4} udp dport {port_set} drop")
            if host_veth_ip6:
                lines.append(f"{head}ip6 daddr {host_veth_ip6} tcp dport {port_set} drop")
                lines.append(f"{head}ip6 daddr {host_veth_ip6} udp dport {port_set} drop")
    return lines


def render_netns_nftables_policy(plan: NetnsEgressPlan) -> str:
    """渲染沙箱 netns 内部的确定性 nftables 策略（default-deny inbound + baseline + egress）。"""
    topo = plan.topology
    if topo is None:
        raise NetnsEgressError("NETNS_PLAN_MISSING_TOPOLOGY", "渲染 netns nftables 需要拓扑信息")
    if not plan.network_access:
        return "\n".join([
            f"table inet {topo.table_name} {{",
            "    chain inbound {",
            "        type filter hook input priority filter; policy drop;",
            "    }",
            "    chain forward {",
            "        type filter hook forward priority filter; policy drop;",
            "    }",
            "    chain outbound {",
            "        type filter hook output priority filter; policy drop;",
            "    }",
            "}",
            "",
        ])

    outbound: list[str] = []
    outbound.extend(_baseline_drop_lines(
        include_non_lo_guard=True,
        gateway_ports=plan.gateway_ports,
        gateway_port_drop_mode=plan.config.gateway_port_drop_mode,
        host_veth_ip4=topo.host_ipv4,
        host_veth_ip6=topo.host_ipv6,
    ))
    outbound.append("ct state invalid drop")
    if plan.denied_ports:
        port_set = _nft_port_set(plan.denied_ports)
        outbound.append(f"tcp dport {port_set} drop")
        outbound.append(f"udp dport {port_set} drop")
    for rule in plan.deny_rules:
        outbound.extend(_emit_cidr_rule(rule, "drop"))
    outbound.append("ct state established,related accept")
    outbound.append('oifname "lo" accept')
    for rule in plan.allow_rules:
        outbound.extend(_emit_cidr_rule(rule, "accept"))

    if plan.mode == "public_only":
        for net in _PRIVATE_AND_RESERVED_V4:
            outbound.append(f"ip daddr {net} drop")
        if not plan.config.benchmark_resolution_allowed:
            outbound.append(f"ip daddr {_BENCHMARK_V4} drop")
        for net in _PRIVATE_AND_RESERVED_V6:
            outbound.append(f"ip6 daddr {net} drop")
        outbound.append("accept")
    elif plan.mode == "open":
        outbound.append("accept")
    # allowlist 模式依靠 chain outbound 的 policy drop 默认拒绝未显式放行流量

    indented_outbound = "\n".join(f"        {line}" for line in outbound)
    return "\n".join([
        f"table inet {topo.table_name} {{",
        "    chain inbound {",
        "        type filter hook input priority filter; policy drop;",
        '        iifname "lo" accept',
        "        ct state established,related accept",
        "        ct state invalid drop",
        "    }",
        "    chain forward {",
        "        type filter hook forward priority filter; policy drop;",
        "    }",
        "    chain outbound {",
        "        type filter hook output priority filter; policy drop;",
        indented_outbound,
        "    }",
        "}",
        "",
    ])


def render_host_nftables_policy(plan: NetnsEgressPlan) -> str:
    """渲染宿主机侧针对 veth_host 的 nftables 防护策略（阻止沙箱探测宿主机及未授权转发）。"""
    topo = plan.topology
    if topo is None:
        raise NetnsEgressError("NETNS_PLAN_MISSING_TOPOLOGY", "渲染宿主 nftables 需要拓扑信息")
    veth = f'"{topo.veth_host}"'
    inbound: list[str] = [
        f"iifname != {veth} return",
        *_baseline_drop_lines(
            include_non_lo_guard=False,
            gateway_ports=plan.gateway_ports,
            gateway_port_drop_mode="strict",
        ),
        "ct state established,related accept",
        "drop",
    ]
    forward: list[str] = [
        f"oifname {veth} ct state established,related accept",
        f"oifname {veth} drop",
        f"iifname != {veth} return",
    ]
    if not plan.network_access:
        forward.append("drop")
    else:
        forward.extend(_baseline_drop_lines(
            include_non_lo_guard=False,
            gateway_ports=plan.gateway_ports,
            gateway_port_drop_mode=plan.config.gateway_port_drop_mode,
            host_veth_ip4=topo.host_ipv4,
            host_veth_ip6=topo.host_ipv6,
        ))
        forward.append("ct state invalid drop")
        if plan.denied_ports:
            port_set = _nft_port_set(plan.denied_ports)
            forward.append(f"tcp dport {port_set} drop")
            forward.append(f"udp dport {port_set} drop")
        for rule in plan.deny_rules:
            forward.extend(_emit_cidr_rule(rule, "drop"))
        forward.append("ct state established,related accept")
        for rule in plan.allow_rules:
            forward.extend(_emit_cidr_rule(rule, "accept"))
        if plan.mode == "public_only":
            for net in _PRIVATE_AND_RESERVED_V4:
                forward.append(f"ip daddr {net} drop")
            if not plan.config.benchmark_resolution_allowed:
                forward.append(f"ip daddr {_BENCHMARK_V4} drop")
            for net in _PRIVATE_AND_RESERVED_V6:
                forward.append(f"ip6 daddr {net} drop")
            forward.append("accept")
        elif plan.mode == "open":
            forward.append("accept")
        else:
            forward.append("drop")

    return "\n".join([
        f"table inet {topo.host_table_name} {{",
        "    chain inbound {",
        "        type filter hook input priority filter; policy accept;",
        *(f"        {line}" for line in inbound),
        "    }",
        "    chain forward {",
        "        type filter hook forward priority filter; policy accept;",
        *(f"        {line}" for line in forward),
        "    }",
        "}",
        "",
    ])


def plan_netns_egress(
    record_or_policy: NetworkEgressPolicy | Mapping[str, object] | None,
    *,
    network_enabled: bool = True,
    owner_id: str = "",
    resolved_ips_by_host: Mapping[str, Iterable[str]] | None = None,
    resolver: NetworkResolver | None = None,
    gateway_ports: Iterable[int] = (),
    config: NetnsEgressConfig | None = None,
    topology: NetnsTopology | None = None,
) -> NetnsEgressPlan:
    """根据 owner 出站策略生成 L2 netns/veth/nftables 规划与策略脚本。"""
    cfg = config or NetnsEgressConfig()
    topo = topology or allocate_netns_topology(config=cfg)
    ports = _canonical_gateway_ports(gateway_ports)

    if not network_enabled:
        plan = NetnsEgressPlan(
            network_access=False,
            mode="disabled",
            code="NETWORK_DISABLED",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            config=cfg,
        )
        return NetnsEgressPlan(
            **{
                **plan.__dict__,
                "netns_nftables_policy": render_netns_nftables_policy(plan),
                "host_nftables_policy": render_host_nftables_policy(plan),
            }
        )

    if isinstance(record_or_policy, NetworkEgressPolicy):
        policy = record_or_policy
    elif record_or_policy is None:
        policy = NetworkEgressPolicy(mode="open", source="default")
    else:
        policy = NetworkEgressPolicy.from_record(record_or_policy)
        if policy is None:
            plan = NetnsEgressPlan(
                network_access=False,
                mode="invalid",
                code="EGRESS_POLICY_INVALID",
                owner_id=owner_id,
                topology=topo,
                gateway_ports=ports,
                config=cfg,
            )
            return NetnsEgressPlan(
                **{
                    **plan.__dict__,
                    "netns_nftables_policy": render_netns_nftables_policy(plan),
                    "host_nftables_policy": render_host_nftables_policy(plan),
                }
            )

    try:
        allow_parsed = parsed_egress_rules(policy.allow)
        deny_parsed = parsed_egress_rules(policy.deny)
    except NetworkEgressInvalid:
        plan = NetnsEgressPlan(
            network_access=False,
            mode="invalid",
            code="EGRESS_POLICY_INVALID",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            config=cfg,
        )
        return NetnsEgressPlan(
            **{
                **plan.__dict__,
                "netns_nftables_policy": render_netns_nftables_policy(plan),
                "host_nftables_policy": render_host_nftables_policy(plan),
            }
        )

    resolved_map = resolved_ips_by_host or {}
    compiled_deny, unresolved_deny = _compile_rules(
        deny_parsed,
        is_allow=False,
        resolved_ips_by_host=resolved_map,
        resolver=resolver,
        gateway_ports=ports,
    )
    compiled_allow, unresolved_allow = _compile_rules(
        allow_parsed,
        is_allow=True,
        resolved_ips_by_host=resolved_map,
        resolver=resolver,
        gateway_ports=ports,
    )

    if unresolved_deny and policy.mode in ("open", "public_only"):
        plan = NetnsEgressPlan(
            network_access=False,
            mode=policy.mode,
            code="EGRESS_UNRESOLVED_DENY_RULE",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            denied_ports=tuple(sorted(set(policy.denied_ports))),
            allow_rules=compiled_allow,
            deny_rules=compiled_deny,
            unresolved_allow_rules=unresolved_allow,
            unresolved_deny_rules=unresolved_deny,
            config=cfg,
        )
        return NetnsEgressPlan(
            **{
                **plan.__dict__,
                "netns_nftables_policy": render_netns_nftables_policy(plan),
                "host_nftables_policy": render_host_nftables_policy(plan),
            }
        )

    plan = NetnsEgressPlan(
        network_access=True,
        mode=policy.mode,
        code=f"NETNS_{policy.mode.upper()}",
        owner_id=owner_id,
        topology=topo,
        gateway_ports=ports,
        denied_ports=tuple(sorted(set(policy.denied_ports))),
        allow_rules=compiled_allow,
        deny_rules=compiled_deny,
        unresolved_allow_rules=unresolved_allow,
        unresolved_deny_rules=unresolved_deny,
        config=cfg,
    )
    return NetnsEgressPlan(
        **{
            **plan.__dict__,
            "netns_nftables_policy": render_netns_nftables_policy(plan),
            "host_nftables_policy": render_host_nftables_policy(plan),
        }
    )


def plan_owner_netns_egress(
    home_root: Path,
    owner_id: str,
    *,
    resolved_ips_by_host: Mapping[str, Iterable[str]] | None = None,
    resolver: NetworkResolver | None = None,
    gateway_ports: Iterable[int] = (),
    config: NetnsEgressConfig | None = None,
    topology: NetnsTopology | None = None,
) -> NetnsEgressPlan:
    """从 owners/<owner>/permissions.json 读取权威出站策略并生成 L2 规划。"""
    from ..user_space.owner_policy import read_owner_network_authority

    policy, code = read_owner_network_authority(Path(home_root), owner_id)
    if policy is None:
        cfg = config or NetnsEgressConfig()
        topo = topology or allocate_netns_topology(config=cfg)
        ports = _canonical_gateway_ports(gateway_ports)
        plan = NetnsEgressPlan(
            network_access=False,
            mode="disabled" if code == "NETWORK_DISABLED" else "invalid",
            code=code or "OWNER_PERMISSIONS_INVALID",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            config=cfg,
        )
        return NetnsEgressPlan(
            **{
                **plan.__dict__,
                "netns_nftables_policy": render_netns_nftables_policy(plan),
                "host_nftables_policy": render_host_nftables_policy(plan),
            }
        )
    return plan_netns_egress(
        policy,
        network_enabled=True,
        owner_id=owner_id,
        resolved_ips_by_host=resolved_ips_by_host,
        resolver=resolver,
        gateway_ports=gateway_ports,
        config=config,
        topology=topology,
    )


@dataclass(frozen=True)
class NetnsTeardownReport:
    """netns/veth/nftables 回收结果。"""

    ok: bool
    netns_name: str
    veth_host: str
    steps: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


class NetnsEgressHandle:
    """已下发内核的 L2 netns+veth+nftables 隔离句柄，支持幂等与有界回收。"""

    def __init__(
        self,
        plan: NetnsEgressPlan,
        *,
        ip_path: str,
        nft_path: str,
        runner: NetnsCommandRunner,
        timeout_seconds: float,
        on_close: Callable[[NetnsEgressHandle], None] | None = None,
    ) -> None:
        self.plan = plan
        self.topology = plan.topology
        self._ip_path = ip_path
        self._nft_path = nft_path
        self._runner = runner
        self._timeout = timeout_seconds
        self._on_close = on_close
        self._lock = threading.Lock()
        self._torn_down = False
        self._report: NetnsTeardownReport | None = None
        self.netns_created = False
        self.veth_created = False
        self.host_nft_loaded = False
        self._finalizer = weakref.finalize(self, self._finalize_cleanup)

    def _finalize_cleanup(self) -> None:
        self.teardown()

    def command_prefix(self) -> list[str]:
        if self.topology is None:
            raise NetnsEgressError("NETNS_PLAN_MISSING_TOPOLOGY")
        return [self._ip_path, "netns", "exec", self.topology.netns_name]

    def teardown(self) -> NetnsTeardownReport:
        with self._lock:
            if self._torn_down and self._report is not None:
                return self._report
            self._torn_down = True
            self._finalizer.detach()
            topo = self.topology
            if topo is None:
                self._report = NetnsTeardownReport(True, "", "")
                return self._report
            steps: list[str] = []
            errors: list[str] = []
            commands: list[tuple[str, list[str]]] = []
            if self.host_nft_loaded:
                commands.append(("delete_host_nft", [self._nft_path, "delete", "table", "inet", topo.host_table_name]))
            if self.veth_created:
                commands.append(("delete_veth_host", [self._ip_path, "link", "del", topo.veth_host]))
            if self.netns_created:
                commands.append(("delete_netns", [self._ip_path, "netns", "del", topo.netns_name]))
            for label, argv in commands:
                steps.append(label)
                try:
                    proc = self._runner(argv, timeout=self._timeout)
                    if proc.returncode != 0:
                        stderr = (proc.stderr or "").strip()[:200]
                        errors.append(f"{label}:rc={proc.returncode}:{stderr}")
                except (OSError, subprocess.SubprocessError) as exc:
                    errors.append(f"{label}:{type(exc).__name__}")
            self._report = NetnsTeardownReport(
                ok=not errors,
                netns_name=topo.netns_name,
                veth_host=topo.veth_host,
                steps=tuple(steps),
                errors=tuple(errors),
            )
        if self._on_close is not None:
            self._on_close(self)
        return self._report

    def __enter__(self) -> NetnsEgressHandle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.teardown()


class NetnsEgressManager:
    """协调 L2 netns+veth+nftables 就绪校验、下发、失败回滚与全局清理。"""

    def __init__(
        self,
        *,
        config: NetnsEgressConfig | None = None,
        runner: NetnsCommandRunner | None = None,
        readiness_probe: Callable[[], NetnsEgressReadiness] | None = None,
    ) -> None:
        self.config = config or NetnsEgressConfig()
        self._runner = runner or _default_runner
        self._readiness_probe = readiness_probe or (lambda: probe_netns_egress_readiness(
            runner=self._runner, config=self.config,
        ))
        self._lock = threading.Lock()
        self._handles: set[NetnsEgressHandle] = set()

    def readiness(self) -> NetnsEgressReadiness:
        return self._readiness_probe()

    def active_count(self) -> int:
        with self._lock:
            return len(self._handles)

    def _run_checked(self, argv: list[str], *, input_text: str | None = None, step: str) -> None:
        try:
            proc = self._runner(argv, input_text=input_text, timeout=self.config.command_timeout_seconds)
        except (OSError, subprocess.SubprocessError) as exc:
            raise NetnsEgressError("NETNS_PROVISION_FAILED", f"{step}: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[:200]
            raise NetnsEgressError("NETNS_PROVISION_FAILED", f"{step}: rc={proc.returncode} {detail}".strip())

    def provision(self, plan: NetnsEgressPlan) -> NetnsEgressHandle:
        ready = self.readiness()
        if not ready.ready:
            raise NetnsEgressError(ready.code, ready.detail)
        topo = plan.topology
        if topo is None:
            raise NetnsEgressError("NETNS_PLAN_MISSING_TOPOLOGY", "缺少 netns 拓扑规划")
        ip_bin = ready.ip_path
        nft_bin = ready.nft_path
        handle = NetnsEgressHandle(
            plan,
            ip_path=ip_bin,
            nft_path=nft_bin,
            runner=self._runner,
            timeout_seconds=self.config.command_timeout_seconds,
            on_close=self._unregister_handle,
        )
        with self._lock:
            self._handles.add(handle)
        try:
            self._run_checked([ip_bin, "netns", "add", topo.netns_name], step="netns_add")
            handle.netns_created = True
            self._run_checked(
                [ip_bin, "netns", "exec", topo.netns_name, ip_bin, "link", "set", "lo", "up"],
                step="netns_lo_up",
            )
            if plan.network_access:
                self._run_checked(
                    [ip_bin, "link", "add", topo.veth_host, "type", "veth", "peer", "name", topo.veth_ns],
                    step="veth_add",
                )
                handle.veth_created = True
                self._run_checked(
                    [ip_bin, "link", "set", topo.veth_ns, "netns", topo.netns_name],
                    step="veth_move",
                )
                self._run_checked(
                    [ip_bin, "addr", "add", f"{topo.host_ipv4}/{topo.ipv4_prefixlen}", "dev", topo.veth_host],
                    step="host_veth_addr4",
                )
                if topo.host_ipv6:
                    self._run_checked(
                        [ip_bin, "-6", "addr", "add", f"{topo.host_ipv6}/{topo.ipv6_prefixlen}", "dev", topo.veth_host],
                        step="host_veth_addr6",
                    )
                self._run_checked([ip_bin, "link", "set", topo.veth_host, "up"], step="host_veth_up")
                self._run_checked(
                    [ip_bin, "netns", "exec", topo.netns_name, ip_bin, "addr", "add",
                     f"{topo.ns_ipv4}/{topo.ipv4_prefixlen}", "dev", topo.veth_ns],
                    step="ns_veth_addr4",
                )
                if topo.ns_ipv6:
                    self._run_checked(
                        [ip_bin, "netns", "exec", topo.netns_name, ip_bin, "-6", "addr", "add",
                         f"{topo.ns_ipv6}/{topo.ipv6_prefixlen}", "dev", topo.veth_ns],
                        step="ns_veth_addr6",
                    )
                self._run_checked(
                    [ip_bin, "netns", "exec", topo.netns_name, ip_bin, "link", "set", topo.veth_ns, "up"],
                    step="ns_veth_up",
                )
                self._run_checked(
                    [ip_bin, "netns", "exec", topo.netns_name, ip_bin, "route", "add",
                     "default", "via", topo.host_ipv4, "dev", topo.veth_ns],
                    step="ns_route_default4",
                )
                if topo.host_ipv6 and topo.ns_ipv6:
                    self._run_checked(
                        [ip_bin, "netns", "exec", topo.netns_name, ip_bin, "-6", "route", "add",
                         "default", "via", topo.host_ipv6, "dev", topo.veth_ns],
                        step="ns_route_default6",
                    )
            self._run_checked(
                [ip_bin, "netns", "exec", topo.netns_name, nft_bin, "-f", "-"],
                input_text=plan.netns_nftables_policy,
                step="ns_nft_load",
            )
            if plan.network_access:
                self._run_checked(
                    [nft_bin, "-f", "-"],
                    input_text=plan.host_nftables_policy,
                    step="host_nft_load",
                )
                handle.host_nft_loaded = True
            return handle
        except BaseException:
            handle.teardown()
            raise

    def _unregister_handle(self, handle: NetnsEgressHandle) -> None:
        with self._lock:
            self._handles.discard(handle)

    def teardown_all(self) -> tuple[NetnsTeardownReport, ...]:
        with self._lock:
            handles = list(self._handles)
        return tuple(handle.teardown() for handle in handles)


__all__ = [
    "NetnsCommandRunner",
    "NetnsEgressConfig",
    "NetnsEgressError",
    "NetnsEgressHandle",
    "NetnsEgressManager",
    "NetnsEgressPlan",
    "NetnsEgressReadiness",
    "NetnsTeardownReport",
    "NetnsTopology",
    "allocate_netns_topology",
    "plan_netns_egress",
    "plan_owner_netns_egress",
    "probe_netns_egress_readiness",
    "render_host_nftables_policy",
    "render_netns_nftables_policy",
]
