"""Linux netns + veth + nftables 可选 L2 出站策略与入站默认拒绝后端。

提供：
- 宿主能力就绪探测（非 Linux、缺少 ip/nft 或缺少 CAP_NET_ADMIN 时 fail-closed，不影响现有 L1 沙箱执行）；
- 兼容 permissions.json（network.enabled / network.egress）与 NetworkEgressPolicy 的结构化规划；
- 确定性 nftables 策略渲染（严格 default-deny inbound 仅保留 ct state established,related accept；
  不可覆盖的永久基线阻断；端口规则与 CIDR allow/deny 规则；带 counter comment 审计标注）；
- 基于 fcntl.flock 的跨进程原子 /30（与可选 /126）子网租约分配与陈旧租约回收；
- 逐步骤完成状态追踪、失败保留待清理句柄重试、以及 EgressAuditStore 结构化裁决增量刷新。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import platform
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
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

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

_LOGGER = logging.getLogger("agent_py_agent.egress.netns")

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
_ABSENT_ERR_MARKERS = (
    "enoent",
    "no such file or directory",
    "cannot find device",
    "does not exist",
)
_AUDIT_COMMENT_PREFIX = "myagent:"
_NETNS_AUDIT_OP_NAMESPACE = uuid.UUID("c4b7f83e-6b44-4d30-9f5c-88e9b5c64f10")

NetnsCommandRunner = Callable[..., subprocess.CompletedProcess]
NetnsHostAddrsProbe = Callable[[], str]
NetnsCounterSource = Callable[["NetnsEgressHandle"], str | Mapping[str, object] | Iterable[str | Mapping[str, object]]]


class NetnsEgressError(RuntimeError):
    """L2 Linux netns/veth/nftables 规划或部署失败（fail-closed）。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class NetnsEgressConfigError(ValueError):
    """保留无效设置名，状态投影不公开设置原值。"""

    def __init__(self, field: str):
        super().__init__(f"NETNS_CONFIG_INVALID: {field}")
        self.field = field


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
    lease_dir: str = ""
    audit_flush_max_events: int = 256

    def __post_init__(self) -> None:
        if not isinstance(self.table_name, str) or not _IDENT_RE.fullmatch(self.table_name):
            raise NetnsEgressConfigError("table_name")
        try:
            timeout = float(self.command_timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise NetnsEgressConfigError("command_timeout_seconds") from exc
        if not (0.1 <= timeout <= 120.0):
            raise NetnsEgressConfigError("command_timeout_seconds")
        try:
            v4 = ipaddress.ip_network(self.veth_ipv4_pool, strict=False)
        except ValueError as exc:
            raise NetnsEgressConfigError("veth_ipv4_pool") from exc
        if v4.version != 4 or v4.prefixlen > 29:
            raise NetnsEgressConfigError("veth_ipv4_pool")
        if any(v4.overlaps(net) for net in (*PERMANENT_BLOCKED_NETWORKS, *PERMANENT_LOOPBACK_NETWORKS) if net.version == 4):
            raise NetnsEgressConfigError("veth_ipv4_pool_overlaps_baseline")
        if self.ipv6_enabled:
            try:
                v6 = ipaddress.ip_network(self.veth_ipv6_pool, strict=False)
            except ValueError as exc:
                raise NetnsEgressConfigError("veth_ipv6_pool") from exc
            if v6.version != 6 or v6.prefixlen > 124:
                raise NetnsEgressConfigError("veth_ipv6_pool")
            if any(v6.overlaps(net) for net in (*PERMANENT_BLOCKED_NETWORKS, *PERMANENT_LOOPBACK_NETWORKS) if net.version == 6):
                raise NetnsEgressConfigError("veth_ipv6_pool_overlaps_baseline")
        if self.gateway_port_drop_mode not in ("strict", "local_only"):
            raise NetnsEgressConfigError("gateway_port_drop_mode")
        if type(self.audit_flush_max_events) is not int or not 1 <= self.audit_flush_max_events <= 4096:
            raise NetnsEgressConfigError("audit_flush_max_events")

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
                raise NetnsEgressConfigError("MY_AGENT_NETNS_TIMEOUT_SECONDS") from exc
        if raw := str(source.get("MY_AGENT_NETNS_IPV6") or "").strip().lower():
            if raw in ("1", "true", "yes", "on"):
                kwargs["ipv6_enabled"] = True
            elif raw in ("0", "false", "no", "off"):
                kwargs["ipv6_enabled"] = False
            else:
                raise NetnsEgressConfigError("MY_AGENT_NETNS_IPV6")
        if raw := str(source.get("MY_AGENT_NETNS_GATEWAY_DROP_MODE") or "").strip():
            kwargs["gateway_port_drop_mode"] = raw
        if raw := str(source.get("MY_AGENT_NETNS_LEASE_DIR") or "").strip():
            kwargs["lease_dir"] = raw
        if raw := str(source.get("MY_AGENT_NETNS_AUDIT_MAX_EVENTS") or "").strip():
            try:
                kwargs["audit_flush_max_events"] = int(raw)
            except ValueError as exc:
                raise NetnsEgressConfigError("MY_AGENT_NETNS_AUDIT_MAX_EVENTS") from exc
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
    cfg = config or NetnsEgressConfig.from_environment()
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


def _topology_for_slot(
    slot_index: int,
    *,
    token: str | None = None,
    config: NetnsEgressConfig | None = None,
) -> NetnsTopology:
    cfg = config or NetnsEgressConfig.from_environment()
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


def allocate_netns_topology(
    *,
    slot_index: int | None = None,
    token: str | None = None,
    config: NetnsEgressConfig | None = None,
) -> NetnsTopology:
    """为纯规划构造 netns/veth/IP 拓扑（显式 slot_index 时无副作用，实际下发由 flock 租约分配）。"""
    return _topology_for_slot(1 if slot_index is None else slot_index, token=token, config=config)


def _resolve_lease_dir(config: NetnsEgressConfig, *, host_root: str | Path | None = None) -> Path:
    if config.lease_dir:
        return Path(config.lease_dir)
    if host_root:
        return Path(host_root) / "data" / "netns-leases"
    uid = os.geteuid() if hasattr(os, "geteuid") else "user"
    return Path(tempfile.gettempdir()) / f"my-agent-netns-leases-{uid}"


def _default_pid_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _default_host_addrs_probe(ip_path: str = "", timeout: float = 5.0) -> str:
    if platform.system() != "Linux":
        return ""
    resolved_ip = ip_path or (shutil.which("ip") or "")
    if not resolved_ip:
        return ""
    try:
        proc = subprocess.run([resolved_ip, "-o", "addr", "show"], text=True, capture_output=True, timeout=timeout, check=False)
        return proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _parse_host_addrs(text: str) -> tuple[set[str], list[ipaddress.IPv4Network | ipaddress.IPv6Network]]:
    active_ifaces: set[str] = set()
    active_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for line in str(text or "").splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[0].rstrip(":").isdigit():
            continue
        ifname = parts[1].split("@", 1)[0]
        active_ifaces.add(ifname)
        for idx, token in enumerate(parts[:-1]):
            if token in ("inet", "inet6"):
                candidate = parts[idx + 1].split("/", 1)[0]
                try:
                    addr = ipaddress.ip_address(candidate)
                    active_nets.append(ipaddress.ip_network(addr))
                except ValueError:
                    pass
    return active_ifaces, active_nets


@contextmanager
def _lease_flock(lease_dir: Path):
    lease_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lease_dir, 0o700)
    except OSError:
        pass
    lock_path = lease_dir / ".subnet-pool.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield lease_dir
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_leases_file(state_path: Path) -> dict[str, dict[str, object]]:
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _write_leases_file(state_path: Path, leases: Mapping[str, Mapping[str, object]]) -> None:
    tmp_path = state_path.with_name(f".leases.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    payload = json.dumps(leases, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, state_path)


class NetnsSubnetLease:
    """跨进程 fcntl.flock 保护的 /30（与可选 /126）子网租约。"""

    def __init__(self, *, slot_key: str, slot_index: int, lease_dir: Path, topology: NetnsTopology) -> None:
        self.slot_key = slot_key
        self.slot_index = slot_index
        self.lease_dir = lease_dir
        self.topology = topology
        self._released = False
        self._lock = threading.Lock()

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> bool:
        with self._lock:
            if self._released:
                return True
            state_path = self.lease_dir / "leases.json"
            with _lease_flock(self.lease_dir):
                leases = _read_leases_file(state_path)
                entry = leases.get(self.slot_key)
                if entry is not None and (
                    entry.get("netns_name") == self.topology.netns_name
                    and entry.get("veth_host") == self.topology.veth_host
                ):
                    del leases[self.slot_key]
                    _write_leases_file(state_path, leases)
            self._released = True
            return True


def acquire_netns_subnet_lease(
    *,
    config: NetnsEgressConfig | None = None,
    host_root: str | Path | None = None,
    token: str | None = None,
    requested_topology: NetnsTopology | None = None,
    host_addrs_probe: NetnsHostAddrsProbe | None = None,
    pid_alive_probe: Callable[[int], bool] | None = None,
    ip_path: str = "",
) -> NetnsSubnetLease:
    """在 flock 下清理死进程陈旧租约、核查宿主活跃接口并原子分配空闲 /30 子网租约。"""
    cfg = config or NetnsEgressConfig.from_environment()
    lease_dir = _resolve_lease_dir(cfg, host_root=host_root)
    state_path = lease_dir / "leases.json"
    addrs_text = host_addrs_probe() if host_addrs_probe is not None else _default_host_addrs_probe(ip_path, cfg.command_timeout_seconds)
    active_ifaces, active_nets = _parse_host_addrs(addrs_text)
    pid_alive = pid_alive_probe or _default_pid_alive

    v4_pool = ipaddress.ip_network(cfg.veth_ipv4_pool, strict=False)
    total_v4_slots = max(1, (v4_pool.num_addresses // 4) - 1)
    v6_pool = ipaddress.ip_network(cfg.veth_ipv6_pool, strict=False) if cfg.ipv6_enabled else None
    total_v6_slots = max(1, (v6_pool.num_addresses // 4) - 1) if v6_pool is not None else total_v4_slots
    max_slots = min(total_v4_slots, total_v6_slots)

    with _lease_flock(lease_dir):
        leases = _read_leases_file(state_path)
        for key in list(leases):
            item = leases[key]
            pid_val = item.get("pid")
            veth_name = str(item.get("veth_host") or "")
            alive = pid_alive(pid_val) if isinstance(pid_val, int) else False
            if not alive and veth_name not in active_ifaces:
                del leases[key]

        def _overlaps_live(topo: NetnsTopology) -> bool:
            if topo.veth_host in active_ifaces or topo.veth_ns in active_ifaces:
                return True
            cand_v4 = ipaddress.ip_network(f"{topo.host_ipv4}/{topo.ipv4_prefixlen}", strict=False)
            if any(net.version == 4 and cand_v4.overlaps(net) for net in active_nets):
                return True
            if topo.host_ipv6:
                cand_v6 = ipaddress.ip_network(f"{topo.host_ipv6}/{topo.ipv6_prefixlen}", strict=False)
                if any(net.version == 6 and cand_v6.overlaps(net) for net in active_nets):
                    return True
            return False

        def _overlaps_leases(topo: NetnsTopology) -> bool:
            cand_v4 = ipaddress.ip_network(f"{topo.host_ipv4}/{topo.ipv4_prefixlen}", strict=False)
            for item in leases.values():
                if item.get("veth_host") == topo.veth_host or item.get("netns_name") == topo.netns_name:
                    return True
                other_v4_raw = str(item.get("host_ipv4") or "")
                other_plen = item.get("ipv4_prefixlen", 30)
                if other_v4_raw:
                    try:
                        other_v4 = ipaddress.ip_network(f"{other_v4_raw}/{other_plen}", strict=False)
                        if cand_v4.overlaps(other_v4):
                            return True
                    except ValueError:
                        pass
            return False

        chosen_slot = 0
        chosen_key = ""
        chosen_topo: NetnsTopology | None = None
        if requested_topology is not None:
            if _overlaps_leases(requested_topology) or _overlaps_live(requested_topology):
                raise NetnsEgressError(
                    "NETNS_SUBNET_POOL_EXHAUSTED",
                    f"显式拓扑 {requested_topology.host_ipv4}/{requested_topology.ipv4_prefixlen} 已被占用",
                )
            chosen_slot = 0
            chosen_key = f"explicit:{requested_topology.netns_name}:{requested_topology.veth_host}"
            chosen_topo = requested_topology
        else:
            for slot in range(1, max_slots + 1):
                slot_key = str(slot)
                if slot_key in leases:
                    continue
                candidate = _topology_for_slot(slot, token=token, config=cfg)
                if _overlaps_live(candidate) or _overlaps_leases(candidate):
                    continue
                chosen_slot = slot
                chosen_key = slot_key
                chosen_topo = candidate
                break

        if chosen_topo is None:
            _write_leases_file(state_path, leases)
            raise NetnsEgressError(
                "NETNS_SUBNET_POOL_EXHAUSTED",
                f"L2 netns 子网池 {cfg.veth_ipv4_pool} 无可用 /30 槽位",
            )

        leases[chosen_key] = {
            "slot": chosen_slot,
            "pid": os.getpid(),
            "netns_name": chosen_topo.netns_name,
            "veth_host": chosen_topo.veth_host,
            "veth_ns": chosen_topo.veth_ns,
            "host_ipv4": chosen_topo.host_ipv4,
            "ns_ipv4": chosen_topo.ns_ipv4,
            "ipv4_prefixlen": chosen_topo.ipv4_prefixlen,
            "host_ipv6": chosen_topo.host_ipv6,
            "ns_ipv6": chosen_topo.ns_ipv6,
            "ipv6_prefixlen": chosen_topo.ipv6_prefixlen,
            "created_at": time.time(),
        }
        _write_leases_file(state_path, leases)
        return NetnsSubnetLease(
            slot_key=chosen_key,
            slot_index=chosen_slot,
            lease_dir=lease_dir,
            topology=chosen_topo,
        )


@dataclass(frozen=True)
class _CompiledCidrRule:
    cidr: str
    version: int
    port: int | None = None

    def nft_match(self) -> str:
        family = "ip" if self.version == 4 else "ip6"
        return f"{family} daddr {self.cidr}"

    def label(self) -> str:
        return f"{self.cidr}:{self.port}" if self.port is not None else self.cidr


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
    host_root: str = ""
    attempt_id: str = ""
    policy_sha256: str = ""
    explicit_topology: bool = False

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


def _audit_action(verdict: str, decision: str, code: str, rule_label: str) -> str:
    clean_rule = re.sub(r"[^a-zA-Z0-9_.:/\[\]-]", "_", rule_label)[:64]
    return f'counter {verdict} comment "{_AUDIT_COMMENT_PREFIX}{decision}:{code}:{clean_rule}"'


def _emit_cidr_rule(rule: _CompiledCidrRule, verdict: str, *, code: str, prefix: str = "") -> list[str]:
    head = f"{prefix} " if prefix else ""
    base = rule.nft_match()
    decision = "allow" if verdict == "accept" else "deny"
    action = _audit_action(verdict, decision, code, rule.label())
    if rule.port is None:
        return [f"{head}{base} {action}"]
    return [
        f"{head}{base} tcp dport {rule.port} {action}",
        f"{head}{base} udp dport {rule.port} {action}",
    ]


def _baseline_drop_lines(*, include_non_lo_guard: bool, gateway_ports: tuple[int, ...],
                         gateway_port_drop_mode: str, host_veth_ip4: str = "",
                         host_veth_ip6: str = "", prefix: str = "") -> list[str]:
    head = f"{prefix} " if prefix else ""
    non_lo = 'oifname != "lo" ' if include_non_lo_guard else ""
    lines = [
        "# Permanent non-overridable metadata & link-local blocklist",
        f"{head}ip daddr 169.254.0.0/16 {_audit_action('drop', 'deny', 'EGRESS_METADATA_BLOCKED', '169.254.0.0/16')}",
        f"{head}ip6 daddr ::ffff:169.254.0.0/112 {_audit_action('drop', 'deny', 'EGRESS_METADATA_BLOCKED', '::ffff:169.254.0.0/112')}",
        f"{head}ip6 daddr fe80::/10 {_audit_action('drop', 'deny', 'EGRESS_METADATA_BLOCKED', 'fe80::/10')}",
        f"{head}ip daddr 100.100.100.200/32 {_audit_action('drop', 'deny', 'EGRESS_METADATA_BLOCKED', '100.100.100.200/32')}",
        f"{head}ip6 daddr fd00:ec2::254/128 {_audit_action('drop', 'deny', 'EGRESS_METADATA_BLOCKED', 'fd00:ec2::254/128')}",
        "# Permanent non-overridable loopback & unspecified blocklist",
        f"{head}{non_lo}ip daddr 127.0.0.0/8 {_audit_action('drop', 'deny', 'EGRESS_LOOPBACK_BLOCKED', '127.0.0.0/8')}",
        f"{head}{non_lo}ip6 daddr ::1/128 {_audit_action('drop', 'deny', 'EGRESS_LOOPBACK_BLOCKED', '::1/128')}",
        f"{head}{non_lo}ip6 daddr ::ffff:127.0.0.0/104 {_audit_action('drop', 'deny', 'EGRESS_LOOPBACK_BLOCKED', '::ffff:127.0.0.0/104')}",
        f"{head}{non_lo}ip daddr 0.0.0.0/8 {_audit_action('drop', 'deny', 'EGRESS_LOOPBACK_BLOCKED', '0.0.0.0/8')}",
        f"{head}{non_lo}ip6 daddr ::/128 {_audit_action('drop', 'deny', 'EGRESS_LOOPBACK_BLOCKED', '::/128')}",
    ]
    if gateway_ports:
        port_set = _nft_port_set(gateway_ports)
        port_tag = ",".join(str(p) for p in gateway_ports[:4])
        gw_action = _audit_action("drop", "deny", "EGRESS_GATEWAY_PORT_BLOCKED", f"gw:{port_tag}")
        lines.append("# Permanent non-overridable my-agent Gateway bound port drops")
        if gateway_port_drop_mode == "strict":
            lines.append(f"{head}{non_lo}tcp dport {port_set} {gw_action}")
            lines.append(f"{head}{non_lo}udp dport {port_set} {gw_action}")
        else:
            if host_veth_ip4:
                lines.append(f"{head}ip daddr {host_veth_ip4} tcp dport {port_set} {gw_action}")
                lines.append(f"{head}ip daddr {host_veth_ip4} udp dport {port_set} {gw_action}")
            if host_veth_ip6:
                lines.append(f"{head}ip6 daddr {host_veth_ip6} tcp dport {port_set} {gw_action}")
                lines.append(f"{head}ip6 daddr {host_veth_ip6} udp dport {port_set} {gw_action}")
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
            f"        {_audit_action('drop', 'deny', 'EGRESS_INBOUND_DENIED', 'default')}",
            "    }",
            "    chain forward {",
            "        type filter hook forward priority filter; policy drop;",
            "    }",
            "    chain outbound {",
            "        type filter hook output priority filter; policy drop;",
            f"        {_audit_action('drop', 'deny', 'NETWORK_DISABLED', 'default')}",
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
        paction = _audit_action("drop", "deny", "EGRESS_PORT_DENIED", ",".join(str(p) for p in plan.denied_ports[:4]))
        outbound.append(f"tcp dport {port_set} {paction}")
        outbound.append(f"udp dport {port_set} {paction}")
    for rule in plan.deny_rules:
        outbound.extend(_emit_cidr_rule(rule, "drop", code="EGRESS_DENYLISTED"))
    outbound.append("ct state established,related accept")
    outbound.append('oifname "lo" accept')
    for rule in plan.allow_rules:
        outbound.extend(_emit_cidr_rule(rule, "accept", code="EGRESS_ALLOWLISTED"))

    if plan.mode == "public_only":
        for net in _PRIVATE_AND_RESERVED_V4:
            outbound.append(f"ip daddr {net} {_audit_action('drop', 'deny', 'EGRESS_PRIVATE_BLOCKED', str(net))}")
        if not plan.config.benchmark_resolution_allowed:
            outbound.append(f"ip daddr {_BENCHMARK_V4} {_audit_action('drop', 'deny', 'EGRESS_PRIVATE_BLOCKED', str(_BENCHMARK_V4))}")
        for net in _PRIVATE_AND_RESERVED_V6:
            outbound.append(f"ip6 daddr {net} {_audit_action('drop', 'deny', 'EGRESS_PRIVATE_BLOCKED', str(net))}")
        outbound.append(_audit_action("accept", "allow", "EGRESS_ALLOWED", "public_only"))
    elif plan.mode == "open":
        outbound.append(_audit_action("accept", "allow", "EGRESS_ALLOWED", "open"))
    else:
        outbound.append(_audit_action("drop", "deny", "EGRESS_NOT_ALLOWLISTED", "default"))

    indented_outbound = "\n".join(f"        {line}" for line in outbound)
    return "\n".join([
        f"table inet {topo.table_name} {{",
        "    chain inbound {",
        "        type filter hook input priority filter; policy drop;",
        '        iifname "lo" accept',
        "        ct state established,related accept",
        "        ct state invalid drop",
        f"        {_audit_action('drop', 'deny', 'EGRESS_INBOUND_DENIED', 'default')}",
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
        _audit_action("drop", "deny", "EGRESS_HOST_INBOUND_DENIED", "veth_host"),
    ]
    forward: list[str] = [
        f"oifname {veth} ct state established,related accept",
        f"oifname {veth} {_audit_action('drop', 'deny', 'EGRESS_INBOUND_DENIED', 'veth_host')}",
        f"iifname != {veth} return",
    ]
    if not plan.network_access:
        forward.append(_audit_action("drop", "deny", "NETWORK_DISABLED", "veth_host"))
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
            paction = _audit_action("drop", "deny", "EGRESS_PORT_DENIED", ",".join(str(p) for p in plan.denied_ports[:4]))
            forward.append(f"tcp dport {port_set} {paction}")
            forward.append(f"udp dport {port_set} {paction}")
        for rule in plan.deny_rules:
            forward.extend(_emit_cidr_rule(rule, "drop", code="EGRESS_DENYLISTED"))
        forward.append("ct state established,related accept")
        for rule in plan.allow_rules:
            forward.extend(_emit_cidr_rule(rule, "accept", code="EGRESS_ALLOWLISTED"))
        if plan.mode == "public_only":
            for net in _PRIVATE_AND_RESERVED_V4:
                forward.append(f"ip daddr {net} {_audit_action('drop', 'deny', 'EGRESS_PRIVATE_BLOCKED', str(net))}")
            if not plan.config.benchmark_resolution_allowed:
                forward.append(f"ip daddr {_BENCHMARK_V4} {_audit_action('drop', 'deny', 'EGRESS_PRIVATE_BLOCKED', str(_BENCHMARK_V4))}")
            for net in _PRIVATE_AND_RESERVED_V6:
                forward.append(f"ip6 daddr {net} {_audit_action('drop', 'deny', 'EGRESS_PRIVATE_BLOCKED', str(net))}")
            forward.append(_audit_action("accept", "allow", "EGRESS_ALLOWED", "public_only"))
        elif plan.mode == "open":
            forward.append(_audit_action("accept", "allow", "EGRESS_ALLOWED", "open"))
        else:
            forward.append(_audit_action("drop", "deny", "EGRESS_NOT_ALLOWLISTED", "default"))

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


def _policy_digest(policy: NetworkEgressPolicy | None, *, network_enabled: bool) -> str:
    payload = (
        {"network_enabled": network_enabled, **policy.to_record()}
        if policy is not None
        else {"network_enabled": network_enabled, "mode": "invalid"}
    )
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _with_rendered_policies(plan: NetnsEgressPlan) -> NetnsEgressPlan:
    return NetnsEgressPlan(
        network_access=plan.network_access,
        mode=plan.mode,
        code=plan.code,
        owner_id=plan.owner_id,
        topology=plan.topology,
        gateway_ports=plan.gateway_ports,
        denied_ports=plan.denied_ports,
        allow_rules=plan.allow_rules,
        deny_rules=plan.deny_rules,
        unresolved_allow_rules=plan.unresolved_allow_rules,
        unresolved_deny_rules=plan.unresolved_deny_rules,
        netns_nftables_policy=render_netns_nftables_policy(plan),
        host_nftables_policy=render_host_nftables_policy(plan),
        config=plan.config,
        host_root=plan.host_root,
        attempt_id=plan.attempt_id,
        policy_sha256=plan.policy_sha256,
        explicit_topology=plan.explicit_topology,
    )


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
    host_root: str | Path = "",
    attempt_id: str = "",
) -> NetnsEgressPlan:
    """根据 owner 出站策略生成 L2 netns/veth/nftables 规划与策略脚本。"""
    cfg = config or NetnsEgressConfig.from_environment()
    explicit_topo = topology is not None
    topo = topology or allocate_netns_topology(config=cfg)
    ports = _canonical_gateway_ports(gateway_ports)
    root_text = str(host_root) if host_root else ""

    if not network_enabled:
        return _with_rendered_policies(NetnsEgressPlan(
            network_access=False,
            mode="disabled",
            code="NETWORK_DISABLED",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            config=cfg,
            host_root=root_text,
            attempt_id=attempt_id,
            policy_sha256=_policy_digest(None, network_enabled=False),
            explicit_topology=explicit_topo,
        ))

    if isinstance(record_or_policy, NetworkEgressPolicy):
        policy = record_or_policy
    elif record_or_policy is None:
        policy = NetworkEgressPolicy(mode="open", source="default")
    else:
        policy = NetworkEgressPolicy.from_record(record_or_policy)
        if policy is None:
            return _with_rendered_policies(NetnsEgressPlan(
                network_access=False,
                mode="invalid",
                code="EGRESS_POLICY_INVALID",
                owner_id=owner_id,
                topology=topo,
                gateway_ports=ports,
                config=cfg,
                host_root=root_text,
                attempt_id=attempt_id,
                policy_sha256=_policy_digest(None, network_enabled=True),
                explicit_topology=explicit_topo,
            ))

    digest = _policy_digest(policy, network_enabled=True)
    try:
        allow_parsed = parsed_egress_rules(policy.allow)
        deny_parsed = parsed_egress_rules(policy.deny)
    except NetworkEgressInvalid:
        return _with_rendered_policies(NetnsEgressPlan(
            network_access=False,
            mode="invalid",
            code="EGRESS_POLICY_INVALID",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            config=cfg,
            host_root=root_text,
            attempt_id=attempt_id,
            policy_sha256=digest,
            explicit_topology=explicit_topo,
        ))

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
        return _with_rendered_policies(NetnsEgressPlan(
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
            host_root=root_text,
            attempt_id=attempt_id,
            policy_sha256=digest,
            explicit_topology=explicit_topo,
        ))

    return _with_rendered_policies(NetnsEgressPlan(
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
        host_root=root_text,
        attempt_id=attempt_id,
        policy_sha256=digest,
        explicit_topology=explicit_topo,
    ))


def plan_owner_netns_egress(
    home_root: Path,
    owner_id: str,
    *,
    resolved_ips_by_host: Mapping[str, Iterable[str]] | None = None,
    resolver: NetworkResolver | None = None,
    gateway_ports: Iterable[int] = (),
    config: NetnsEgressConfig | None = None,
    topology: NetnsTopology | None = None,
    attempt_id: str = "",
) -> NetnsEgressPlan:
    """从 owners/<owner>/permissions.json 读取权威出站策略并生成 L2 规划。"""
    from ..user_space.owner_policy import read_owner_network_authority

    cfg = config or NetnsEgressConfig.from_environment()
    policy, code = read_owner_network_authority(Path(home_root), owner_id)
    if policy is None:
        topo = topology or allocate_netns_topology(config=cfg)
        ports = _canonical_gateway_ports(gateway_ports)
        return _with_rendered_policies(NetnsEgressPlan(
            network_access=False,
            mode="disabled" if code == "NETWORK_DISABLED" else "invalid",
            code=code or "OWNER_PERMISSIONS_INVALID",
            owner_id=owner_id,
            topology=topo,
            gateway_ports=ports,
            config=cfg,
            host_root=str(home_root),
            attempt_id=attempt_id,
            policy_sha256=_policy_digest(None, network_enabled=(code != "NETWORK_DISABLED")),
            explicit_topology=topology is not None,
        ))
    return plan_netns_egress(
        policy,
        network_enabled=True,
        owner_id=owner_id,
        resolved_ips_by_host=resolved_ips_by_host,
        resolver=resolver,
        gateway_ports=gateway_ports,
        config=cfg,
        topology=topology,
        host_root=str(home_root),
        attempt_id=attempt_id,
    )


@dataclass(frozen=True)
class NetnsTeardownReport:
    """netns/veth/nftables 回收结果。"""

    ok: bool
    netns_name: str
    veth_host: str
    steps: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    audit_flushed: int = 0
    audit_dropped: int = 0
    audit_errors: int = 0
    audit_pending: int = 0


@dataclass(frozen=True)
class _PendingAuditEvent:
    operation_id: str
    owner_id: str
    decision: str
    code: str
    policy_mode: str
    host: str
    port: int
    attempt_id: str
    policy_sha256: str
    packets: int
    direction: str

    def to_record(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "owner_id": self.owner_id,
            "decision": self.decision,
            "code": self.code,
            "policy_mode": self.policy_mode,
            "host": self.host,
            "port": self.port,
            "attempt_id": self.attempt_id,
            "policy_sha256": self.policy_sha256,
            "packets": self.packets,
            "direction": self.direction,
        }


def _is_already_absent_error(stderr: str) -> bool:
    lowered = str(stderr or "").lower()
    return any(marker in lowered for marker in _ABSENT_ERR_MARKERS)


def _parse_audit_comment(comment: str) -> tuple[str, str, str] | None:
    if not comment.startswith(_AUDIT_COMMENT_PREFIX):
        return None
    parts = comment[len(_AUDIT_COMMENT_PREFIX) :].split(":", 2)
    if len(parts) != 3:
        return None
    decision, code, rule_label = parts
    if decision not in ("allow", "deny") or not code:
        return None
    return decision, code, rule_label


def _extract_host_port_from_rule(rule_label: str) -> tuple[str, int]:
    if not rule_label or rule_label in ("default", "public_only", "open", "veth_host"):
        return "", 0
    if rule_label.startswith("gw:"):
        first = rule_label[3:].split(",", 1)[0]
        return ("127.0.0.1", int(first)) if first.isdigit() else ("", 0)
    if rule_label.isdigit():
        return "", int(rule_label)
    if rule_label.startswith("[") and "]:" in rule_label:
        addr_part, port_part = rule_label[1:].split("]:", 1)
        host_only = addr_part.split("/", 1)[0]
        return (host_only, int(port_part)) if port_part.isdigit() else (host_only, 0)
    if rule_label.count(":") == 1:
        addr_part, port_part = rule_label.split(":", 1)
        host_only = addr_part.split("/", 1)[0]
        return (host_only, int(port_part)) if port_part.isdigit() else (host_only, 0)
    return rule_label.split("/", 1)[0], 0


def _extract_nft_rule_counters(doc: Mapping[str, object], *, default_table: str = "") -> list[tuple[str, str, str, int]]:
    items = doc.get("nftables")
    if not isinstance(items, list):
        return []
    found: list[tuple[str, str, str, int]] = []
    for entry in items:
        if not isinstance(entry, dict) or "rule" not in entry or not isinstance(entry["rule"], dict):
            continue
        rule = entry["rule"]
        comment = str(rule.get("comment") or "")
        if not comment.startswith(_AUDIT_COMMENT_PREFIX):
            continue
        table = str(rule.get("table") or default_table or "egress")
        chain = str(rule.get("chain") or "outbound")
        packets = 0
        exprs = rule.get("expr")
        if isinstance(exprs, list):
            for expr in exprs:
                if isinstance(expr, dict) and isinstance(expr.get("counter"), dict):
                    raw_pkts = expr["counter"].get("packets", 0)
                    if type(raw_pkts) is int and raw_pkts >= 0:
                        packets += raw_pkts
        found.append((table, chain, comment, packets))
    return found


class NetnsEgressHandle:
    """已下发内核的 L2 netns+veth+nftables 隔离句柄，支持逐步骤清理追踪与审计刷新。"""

    def __init__(
        self,
        plan: NetnsEgressPlan,
        *,
        ip_path: str,
        nft_path: str,
        runner: NetnsCommandRunner,
        timeout_seconds: float,
        subnet_lease: NetnsSubnetLease | None = None,
        on_close: Callable[[NetnsEgressHandle], None] | None = None,
        counter_source: NetnsCounterSource | None = None,
    ) -> None:
        self.plan = plan
        self.topology = plan.topology
        self._ip_path = ip_path
        self._nft_path = nft_path
        self._runner = runner
        self._timeout = timeout_seconds
        self._subnet_lease = subnet_lease
        self._on_close = on_close
        self._counter_source = counter_source
        self._lock = threading.Lock()
        self._torn_down = False
        self._report: NetnsTeardownReport | None = None
        self.netns_created = False
        self.veth_created = False
        self.host_nft_loaded = False
        self.ns_nft_loaded = False
        self._host_nft_cleaned = False
        self._veth_cleaned = False
        self._netns_cleaned = False
        self._lease_released = subnet_lease is None
        self._teardown_attempted = False
        self._last_packet_counts: dict[tuple[str, str, str], int] = {}
        self._pending_audit: list[_PendingAuditEvent] = []
        spool_suffix = plan.topology.netns_name if plan.topology is not None else secrets.token_hex(4)
        self._spool_path: Path | None = (
            Path(plan.host_root) / "data" / "egress-audit" / f"netns-pending-{spool_suffix}.jsonl"
            if plan.host_root
            else None
        )
        self._finalizer = weakref.finalize(self, self._finalize_cleanup)

    def _finalize_cleanup(self) -> None:
        self.teardown()

    @property
    def torn_down(self) -> bool:
        return self._torn_down

    def command_prefix(self) -> list[str]:
        if self.topology is None:
            raise NetnsEgressError("NETNS_PLAN_MISSING_TOPOLOGY")
        return [self._ip_path, "netns", "exec", self.topology.netns_name]

    def _query_nft_json_documents(self) -> list[Mapping[str, object]]:
        if self._counter_source is not None:
            raw = self._counter_source(self)
            items = [raw] if isinstance(raw, (str, Mapping)) else list(raw)
            docs: list[Mapping[str, object]] = []
            for item in items:
                if isinstance(item, str) and item.strip():
                    parsed = json.loads(item)
                    if isinstance(parsed, Mapping):
                        docs.append(parsed)
                elif isinstance(item, Mapping):
                    docs.append(item)
            return docs

        topo = self.topology
        if topo is None:
            return []
        docs = []
        queries: list[list[str]] = []
        if self.host_nft_loaded and not self._host_nft_cleaned:
            queries.append([self._nft_path, "-j", "list", "table", "inet", topo.host_table_name])
        if self.ns_nft_loaded and self.netns_created and not self._netns_cleaned:
            queries.append([self._ip_path, "netns", "exec", topo.netns_name, self._nft_path, "-j", "list", "table", "inet", topo.table_name])
        for argv in queries:
            try:
                proc = self._runner(argv, timeout=self._timeout)
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0 and proc.stdout:
                try:
                    parsed = json.loads(proc.stdout)
                except ValueError:
                    continue
                if isinstance(parsed, Mapping):
                    docs.append(parsed)
        return docs

    def _kernel_cleaned_locked(self) -> bool:
        return (
            (not self.host_nft_loaded or self._host_nft_cleaned)
            and (not self.veth_created or self._veth_cleaned)
            and (not self.netns_created or self._netns_cleaned)
        )

    def _sync_audit_spool_locked(self) -> None:
        spool_path = self._spool_path
        if spool_path is None:
            return
        max_spool_records = 256
        try:
            if not self._pending_audit:
                if spool_path.exists():
                    spool_path.unlink()
                return
            spool_path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                json.dumps(event.to_record(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                for event in self._pending_audit[:max_spool_records]
            ]
            fd, tmp_name = tempfile.mkstemp(prefix=".netns-audit-spool-", dir=str(spool_path.parent))
            try:
                os.chmod(tmp_name, 0o600)
                os.write(fd, ("\n".join(lines) + "\n").encode("utf-8"))
                os.close(fd)
                fd = -1
                os.replace(tmp_name, spool_path)
            finally:
                if fd >= 0:
                    os.close(fd)
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        except OSError:
            return

    def _flush_netns_audit_locked(
        self,
        *,
        counter_source: NetnsCounterSource | None = None,
        max_events: int | None = None,
    ) -> dict[str, int]:
        if not self.plan.host_root or not self.plan.owner_id:
            return {"emitted": 0, "dropped": 0, "errors": 0, "pending": len(self._pending_audit)}
        policy_mode = self.plan.mode if self.plan.mode in ("open", "public_only", "allowlist") else "allowlist"
        cap = self.plan.config.audit_flush_max_events if max_events is None else max(1, int(max_events))
        spool_cap = 256
        prev_source = self._counter_source
        if counter_source is not None:
            self._counter_source = counter_source
        try:
            docs = self._query_nft_json_documents()
        finally:
            self._counter_source = prev_source

        deltas: list[tuple[tuple[str, str, str], int, int, str, str, str]] = []
        for doc in docs:
            for table, chain, comment, packets in _extract_nft_rule_counters(doc):
                key = (table, chain, comment)
                previous = self._last_packet_counts.get(key, 0)
                delta = packets - previous
                if delta <= 0:
                    continue
                parsed = _parse_audit_comment(comment)
                if parsed is None:
                    continue
                decision, code, rule_label = parsed
                deltas.append((key, previous, packets, decision, code, rule_label))

        netns_name = self.topology.netns_name if self.topology is not None else ""
        dropped = 0
        admitted = 0
        for key, previous, packets, decision, code, rule_label in deltas:
            if admitted >= cap or len(self._pending_audit) >= spool_cap:
                dropped += 1
                continue
            table, chain, comment = key
            direction = "inbound" if chain == "inbound" else ("forward" if chain == "forward" else "outbound")
            host, port = _extract_host_port_from_rule(rule_label)
            op_seed = (
                f"{self.plan.owner_id}|{netns_name}|{self.plan.attempt_id}|"
                f"{table}|{chain}|{comment}|{previous}|{packets}"
            )
            op_id = uuid.uuid5(_NETNS_AUDIT_OP_NAMESPACE, op_seed).hex
            self._pending_audit.append(
                _PendingAuditEvent(
                    operation_id=op_id,
                    owner_id=self.plan.owner_id,
                    decision=decision,
                    code=code,
                    policy_mode=policy_mode,
                    host=host,
                    port=port,
                    attempt_id=self.plan.attempt_id,
                    policy_sha256=self.plan.policy_sha256,
                    packets=packets - previous,
                    direction=direction,
                )
            )
            self._last_packet_counts[key] = packets
            admitted += 1

        if not self._pending_audit:
            self._sync_audit_spool_locked()
            return {"emitted": 0, "dropped": dropped, "errors": 0, "pending": 0}

        from .egress_audit import EgressAuditStore, EgressAuditUnavailable

        store = EgressAuditStore(Path(self.plan.host_root))
        emitted = 0
        errors = 0
        remaining: list[_PendingAuditEvent] = []
        for event in self._pending_audit:
            try:
                store.append_broker_decision(
                    owner_id=event.owner_id,
                    decision=event.decision,
                    code=event.code,
                    policy_mode=event.policy_mode,
                    host=event.host,
                    port=event.port,
                    protocol="netns",
                    attempt_id=event.attempt_id,
                    policy_sha256=event.policy_sha256,
                    packets=event.packets,
                    direction=event.direction,
                    operation_id=event.operation_id,
                )
                emitted += 1
            except (EgressAuditUnavailable, ValueError):
                errors += 1
                remaining.append(event)
        self._pending_audit = remaining
        self._sync_audit_spool_locked()
        if dropped:
            _LOGGER.warning("netns_audit_flush_capped owner=%s emitted=%d dropped=%d", self.plan.owner_id, emitted, dropped)
        return {"emitted": emitted, "dropped": dropped, "errors": errors, "pending": len(self._pending_audit)}

    def flush_netns_audit(
        self,
        *,
        counter_source: NetnsCounterSource | None = None,
        max_events: int | None = None,
    ) -> dict[str, int]:
        """增量读取 nftables 规则数据包计数并写入 EgressAuditStore（支持故障冻结重放）。"""
        finalize_cb: Callable[[NetnsEgressHandle], None] | None = None
        with self._lock:
            stats = self._flush_netns_audit_locked(counter_source=counter_source, max_events=max_events)
            if (
                self._teardown_attempted
                and not self._torn_down
                and self._kernel_cleaned_locked()
                and self._lease_released
                and not self._pending_audit
                and stats["errors"] == 0
            ):
                self._torn_down = True
                self._finalizer.detach()
                if self.topology is not None:
                    self._report = NetnsTeardownReport(
                        ok=True,
                        netns_name=self.topology.netns_name,
                        veth_host=self.topology.veth_host,
                        steps=("flush_netns_audit",),
                        errors=(),
                        audit_flushed=stats["emitted"],
                        audit_dropped=stats["dropped"],
                        audit_errors=0,
                        audit_pending=0,
                    )
                finalize_cb = self._on_close
        if finalize_cb is not None:
            finalize_cb(self)
        return stats

    def teardown(self) -> NetnsTeardownReport:
        finalize_cb: Callable[[NetnsEgressHandle], None] | None = None
        with self._lock:
            if self._torn_down and self._report is not None:
                return self._report
            self._teardown_attempted = True
            topo = self.topology
            if topo is None:
                steps_no_topo: list[str] = []
                errors_no_topo: list[str] = []
                if not self._lease_released and self._subnet_lease is not None:
                    steps_no_topo.append("release_subnet_lease")
                    try:
                        self._subnet_lease.release()
                        self._lease_released = True
                    except OSError as exc:
                        errors_no_topo.append(f"release_subnet_lease:{type(exc).__name__}:{exc}")
                all_cleaned = self._lease_released
                self._report = NetnsTeardownReport(
                    ok=all_cleaned,
                    netns_name="",
                    veth_host="",
                    steps=tuple(steps_no_topo),
                    errors=tuple(errors_no_topo),
                )
                if not all_cleaned:
                    return self._report
                self._torn_down = True
                self._finalizer.detach()
                finalize_cb = self._on_close
            else:
                audit_stats = {"emitted": 0, "dropped": 0, "errors": 0, "pending": len(self._pending_audit)}
                if (
                    (self.host_nft_loaded and not self._host_nft_cleaned)
                    or (self.ns_nft_loaded and not self._netns_cleaned)
                    or self._pending_audit
                ):
                    try:
                        audit_stats = self._flush_netns_audit_locked()
                    except Exception:  # noqa: BLE001 - 审计异常不阻断内核资源与租约回收
                        audit_stats["errors"] += 1
                        audit_stats["pending"] = len(self._pending_audit)

                steps: list[str] = []
                errors: list[str] = []

                if self.host_nft_loaded and not self._host_nft_cleaned:
                    steps.append("delete_host_nft")
                    ok, err = self._run_cleanup_step(
                        "delete_host_nft",
                        [self._nft_path, "delete", "table", "inet", topo.host_table_name],
                    )
                    if ok:
                        self._host_nft_cleaned = True
                    else:
                        errors.append(err)

                if self.veth_created and not self._veth_cleaned:
                    steps.append("delete_veth_host")
                    ok, err = self._run_cleanup_step(
                        "delete_veth_host",
                        [self._ip_path, "link", "del", topo.veth_host],
                    )
                    if ok:
                        self._veth_cleaned = True
                    else:
                        errors.append(err)

                if self.netns_created and not self._netns_cleaned:
                    steps.append("delete_netns")
                    ok, err = self._run_cleanup_step(
                        "delete_netns",
                        [self._ip_path, "netns", "del", topo.netns_name],
                    )
                    if ok:
                        self._netns_cleaned = True
                    else:
                        errors.append(err)

                kernel_cleaned = self._kernel_cleaned_locked()
                if kernel_cleaned and not self._lease_released and self._subnet_lease is not None:
                    steps.append("release_subnet_lease")
                    try:
                        self._subnet_lease.release()
                        self._lease_released = True
                    except OSError as exc:
                        errors.append(f"release_subnet_lease:{type(exc).__name__}:{exc}")

                audit_pending = len(self._pending_audit)
                audit_errors = int(audit_stats.get("errors", 0))
                if audit_pending > 0 or audit_errors > 0:
                    errors.append(f"flush_netns_audit:pending={audit_pending}:errors={audit_errors}")

                all_cleaned = kernel_cleaned and self._lease_released and audit_pending == 0 and audit_errors == 0
                self._report = NetnsTeardownReport(
                    ok=all_cleaned,
                    netns_name=topo.netns_name,
                    veth_host=topo.veth_host,
                    steps=tuple(steps),
                    errors=tuple(errors),
                    audit_flushed=int(audit_stats.get("emitted", 0)),
                    audit_dropped=int(audit_stats.get("dropped", 0)),
                    audit_errors=audit_errors,
                    audit_pending=audit_pending,
                )
                if not all_cleaned:
                    return self._report

                self._torn_down = True
                self._finalizer.detach()
                finalize_cb = self._on_close
        if finalize_cb is not None:
            finalize_cb(self)
        return self._report

    def _run_cleanup_step(self, label: str, argv: list[str]) -> tuple[bool, str]:
        try:
            proc = self._runner(argv, timeout=self._timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{label}:{type(exc).__name__}"
        if proc.returncode == 0 or _is_already_absent_error(proc.stderr or ""):
            return True, ""
        stderr = (proc.stderr or "").strip()[:200]
        return False, f"{label}:rc={proc.returncode}:{stderr}"

    def __enter__(self) -> NetnsEgressHandle:
        return self

    def __exit__(
        self,
        _exc_type: object = None,
        _exc_val: object = None,
        _exc_tb: object = None,
    ) -> None:
        self.teardown()


class NetnsEgressManager:
    """协调 L2 netns+veth+nftables 就绪校验、下发、失败回滚与待清理句柄重试。"""

    def __init__(
        self,
        *,
        config: NetnsEgressConfig | None = None,
        runner: NetnsCommandRunner | None = None,
        readiness_probe: Callable[[], NetnsEgressReadiness] | None = None,
        host_addrs_probe: NetnsHostAddrsProbe | None = None,
        counter_source: NetnsCounterSource | None = None,
    ) -> None:
        self.config = config or NetnsEgressConfig.from_environment()
        self._runner = runner or _default_runner
        self._readiness_probe = readiness_probe or (lambda: probe_netns_egress_readiness(
            runner=self._runner, config=self.config,
        ))
        self._host_addrs_probe = host_addrs_probe
        self._counter_source = counter_source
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
        cfg = plan.config or self.config
        if plan.config is not None and not plan.config.lease_dir and self.config.lease_dir:
            cfg = replace(plan.config, lease_dir=self.config.lease_dir)
        lease = acquire_netns_subnet_lease(
            config=cfg,
            host_root=plan.host_root or None,
            requested_topology=plan.topology if plan.explicit_topology else None,
            host_addrs_probe=self._host_addrs_probe,
            ip_path=ready.ip_path,
        )
        effective_plan = plan if plan.explicit_topology else _with_rendered_policies(
            NetnsEgressPlan(
                network_access=plan.network_access,
                mode=plan.mode,
                code=plan.code,
                owner_id=plan.owner_id,
                topology=lease.topology,
                gateway_ports=plan.gateway_ports,
                denied_ports=plan.denied_ports,
                allow_rules=plan.allow_rules,
                deny_rules=plan.deny_rules,
                unresolved_allow_rules=plan.unresolved_allow_rules,
                unresolved_deny_rules=plan.unresolved_deny_rules,
                config=cfg,
                host_root=plan.host_root,
                attempt_id=plan.attempt_id,
                policy_sha256=plan.policy_sha256,
                explicit_topology=True,
            )
        )
        topo = effective_plan.topology
        if topo is None:
            lease.release()
            raise NetnsEgressError("NETNS_PLAN_MISSING_TOPOLOGY", "缺少 netns 拓扑规划")

        handle = NetnsEgressHandle(
            effective_plan,
            ip_path=ready.ip_path,
            nft_path=ready.nft_path,
            runner=self._runner,
            timeout_seconds=cfg.command_timeout_seconds,
            subnet_lease=lease,
            on_close=self._unregister_handle,
            counter_source=self._counter_source,
        )
        with self._lock:
            self._handles.add(handle)
        try:
            self._run_checked([ready.ip_path, "netns", "add", topo.netns_name], step="netns_add")
            handle.netns_created = True
            self._run_checked(
                [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "link", "set", "lo", "up"],
                step="netns_lo_up",
            )
            if effective_plan.network_access:
                self._run_checked(
                    [ready.ip_path, "link", "add", topo.veth_host, "type", "veth", "peer", "name", topo.veth_ns],
                    step="veth_add",
                )
                handle.veth_created = True
                self._run_checked(
                    [ready.ip_path, "link", "set", topo.veth_ns, "netns", topo.netns_name],
                    step="veth_move",
                )
                self._run_checked(
                    [ready.ip_path, "addr", "add", f"{topo.host_ipv4}/{topo.ipv4_prefixlen}", "dev", topo.veth_host],
                    step="host_veth_addr4",
                )
                if topo.host_ipv6:
                    self._run_checked(
                        [ready.ip_path, "-6", "addr", "add", f"{topo.host_ipv6}/{topo.ipv6_prefixlen}", "dev", topo.veth_host],
                        step="host_veth_addr6",
                    )
                self._run_checked([ready.ip_path, "link", "set", topo.veth_host, "up"], step="host_veth_up")
                self._run_checked(
                    [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "addr", "add",
                     f"{topo.ns_ipv4}/{topo.ipv4_prefixlen}", "dev", topo.veth_ns],
                    step="ns_veth_addr4",
                )
                if topo.ns_ipv6:
                    self._run_checked(
                        [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "-6", "addr", "add",
                         f"{topo.ns_ipv6}/{topo.ipv6_prefixlen}", "dev", topo.veth_ns],
                        step="ns_veth_addr6",
                    )
                self._run_checked(
                    [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "link", "set", topo.veth_ns, "up"],
                    step="ns_veth_up",
                )
                self._run_checked(
                    [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "route", "add",
                     "default", "via", topo.host_ipv4, "dev", topo.veth_ns],
                    step="ns_route_default4",
                )
                if topo.host_ipv6 and topo.ns_ipv6:
                    self._run_checked(
                        [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "-6", "route", "add",
                         "default", "via", topo.host_ipv6, "dev", topo.veth_ns],
                        step="ns_route_default6",
                    )
            self._run_checked(
                [ready.ip_path, "netns", "exec", topo.netns_name, ready.nft_path, "-f", "-"],
                input_text=effective_plan.netns_nftables_policy,
                step="ns_nft_load",
            )
            handle.ns_nft_loaded = True
            if effective_plan.network_access:
                self._run_checked(
                    [ready.nft_path, "-f", "-"],
                    input_text=effective_plan.host_nftables_policy,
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

    def flush_pending_audit(self) -> dict[str, int]:
        """重试所有待清理或运行中句柄的冻结审计批次，并在收口条件满足时完成注销。"""
        with self._lock:
            handles = list(self._handles)
        totals = {"emitted": 0, "dropped": 0, "errors": 0, "pending": 0}
        for handle in handles:
            stats = handle.flush_netns_audit()
            totals["emitted"] += int(stats.get("emitted", 0))
            totals["dropped"] += int(stats.get("dropped", 0))
            totals["errors"] += int(stats.get("errors", 0))
            totals["pending"] += int(stats.get("pending", 0))
        return totals


_DEFAULT_NETNS_LOCK = threading.Lock()
_DEFAULT_NETNS_MANAGER: NetnsEgressManager | None = None


def default_netns_manager() -> NetnsEgressManager:
    global _DEFAULT_NETNS_MANAGER
    with _DEFAULT_NETNS_LOCK:
        if _DEFAULT_NETNS_MANAGER is None:
            _DEFAULT_NETNS_MANAGER = NetnsEgressManager()
        return _DEFAULT_NETNS_MANAGER


def netns_status() -> dict[str, object]:
    """返回 L2 netns/veth/nftables 后端配置、宿主就绪度与待清理句柄状态。"""
    mgr = _DEFAULT_NETNS_MANAGER
    active = mgr.active_count() if mgr is not None else 0
    handles = {"active_handles": active, "pending_teardown": active}
    try:
        cfg = NetnsEgressConfig.from_environment()
    except NetnsEgressConfigError as exc:
        return {
            "ready": False,
            "code": "NETNS_CONFIG_INVALID",
            "field": exc.field,
            "next_action": f"请修正或移除宿主出站配置中无效的 {exc.field} 设置，再查询状态。",
            **handles,
        }
    ready = probe_netns_egress_readiness(config=cfg)
    return {
        "ready": ready.ready,
        "code": ready.code,
        "table_name": cfg.table_name,
        "veth_ipv4_pool": cfg.veth_ipv4_pool,
        **handles,
    }


__all__ = [
    "NetnsCommandRunner",
    "NetnsCounterSource",
    "NetnsEgressConfig",
    "NetnsEgressError",
    "NetnsEgressHandle",
    "NetnsEgressManager",
    "NetnsEgressPlan",
    "NetnsEgressReadiness",
    "NetnsHostAddrsProbe",
    "NetnsSubnetLease",
    "NetnsTeardownReport",
    "NetnsTopology",
    "acquire_netns_subnet_lease",
    "allocate_netns_topology",
    "default_netns_manager",
    "netns_status",
    "plan_netns_egress",
    "plan_owner_netns_egress",
    "probe_netns_egress_readiness",
    "render_host_nftables_policy",
    "render_netns_nftables_policy",
]
