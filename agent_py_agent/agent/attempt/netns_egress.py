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
import stat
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

from ..common.json_io import write_private_text_file_atomic_unlocked
from ..common.nofollow_fs import ensure_private_dir, read_bytes_beneath, split_existing_anchor
from ..contracts.gates.network_safety import (
    DEFAULT_PROTECTED_GATEWAY_PORT,
    PERMANENT_BLOCKED_NETWORKS,
    PERMANENT_LOOPBACK_NETWORKS,
    EgressRule,
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    NetworkResolver,
    cap_network_egress,
    is_always_blocked_hostname,
    is_always_blocked_ip,
    is_loopback_or_unspecified_ip,
    parsed_egress_rules,
    parsed_private_egress_grants,
)
from ..io.bounded_directory import DirectoryCursor
from ..settings import default_config_int
from ..settings.netns_egress_config import NetnsEgressConfig, NetnsEgressConfigError
from ..settings.netns_egress_config import netns_identifier as _IDENT_RE
from . import netns_recovery
from .egress_audit import EgressAuditStore, EgressAuditUnavailable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

_LOGGER = logging.getLogger("agent_py_agent.egress.netns")

# Linux IFNAMSIZ（16 字节含结尾 NUL）决定网络接口名最长 15 个 ASCII 字符。
_IFNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,15}$")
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
        # 宿主表跨网络命名空间共享，截短前缀时保留区分同名表的 veth 身份。
        prefix_length = 32 - len(self.veth_host) - 1
        host_tbl = self.host_table_name or f"{self.table_name[:prefix_length]}_{self.veth_host}"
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
    try:
        anchor, parts = split_existing_anchor(state_path.parent)
        content = read_bytes_beneath(anchor, (*parts, state_path.name))
        if content is None:
            return {}
        raw = json.loads(content)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise NetnsEgressError("NETNS_SUBNET_LEASE_UNAVAILABLE", f"read:{type(exc).__name__}") from exc
    if not isinstance(raw, dict) or any(not _valid_lease_entry(v) for v in raw.values()):
        raise NetnsEgressError("NETNS_SUBNET_LEASE_UNAVAILABLE", "invalid_record")
    return raw


def _valid_lease_entry(entry: object) -> bool:
    if not isinstance(entry, dict) or type(entry.get("pid")) is not int or entry["pid"] <= 0:
        return False
    if not all(isinstance(entry.get(key), str) and entry[key] for key in ("netns_name", "veth_host", "host_ipv4")):
        return False
    try:
        ipaddress.IPv4Interface(f'{entry["host_ipv4"]}/{entry.get("ipv4_prefixlen", 30)}')
        if host_ipv6 := entry.get("host_ipv6"):
            ipaddress.IPv6Interface(f'{host_ipv6}/{entry.get("ipv6_prefixlen", 126)}')
    except (TypeError, ValueError):
        return False
    return True


def _write_leases_file(state_path: Path, leases: Mapping[str, Mapping[str, object]]) -> None:
    payload = json.dumps(leases, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    try:
        write_private_text_file_atomic_unlocked(state_path, payload, preserve_bytes=True)
    except OSError as exc:
        raise NetnsEgressError("NETNS_SUBNET_LEASE_UNAVAILABLE", f"write:{type(exc).__name__}") from exc


class NetnsSubnetLease:
    """跨进程 fcntl.flock 保护的 /30（与可选 /126）子网租约。"""

    def __init__(self, *, slot_key: str, slot_index: int, lease_dir: Path, topology: NetnsTopology,
                 reservation_id: str = "") -> None:
        self.slot_key = slot_key
        self.slot_index = slot_index
        self.lease_dir = lease_dir
        self.topology = topology
        self.reservation_id = reservation_id
        self._released = False
        self._release_started = False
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
                if entry is not None:
                    if (
                        entry.get("netns_name") != self.topology.netns_name
                        or entry.get("veth_host") != self.topology.veth_host
                        or entry.get("host_ipv4") != self.topology.host_ipv4
                        or entry.get("reservation_id", "") != self.reservation_id
                    ):
                        raise NetnsEgressError("NETNS_SUBNET_LEASE_UNAVAILABLE", "reservation_changed")
                    del leases[self.slot_key]
                    self._release_started = True
                    _write_leases_file(state_path, leases)
                elif self._release_started:
                    # replace 可能已发生。再同步当前前像才能确认先前未确认的发布。
                    _write_leases_file(state_path, leases)
                else:
                    raise NetnsEgressError("NETNS_SUBNET_LEASE_UNAVAILABLE", "reservation_missing")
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
            if not alive and veth_name not in active_ifaces and not netns_recovery.has_netns_cleanup_intent(lease_dir, key):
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
            chosen_key = f"explicit:{requested_topology.netns_name}:{requested_topology.veth_host}"
            if (
                _overlaps_leases(requested_topology) or _overlaps_live(requested_topology)
                or netns_recovery.has_netns_cleanup_intent(lease_dir, chosen_key)
            ):
                raise NetnsEgressError(
                    "NETNS_SUBNET_POOL_EXHAUSTED",
                    f"显式拓扑 {requested_topology.host_ipv4}/{requested_topology.ipv4_prefixlen} 已被占用",
                )
            chosen_slot = 0
            chosen_topo = requested_topology
        else:
            for slot in range(1, max_slots + 1):
                slot_key = str(slot)
                if slot_key in leases or netns_recovery.has_netns_cleanup_intent(lease_dir, slot_key):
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

        reservation_id = uuid.uuid4().hex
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
            "reservation_id": reservation_id,
        }
        _write_leases_file(state_path, leases)
        return NetnsSubnetLease(
            slot_key=chosen_key,
            slot_index=chosen_slot,
            lease_dir=lease_dir,
            topology=chosen_topo,
            reservation_id=reservation_id,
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


def _normalize_netns_ips(values: Iterable[object]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, Mapping)):
        return ()
    deduped: dict[str, None] = {}
    try:
        for raw in values:
            addr = ipaddress.ip_address(str(raw).split("%", 1)[0])
            mapped = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) else None
            deduped[str(mapped or addr)] = None
    except (TypeError, ValueError):
        return ()
    return tuple(deduped)


# hosts 仅提供有限候选名称，地址仍由宿主解析器确认。读入量受单个系统文本文件上限约束。
_NETNS_HOSTS_MAX_BYTES = 1 << 20


def _host_inventory() -> Iterable[str]:
    try:
        raw = read_bytes_beneath(Path("/etc").resolve(), ("hosts",), max_bytes=_NETNS_HOSTS_MAX_BYTES)
        text = raw.decode("utf-8") if raw is not None else ""
    except (OSError, ValueError):
        return ()
    return (
        name.lower().rstrip(".")
        for line in text.splitlines()
        for name in line.partition("#")[0].split()[1:]
    )


def _resolve_netns_names(
    rules: tuple[EgressRule, ...],
    supplied: Mapping[str, Iterable[str]],
    resolver: NetworkResolver | None,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    known = {key.lower().rstrip("."): values for key, values in supplied.items() if isinstance(key, str)}
    exact = {rule.host for rule in rules if rule.host}
    suffixes = {rule.suffix for rule in rules if rule.suffix}
    suffix_ips: dict[str, dict[str, None]] = {suffix: {} for suffix in suffixes}
    names = dict.fromkeys(sorted(exact))
    if suffixes:
        names.update(dict.fromkeys(known))
        if resolver is not None:
            names.update(dict.fromkeys(_host_inventory()))
    resolved: dict[str, tuple[str, ...]] = {}
    for host in names:
        if is_always_blocked_hostname(host):
            continue
        suffix_hits = [host[index + 1:] for index, char in enumerate(host)
                       if char == "." and host[index + 1:] in suffixes]
        if host not in exact and not suffix_hits:
            continue
        if resolver is None:
            values = known.get(host)
        else:
            try:
                values = resolver(host)
            except Exception:
                values = None
        ips = _normalize_netns_ips(values) if values is not None else ()
        resolved[host] = ips
        for suffix in suffix_hits:
            if ips and not any(is_always_blocked_ip(ip) or is_loopback_or_unspecified_ip(ip) for ip in ips):
                suffix_ips[suffix].update(dict.fromkeys(ips))
    return resolved, {suffix: tuple(ips) for suffix, ips in suffix_ips.items()}


def _compile_rules(
    rules: tuple[EgressRule, ...],
    *,
    is_allow: bool,
    resolved_ips_by_host: Mapping[str, tuple[str, ...]],
    resolved_ips_by_suffix: Mapping[str, tuple[str, ...]],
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
        # 有限快照能证明已知后缀成员的允许规则，无法证明通配拒绝覆盖了全部成员。
        if rule.suffix:
            ips = resolved_ips_by_suffix.get(rule.suffix, ()) if is_allow else ()
        else:
            ips = resolved_ips_by_host.get(rule.host, ())
        if not ips or (is_allow and any(is_always_blocked_ip(ip) or is_loopback_or_unspecified_ip(ip) for ip in ips)):
            unresolved.append(rule.text)
            continue
        for ip in ips:
            if is_allow and rule.port in gateway_ports:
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
    private_grants: Iterable[str] = (),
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

    if policy.mode == "public_only":
        allow_parsed = (*allow_parsed, *parsed_private_egress_grants(private_grants))
    resolved_map, suffix_map = _resolve_netns_names(
        (*allow_parsed, *(rule for rule in deny_parsed if rule.host)), resolved_ips_by_host or {}, resolver,
    )
    compiled_deny, unresolved_deny = _compile_rules(
        deny_parsed,
        is_allow=False,
        resolved_ips_by_host=resolved_map,
        resolved_ips_by_suffix=suffix_map,
        gateway_ports=ports,
    )
    compiled_allow, unresolved_allow = _compile_rules(
        allow_parsed,
        is_allow=True,
        resolved_ips_by_host=resolved_map,
        resolved_ips_by_suffix=suffix_map,
        gateway_ports=ports,
    )

    if unresolved_deny or (policy.mode == "allowlist" and not compiled_allow and unresolved_allow):
        return _with_rendered_policies(NetnsEgressPlan(
            network_access=False,
            mode=policy.mode,
            code="EGRESS_UNRESOLVED_DENY_RULE" if unresolved_deny else "EGRESS_DNS_FAILED",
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
    ceiling: NetworkEgressPolicy | None = None,
    resolved_ips_by_host: Mapping[str, Iterable[str]] | None = None,
    resolver: NetworkResolver | None = None,
    private_grants: Iterable[str] = (),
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
        cap_network_egress(policy, ceiling),
        network_enabled=True,
        owner_id=owner_id,
        resolved_ips_by_host=resolved_ips_by_host,
        resolver=resolver,
        private_grants=private_grants,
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
class _AuditCounter:
    table: str
    chain: str
    comment: str
    identity: str
    packets: int
    transport_protocol: str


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
    if match := re.fullmatch(r"([0-9a-fA-F:]+)/[0-9]+:([0-9]+)", rule_label):
        return match[1], int(match[2])
    if rule_label.count(":") == 1:
        addr_part, port_part = rule_label.split(":", 1)
        host_only = addr_part.split("/", 1)[0]
        return (host_only, int(port_part)) if port_part.isdigit() else (host_only, 0)
    return rule_label.split("/", 1)[0], 0


def _transport_protocol(exprs: list) -> str:
    for expr in exprs:
        if not isinstance(expr, dict):
            continue
        match = expr.get("match")
        if not isinstance(match, dict):
            continue
        left = match.get("left")
        if not isinstance(left, dict):
            continue
        payload = left.get("payload")
        meta = left.get("meta")
        if isinstance(payload, dict) and payload.get("protocol") in ("tcp", "udp"):
            return payload["protocol"]
        if isinstance(meta, dict) and meta.get("key") == "l4proto" and match.get("right") in ("tcp", "udp"):
            return match["right"]
    return ""


def nft_audit_rule_counts(plan: NetnsEgressPlan) -> dict[str, int]:
    topology = plan.topology
    if topology is None:
        return {}
    marker = f'comment "{_AUDIT_COMMENT_PREFIX}'
    return {
        topology.table_name: plan.netns_nftables_policy.count(marker),
        topology.host_table_name: plan.host_nftables_policy.count(marker),
    }


def _has_nft_generation(doc: Mapping[str, object], table: str, generation: str) -> bool:
    items = doc.get("nftables")
    return isinstance(items, list) and any(
        isinstance(item, dict) and isinstance(counter := item.get("counter"), dict)
        and counter.get("family") == "inet" and counter.get("table") == table
        and counter.get("name") == f"myagent_{generation}"
        for item in items
    )


def _extract_nft_rule_counters(doc: Mapping[str, object], *, expected_table: str = "") -> list[_AuditCounter]:
    items = doc.get("nftables")
    if not isinstance(items, list):
        raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", "invalid_document")
    if expected_table and not any(
        isinstance(entry, dict) and isinstance(entry.get("table"), dict)
        and entry["table"].get("name") == expected_table for entry in items
    ):
        raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{expected_table}:table_missing")
    found: list[_AuditCounter] = []
    for ordinal, entry in enumerate(items):
        if not isinstance(entry, dict) or not isinstance(rule := entry.get("rule"), dict):
            continue
        comment = str(rule.get("comment") or "")
        if not comment.startswith(_AUDIT_COMMENT_PREFIX):
            continue
        table = str(rule.get("table") or "")
        chain = str(rule.get("chain") or "")
        handle = rule.get("handle")
        exprs = rule.get("expr")
        if (
            not table or not chain or not isinstance(exprs, list)
            or expected_table and (table != expected_table or type(handle) is not int)
            or _parse_audit_comment(comment) is None
        ):
            raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{expected_table}:invalid_rule")
        counters = [expr["counter"] for expr in exprs if isinstance(expr, dict) and "counter" in expr]
        if len(counters) != 1 or not isinstance(counters[0], dict):
            raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:counter_missing")
        packets = counters[0].get("packets")
        if type(packets) is not int or packets < 0:
            raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:invalid_counter")
        protocol = _transport_protocol(exprs)
        # 真实表保留内核句柄。无句柄的注入来源沿固定规则顺序区分位置。
        identity = hashlib.sha256(json.dumps(
            (table, chain, handle if type(handle) is int else str(ordinal), protocol, comment),
            separators=(",", ":"),
        ).encode()).hexdigest()
        found.append(_AuditCounter(table, chain, comment, identity, packets, protocol))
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
        on_pending: Callable[[NetnsEgressHandle], None] | None = None,
        restore_audit: bool = False,
        audit_reservation_id: str = "",
        terminal_probe: Callable[[], bool] | None = None,
    ) -> None:
        self.plan = plan
        self.topology = plan.topology
        self._ip_path = ip_path
        self._nft_path = nft_path
        self._runner = runner
        self._timeout = timeout_seconds
        self._subnet_lease = subnet_lease
        self._on_close = on_close
        self._on_pending = on_pending
        self._terminal_probe = terminal_probe
        self._provision_confirmation_required = False
        self._publish_final_audit: Callable[[], None] | None = None
        self._counter_source = counter_source
        self._expected_audit_counts = nft_audit_rule_counts(plan) if runner is _default_runner else {}
        self._native_generation: str | None = None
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
        self._last_packet_counts: dict[str, int] = {}
        self._pending_audit: list = []
        self._audit_restored = not restore_audit
        self._audit_complete = False
        self._audit_retired = False
        self._audit_error = ""
        self._counters_reset = False
        reservation = audit_reservation_id or (subnet_lease.reservation_id if subnet_lease else "")
        spool_suffix = plan.topology.netns_name if plan.topology is not None else secrets.token_hex(4)
        self._audit_generation = hashlib.sha256(json.dumps(
            (plan.owner_id, plan.attempt_id, spool_suffix, reservation),
            separators=(",", ":"),
        ).encode()).hexdigest()
        self._spool_path: Path | None = (
            Path(plan.host_root) / "data" / "egress-audit" / f"netns-pending-{spool_suffix}-{reservation or self._audit_generation}.jsonl"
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

    def _query_nft_json_documents(self, source: NetnsCounterSource | None) -> list[_AuditCounter]:
        if source is not None:
            raw = source(self)
            items = [raw] if isinstance(raw, (str, Mapping)) else list(raw)
            if not items:
                raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", "empty_source")
            counters = []
            for item in items:
                parsed = json.loads(item) if isinstance(item, str) else item
                if not isinstance(parsed, Mapping):
                    raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", "invalid_document")
                counters.extend(_extract_nft_rule_counters(parsed))
            return counters

        topo = self.topology
        if topo is None:
            return []
        queries: list[tuple[str, list[str]]] = []
        if self.host_nft_loaded and not self._host_nft_cleaned:
            queries.append((topo.host_table_name, [self._nft_path, "-a", "-j", "list", "table", "inet", topo.host_table_name]))
        if self.ns_nft_loaded and self.netns_created and not self._netns_cleaned:
            queries.append((topo.table_name, [*self.command_prefix(), self._nft_path, "-a", "-j",
                                              "list", "table", "inet", topo.table_name]))
        counters = []
        for table, argv in queries:
            try:
                proc = self._runner(argv, timeout=self._timeout)
                if proc.returncode != 0 or not proc.stdout:
                    raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:rc={proc.returncode}")
                parsed = json.loads(proc.stdout)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:{type(exc).__name__}") from exc
            if not isinstance(parsed, Mapping):
                raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:invalid_document")
            if self._native_generation is not None and not _has_nft_generation(parsed, table, self._native_generation):
                raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:generation_changed")
            table_counters = _extract_nft_rule_counters(parsed, expected_table=table)
            expected = self._expected_audit_counts.get(table)
            if expected is not None and len(table_counters) != expected:
                raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{table}:rule_count_changed")
            counters.extend(table_counters)
        return counters

    def _kernel_cleaned_locked(self) -> bool:
        return (
            (not self.host_nft_loaded or self._host_nft_cleaned)
            and (not self.veth_created or self._veth_cleaned)
            and (not self.netns_created or self._netns_cleaned)
        )

    def _sync_audit_spool_locked(self, batch: list) -> None:
        if self._spool_path is None:
            return
        if batch:
            # 先冻结一批再尝试提交。旧进程的文件遗留也不作为空批次采用。
            state = {"generation": self._audit_generation, "batch": batch}
            write_private_text_file_atomic_unlocked(
                self._spool_path, json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n",
            )
        else:
            self._spool_path.unlink(missing_ok=True)

    def _restore_audit_locked(self, store: EgressAuditStore) -> None:
        positions, finalized = store.netns_counter_positions(self._audit_generation)
        pending = []
        if self._spool_path is not None:
            try:
                anchor, parts = split_existing_anchor(self._spool_path.parent)
                content = read_bytes_beneath(anchor, (*parts, self._spool_path.name))
            except FileNotFoundError:
                content = None
            if content is not None:
                state = json.loads(content)
                if not isinstance(state, dict) or state.get("generation") != self._audit_generation:
                    raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", "spool_identity_changed")
                pending = state["batch"]
                if not isinstance(pending, list):
                    raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", "spool_invalid")
        self._pending_audit = pending
        self._last_packet_counts = positions
        self._audit_complete = finalized
        self._audit_restored = True

    def _audit_deltas_locked(self, counters: list[_AuditCounter]) -> list:
        deltas = []
        seen = set()
        for counter in counters:
            rule_id = counter.identity
            previous = self._last_packet_counts.get(rule_id, 0)
            if rule_id in seen or counter.packets < previous:
                raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", f"{counter.table}:counter_identity_changed")
            seen.add(rule_id)
            if counter.packets == previous:
                continue
            parsed = _parse_audit_comment(counter.comment)
            assert parsed is not None
            decision, code, rule_label = parsed
            host, port = _extract_host_port_from_rule(rule_label)
            op_id = uuid.uuid5(
                _NETNS_AUDIT_OP_NAMESPACE,
                f"{self._audit_generation}|{rule_id}|{previous}|{counter.packets}",
            ).hex
            deltas.append((rule_id, previous, counter.packets, {
                "operation_id": op_id,
                "owner_id": self.plan.owner_id,
                "decision": decision,
                "code": code,
                "policy_mode": self.plan.mode if self.plan.mode in ("open", "public_only", "allowlist") else "allowlist",
                "host": host,
                "port": port,
                "attempt_id": self.plan.attempt_id,
                "policy_sha256": self.plan.policy_sha256,
                "packets": counter.packets - previous,
                "direction": counter.chain if counter.chain in ("inbound", "forward") else "outbound",
                "rule_id": rule_id,
                "transport_protocol": counter.transport_protocol,
            }))
        if self._last_packet_counts.keys() - seen:
            raise NetnsEgressError("NETNS_AUDIT_COUNTERS_UNAVAILABLE", "previous_counter_missing")
        return deltas

    def _flush_netns_audit_locked(
        self, *, counter_source: NetnsCounterSource | None = None,
        max_events: int | None = None, final: bool = False,
    ) -> dict[str, int]:
        stats = {"emitted": 0, "dropped": 0, "errors": 0, "pending": 0}
        if self._torn_down or not self.plan.host_root or not self.plan.owner_id:
            return stats
        store = EgressAuditStore(Path(self.plan.host_root))
        cap = self.plan.config.audit_flush_max_events
        if max_events is not None:
            cap = min(cap, max(1, int(max_events)))
        try:
            if not self._audit_restored:
                self._restore_audit_locked(store)
            if self._audit_complete:
                return stats
            replay = bool(self._pending_audit)
            if not replay:
                # 跨启动接手时原表计数已随启动清空，不再观察，只按已存水位收口。
                deltas = [] if self._counters_reset else self._audit_deltas_locked(
                    self._query_nft_json_documents(counter_source or self._counter_source))
                self._pending_audit = deltas[:cap]
                stats["pending"] = len(deltas)
            else:
                stats["pending"] = len(self._pending_audit)
            if self._pending_audit:
                batch = self._pending_audit[:cap]
                self._sync_audit_spool_locked(self._pending_audit)
                store.append_netns_counter_batch(self._audit_generation, batch)
                for rule_id, _previous, packets, _event in batch:
                    self._last_packet_counts[rule_id] = packets
                stats["emitted"] = len(batch)
                stats["pending"] -= len(batch)
                del self._pending_audit[:len(batch)]
                self._sync_audit_spool_locked(self._pending_audit)
            if final and replay and stats["pending"] == 0 and not self._counters_reset:
                # 重放后重新观察原表。冻结批次不能证明同时期其他规则没有新增。
                counters = self._query_nft_json_documents(counter_source or self._counter_source)
                stats["pending"] = len(self._audit_deltas_locked(counters))
            if final and stats["pending"] == 0:
                store.finalize_netns_counters(self._audit_generation)
                self._audit_complete = True
        except (EgressAuditUnavailable, NetnsEgressError, OSError, subprocess.SubprocessError,
                ValueError, TypeError, KeyError) as exc:
            self._audit_error = getattr(exc, "code", type(exc).__name__)
            stats["errors"] += 1
        return stats

    def flush_netns_audit(
        self, *, counter_source: NetnsCounterSource | None = None, max_events: int | None = None,
    ) -> dict[str, int]:
        """读取增量快照。待回收句柄由同一 teardown 入口推进。"""
        with self._lock:
            if not self._teardown_attempted or self._torn_down:
                return self._flush_netns_audit_locked(counter_source=counter_source, max_events=max_events)
        report = self.teardown()
        return {"emitted": report.audit_flushed, "dropped": report.audit_dropped,
                "errors": report.audit_errors, "pending": report.audit_pending}

    @property
    def teardown_attempted(self) -> bool:
        return self._teardown_attempted

    def request_cleanup(self) -> bool:
        if self._on_pending is None:
            return False
        self._on_pending(self)
        return True

    def teardown(self, *, blocking: bool = True) -> NetnsTeardownReport:
        if not self._lock.acquire(blocking=blocking):
            return NetnsTeardownReport(False, self.topology.netns_name if self.topology else "",
                                       self.topology.veth_host if self.topology else "", errors=("teardown:busy",))
        try:
            if self._torn_down and self._report is not None:
                return self._report
            self._teardown_attempted = True
            report = self._teardown_locked()
            self._report = report
            if report.ok:
                self._torn_down = True
                self._finalizer.detach()
                callback = self._on_close
            else:
                callback = self._on_pending
        finally:
            self._lock.release()
        if callback is not None:
            callback(self)
        return report

    def _teardown_locked(self) -> NetnsTeardownReport:
        topo = self.topology
        name = topo.netns_name if topo else ""
        veth = topo.veth_host if topo else ""
        if self._terminal_probe is not None and (
            self._provision_confirmation_required or not self._kernel_cleaned_locked()
        ):
            try:
                quiesced = self._terminal_probe()
            except (OSError, ValueError, NetnsEgressError, subprocess.SubprocessError):
                quiesced = False
            if not quiesced:
                return NetnsTeardownReport(False, name, veth, errors=("NETNS_EXIT_NOT_CONFIRMED",))
        steps: list[str] = []
        errors: list[str] = []
        needs_audit = self.plan.host_root and self.plan.owner_id and (
            self.host_nft_loaded or self.ns_nft_loaded or self._pending_audit or not self._audit_restored
        )
        audit = (
            self._flush_netns_audit_locked(final=True)
            if needs_audit
            else {"emitted": 0, "dropped": 0, "errors": 0, "pending": 0}
        )
        if audit["pending"] or audit["errors"] or (needs_audit and not self._audit_complete):
            detail = self._audit_error if audit["errors"] else "batch_deferred"
            return NetnsTeardownReport(
                False, name, veth, errors=(f'flush_netns_audit:pending={audit["pending"]}:{detail}',),
                audit_flushed=audit["emitted"], audit_errors=audit["errors"], audit_pending=audit["pending"],
            )
        if self._publish_final_audit is not None:
            try:
                self._publish_final_audit()
            except (OSError, RuntimeError, KeyError, ValueError, TypeError) as exc:
                return NetnsTeardownReport(False, name, veth, errors=(f"persist_audit_cut:{type(exc).__name__}",),
                                           audit_flushed=audit["emitted"])
            self._publish_final_audit = None

        def cleanup(required: bool, attr: str, label: str, argv: list[str]) -> None:
            if required and not getattr(self, attr):
                steps.append(label)
                ok, error = self._run_cleanup_step(label, argv)
                if ok:
                    setattr(self, attr, True)
                else:
                    errors.append(error)

        if topo is not None:
            cleanup(self.host_nft_loaded, "_host_nft_cleaned", "delete_host_nft",
                    [self._nft_path, "delete", "table", "inet", topo.host_table_name])
            cleanup(self.veth_created, "_veth_cleaned", "delete_veth_host",
                    [self._ip_path, "link", "del", veth])
            cleanup(self.netns_created, "_netns_cleaned", "delete_netns",
                    [self._ip_path, "netns", "del", name])

        if self._kernel_cleaned_locked():
            if self._audit_complete and not self._audit_retired and self.plan.host_root:
                try:
                    self._sync_audit_spool_locked([])
                    EgressAuditStore(Path(self.plan.host_root)).retire_netns_counters(self._audit_generation)
                    self._audit_retired = True
                except (OSError, EgressAuditUnavailable) as exc:
                    errors.append(f"retire_netns_counters:{type(exc).__name__}")
            if not errors and not self._lease_released and self._subnet_lease is not None:
                steps.append("release_subnet_lease")
                try:
                    self._subnet_lease.release()
                    self._lease_released = True
                except (OSError, NetnsEgressError) as exc:
                    errors.append(f"release_subnet_lease:{getattr(exc, 'code', type(exc).__name__)}")
        return NetnsTeardownReport(
            ok=self._kernel_cleaned_locked() and self._lease_released and not errors,
            netns_name=name, veth_host=veth, steps=tuple(steps), errors=tuple(errors),
            audit_flushed=audit["emitted"], audit_dropped=audit["dropped"],
        )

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
        self._readiness_probe = readiness_probe
        self._host_addrs_probe = host_addrs_probe
        self._counter_source = counter_source
        self._lock = threading.Lock()
        self._handles: set[NetnsEgressHandle] = set()
        self._native = runner is None and platform.system() == "Linux"
        self._intents: dict[NetnsEgressHandle, tuple[Path, str]] = {}
        self._pending: dict[NetnsEgressHandle, None] = {}
        self._wake = threading.Event()
        self._recovery_cursor = DirectoryCursor()
        self._recovery_gate = threading.Lock()
        self._retry_gate = threading.Lock()
        self._gateway_maintained = False
        self._standalone_cleanup: threading.Thread | None = None

    def readiness(self, *, config: NetnsEgressConfig | None = None) -> NetnsEgressReadiness:
        if self._readiness_probe is not None:
            return self._readiness_probe()
        return probe_netns_egress_readiness(runner=self._runner, config=config or self.config)

    @property
    def cleanup_wake(self) -> threading.Event:
        return self._wake

    def set_gateway_maintenance(self, active: bool) -> None:
        with self._lock:
            self._gateway_maintained = active
            self._wake.set()

    def close_recovery_cursor(self) -> None:
        with self._recovery_gate:
            self._recovery_cursor.close()

    def active_count(self) -> int:
        with self._lock:
            return len(self._handles)

    def _run_checked(self, argv: list[str], *, input_text: str | None = None, step: str,
                     timeout: float | None = None) -> None:
        try:
            budget = self.config.command_timeout_seconds if timeout is None else timeout
            proc = self._runner(argv, input_text=input_text, timeout=budget)
        except (OSError, subprocess.SubprocessError) as exc:
            raise NetnsEgressError("NETNS_PROVISION_FAILED", f"{step}: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[:200]
            raise NetnsEgressError("NETNS_PROVISION_FAILED", f"{step}: rc={proc.returncode} {detail}".strip())

    def provision(self, plan: NetnsEgressPlan) -> NetnsEgressHandle:
        cfg = plan.config or self.config
        if plan.config is not None and not plan.config.lease_dir and self.config.lease_dir:
            cfg = replace(plan.config, lease_dir=self.config.lease_dir)
        ready = self.readiness(config=cfg)
        if not ready.ready:
            raise NetnsEgressError(ready.code, ready.detail)
        lease = acquire_netns_subnet_lease(
            config=cfg,
            host_root=plan.host_root or None,
            requested_topology=plan.topology if plan.explicit_topology else None,
            host_addrs_probe=self._host_addrs_probe,
            ip_path=ready.ip_path,
        )
        effective_plan = replace(plan, config=cfg)
        if not plan.explicit_topology:
            effective_plan = _with_rendered_policies(replace(effective_plan, topology=lease.topology,
                                                              explicit_topology=True))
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
            on_pending=self._request_cleanup,
        )
        with self._lock:
            self._handles.add(handle)
        record = None
        try:
            record = self._prepare_recovery_intent(lease, handle) if self._native else None
            generation = record["generation"] if record is not None else secrets.token_hex(16)
            timeout = cfg.command_timeout_seconds
            self._run_checked([ready.ip_path, "netns", "add", topo.netns_name], step="netns_add", timeout=timeout)
            handle.netns_created = True
            if record is not None:
                namespace_id = netns_recovery.named_namespace_id(topo.netns_name)
                if namespace_id is None:
                    raise NetnsEgressError("NETNS_PROVISION_FAILED", "namespace identity unavailable")
                record["namespace_id"] = namespace_id
                handle._native_generation = generation
                handle._terminal_probe = lambda: self._quiesce_handle_network(
                    handle, ready.ip_path, namespace_id, generation,
                )
                path = netns_recovery.intent_path(lease.lease_dir, lease.slot_key)
                with netns_recovery.intent_lock(path):
                    netns_recovery.write_intent(path, record)
            self._run_checked(
                [ready.ip_path, "netns", "exec", topo.netns_name, ready.ip_path, "link", "set", "lo", "up"],
                step="netns_lo_up", timeout=timeout,
            )
            if effective_plan.network_access:
                self._setup_veth(handle, ready.ip_path, generation, timeout)
            namespace_policy = effective_plan.netns_nftables_policy
            host_policy = effective_plan.host_nftables_policy
            if record is not None:
                namespace_policy = netns_recovery.tag_nftables_table(namespace_policy, generation)
                if effective_plan.network_access:
                    host_policy = netns_recovery.tag_nftables_table(host_policy, generation)
            self._run_checked(
                [ready.ip_path, "netns", "exec", topo.netns_name, ready.nft_path, "-f", "-"],
                input_text=namespace_policy, step="ns_nft_load", timeout=timeout,
            )
            handle.ns_nft_loaded = True
            if effective_plan.network_access:
                self._run_checked(
                    [ready.nft_path, "-f", "-"],
                    input_text=host_policy, step="host_nft_load", timeout=timeout,
                )
                handle.host_nft_loaded = True
            if record is not None:
                record["provisioned"] = True
                with netns_recovery.intent_lock(path):
                    netns_recovery.write_intent(path, record)
            return handle
        except BaseException:
            if record is not None:
                handle._provision_confirmation_required = True
                handle._terminal_probe = lambda: self._confirm_failed_provision(handle, ready, record)
            handle.teardown()
            raise

    def _setup_veth(self, handle: NetnsEgressHandle, ip: str, generation: str, timeout: float) -> None:
        topo = handle.topology
        host_mac = netns_recovery.peer_mac(generation, namespace=False)
        ns_mac = netns_recovery.peer_mac(generation, namespace=True)
        host = [ip]
        sandbox = [ip, "netns", "exec", topo.netns_name, ip]

        def run(prefix: list[str], args: tuple[str, ...], *, step: str) -> None:
            self._run_checked([*prefix, *args], step=step, timeout=timeout)

        run(host, ("link", "add", topo.veth_host, "address", host_mac, "type", "veth", "peer", "name",
                   topo.veth_ns, "address", ns_mac), step="veth_add")
        handle.veth_created = True
        run(host, ("link", "set", topo.veth_ns, "netns", topo.netns_name), step="veth_move")
        run(host, ("addr", "add", f"{topo.host_ipv4}/{topo.ipv4_prefixlen}", "dev", topo.veth_host),
            step="host_veth_addr4")
        run(sandbox, ("addr", "add", f"{topo.ns_ipv4}/{topo.ipv4_prefixlen}", "dev", topo.veth_ns),
            step="ns_veth_addr4")
        if topo.host_ipv6:
            # 规范租约已排除地址冲突。对端 MAC 在创建时固定，默认拒绝无需放行 ND 多播。
            run(host, ("-6", "addr", "add", f"{topo.host_ipv6}/{topo.ipv6_prefixlen}", "dev", topo.veth_host,
                       "nodad"), step="host_veth_addr6")
            run(sandbox, ("-6", "addr", "add", f"{topo.ns_ipv6}/{topo.ipv6_prefixlen}", "dev", topo.veth_ns,
                          "nodad"), step="ns_veth_addr6")
        run(host, ("link", "set", topo.veth_host, "up"), step="host_veth_up")
        run(sandbox, ("link", "set", topo.veth_ns, "up"), step="ns_veth_up")
        run(sandbox, ("route", "add", "default", "via", topo.host_ipv4, "dev", topo.veth_ns),
            step="ns_route_default4")
        if topo.host_ipv6:
            run(host, ("-6", "neigh", "replace", topo.ns_ipv6, "lladdr", ns_mac, "nud", "permanent", "dev",
                       topo.veth_host), step="host_veth_neigh6")
            run(sandbox, ("-6", "neigh", "replace", topo.host_ipv6, "lladdr", host_mac, "nud", "permanent", "dev",
                          topo.veth_ns), step="ns_veth_neigh6")
            run(sandbox, ("-6", "route", "add", "default", "via", topo.host_ipv6, "dev", topo.veth_ns),
                step="ns_route_default6")

    def _prepare_recovery_intent(self, lease: NetnsSubnetLease, handle: NetnsEgressHandle) -> dict:
        path = netns_recovery.intent_path(lease.lease_dir, lease.slot_key)
        ensure_private_dir(path.parent, canonical_root=lease.lease_dir)
        plan = handle.plan
        record = netns_recovery.new_intent(
            slot_key=lease.slot_key, slot_index=lease.slot_index, reservation_id=lease.reservation_id,
            topology=asdict(lease.topology),
            plan={"owner_id": plan.owner_id, "attempt_id": plan.attempt_id, "host_root": plan.host_root,
                  "mode": plan.mode, "policy_sha256": plan.policy_sha256, "network_access": plan.network_access,
                  "timeout_seconds": handle._timeout, "audit_flush_max_events": plan.config.audit_flush_max_events,
                  "audit_rule_counts": nft_audit_rule_counts(plan)},
        )
        with netns_recovery.intent_lock(path):
            if netns_recovery.has_netns_cleanup_intent(lease.lease_dir, lease.slot_key):
                raise NetnsEgressError("NETNS_PROVISION_FAILED", "cleanup intent still owns the slot")
            with self._lock:
                self._intents[handle] = path, record["generation"]
            netns_recovery.write_intent(path, record)
        handle._publish_final_audit = lambda: self._persist_audit_cut(path, record["generation"])
        return record

    def _persist_audit_cut(self, path: Path, generation: str) -> None:
        with netns_recovery.intent_lock(path, blocking=False):
            record = netns_recovery.read_intent(path)
            if record["generation"] != generation:
                raise NetnsEgressError("NETNS_RECOVERY_IDENTITY_UNCONFIRMED", "audit cut generation")
            netns_recovery.publish_audit_cut(path, record)

    def _namespace_quiesced(self, name: str, identity: list[int] | None, ip: str, timeout: float) -> bool:
        observed = netns_recovery.named_namespace_id(name)
        if observed is None:
            return True
        if observed != identity:
            return False
        proc = self._runner([ip, "netns", "pids", name], timeout=timeout)
        return (proc.returncode == 0 and not (proc.stdout or "").strip()
                and netns_recovery.named_namespace_id(name) == identity)

    def _quiesce_handle_network(
        self, handle: NetnsEgressHandle, ip: str, identity: list[int] | None, generation: str,
    ) -> bool:
        topo = handle.topology
        if not self._namespace_quiesced(topo.netns_name, identity, ip, handle._timeout):
            return False
        if handle.veth_created and not handle._veth_cleaned:
            links = self._recovery_kernel_read([ip, "-j", "link", "show", "dev", topo.veth_host], handle._timeout)
            if links is not None:
                self._require_veth_generation(links, generation)
                self._run_checked([ip, "link", "set", "dev", topo.veth_host, "down"],
                                  step="quiesce_veth", timeout=handle._timeout)
        return True

    def _confirm_failed_provision(self, handle: NetnsEgressHandle, ready: NetnsEgressReadiness, record: dict) -> bool:
        topo = handle.topology
        identity = record["namespace_id"]
        observed = netns_recovery.named_namespace_id(topo.netns_name)
        # 创建命令失败或超时时同名命名空间可能已经建出，按恢复侧的接管规则确认。
        adopted = identity is None and observed is not None and not record["provisioned"]
        if adopted:
            lease = handle._subnet_lease
            if lease is None:
                return False
            with _lease_flock(lease.lease_dir):
                row = _read_leases_file(lease.lease_dir / "leases.json").get(lease.slot_key)
            if row is None or row.get("reservation_id") != lease.reservation_id:
                return False
            identity = observed
        if observed is not None and not self._namespace_quiesced(topo.netns_name, identity, ready.ip_path,
                                                                handle._timeout):
            return False
        has_veth, host_table, ns_table = self._recover_kernel_flags(
            ready, handle.plan, record["generation"], namespace_exists=observed is not None,
        )
        if adopted and (has_veth or host_table or ns_table):
            return False
        handle.netns_created = handle.netns_created or observed is not None
        handle.veth_created = handle.veth_created or has_veth
        handle.host_nft_loaded = handle.host_nft_loaded or host_table
        handle.ns_nft_loaded = handle.ns_nft_loaded or ns_table
        handle._provision_confirmation_required = False
        handle._native_generation = record["generation"]
        handle._terminal_probe = lambda: self._quiesce_handle_network(
            handle, ready.ip_path, identity, record["generation"],
        )
        return handle._terminal_probe()

    def _request_cleanup(self, handle: NetnsEgressHandle) -> None:
        with self._lock:
            if handle not in self._handles and handle not in self._intents:
                return
            if handle not in self._pending:
                self._pending[handle] = None
                self._wake.set()
            if self._native and not self._gateway_maintained and self._standalone_cleanup is None:
                worker = threading.Thread(target=self._run_standalone_cleanup, name="netns-cleanup", daemon=True)
                try:
                    worker.start()
                except RuntimeError as exc:
                    _LOGGER.warning("netns cleanup launch deferred (%s)", type(exc).__name__)
                else:
                    self._standalone_cleanup = worker

    def _run_standalone_cleanup(self) -> None:
        limit = default_config_int("retention_scan_slice_entries")
        budget = default_config_int("retention_scan_slice_ms") / 1000
        delay = default_config_int("owner_maintenance_scan_interval_seconds")
        try:
            while True:
                with self._lock:
                    if self._gateway_maintained or not self._pending:
                        self._standalone_cleanup = None
                        return
                    self._wake.clear()
                self.retry_pending(max_entries=limit, deadline=time.monotonic() + budget)
                with self._lock:
                    if not self._pending:
                        self._standalone_cleanup = None
                        return
                self._wake.wait(delay)
        except BaseException:
            with self._lock:
                self._standalone_cleanup = None
            raise

    def _unregister_handle(self, handle: NetnsEgressHandle) -> None:
        with self._lock:
            intent = self._intents.get(handle)
        if intent is not None:
            path, generation = intent
            try:
                with netns_recovery.intent_lock(path, blocking=False):
                    if netns_recovery.read_intent(path)["generation"] == generation:
                        netns_recovery.remove_intent(path)
            except FileNotFoundError:
                pass
            except (OSError, RuntimeError, KeyError, ValueError, TypeError):
                self._request_cleanup(handle)
                return
        with self._lock:
            self._handles.discard(handle)
            self._intents.pop(handle, None)
            self._pending.pop(handle, None)

    def retry_pending(self, *, max_entries: int, deadline: float) -> None:
        if not self._retry_gate.acquire(blocking=False):
            return
        try:
            with self._lock:
                count = min(max_entries, len(self._pending))
            for _ in range(count):
                if time.monotonic() >= deadline:
                    break
                with self._lock:
                    handle = next(iter(self._pending), None)
                    if handle is None:
                        break
                    del self._pending[handle]
                    self._pending[handle] = None
                if handle.torn_down:
                    self._unregister_handle(handle)
                else:
                    handle.teardown(blocking=False)
        finally:
            self._retry_gate.release()

    def recover_pending(self, lease_dir: Path, *, max_entries: int, deadline: float) -> dict[str, int]:
        """有界推进死宿主原代的收尾；仍活或身份不可证明时保留原物证。"""
        totals = {"examined": 0, "completed": 0, "deferred": 0, "errors": 0, "more": 0}
        if not self._native or not self._recovery_gate.acquire(blocking=False):
            return totals
        try:
            directory = lease_dir / "cleanup"
            try:
                metadata = directory.lstat()
            except FileNotFoundError:
                self._recovery_cursor.close()
                return totals
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
                raise NetnsEgressError("NETNS_RECOVERY_PROBE_FAILED", "cleanup journal directory is not private")
            for _ in range(max_entries):
                if time.monotonic() >= deadline:
                    break
                entry = self._recovery_cursor.next_entry(directory)
                if entry is None:
                    break
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                totals["examined"] += 1
                path = Path(entry.path)
                try:
                    with netns_recovery.intent_lock(path, blocking=False):
                        completed = self._recover_intent(path)
                except FileNotFoundError:
                    continue
                except (OSError, RuntimeError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
                    totals["errors"] += 1
                    _LOGGER.debug("netns recovery retained original generation (%s)", type(exc).__name__)
                else:
                    totals["completed" if completed else "deferred"] += 1
            totals["more"] = int(self._recovery_cursor.entries is not None)
            return totals
        finally:
            self._recovery_gate.release()

    def _recover_intent(self, path: Path) -> bool:
        record = netns_recovery.read_intent(path)
        if not netns_recovery.producer_has_exited(record):
            return False
        topo = NetnsTopology(**record["topology"])
        plan_record = record["plan"]
        timeout = plan_record["timeout_seconds"]
        cfg = replace(self.config, command_timeout_seconds=timeout,
                      audit_flush_max_events=plan_record["audit_flush_max_events"])
        plan = NetnsEgressPlan(
            plan_record["network_access"], plan_record["mode"], "NETNS_RECOVERING",
            owner_id=plan_record["owner_id"], attempt_id=plan_record["attempt_id"],
            host_root=plan_record["host_root"], policy_sha256=plan_record["policy_sha256"],
            config=cfg, topology=topo, explicit_topology=True,
        )
        lease_dir = path.parent.parent
        slot, reservation = record["slot_key"], record["reservation_id"]
        with _lease_flock(lease_dir):
            row = _read_leases_file(lease_dir / "leases.json").get(slot)
        if row is not None and row.get("reservation_id") != reservation:
            return False
        ready = self.readiness(config=cfg)
        if not ready.ready:
            return False
        identity = record["namespace_id"]
        observed = netns_recovery.named_namespace_id(topo.netns_name)
        # 跨启动后原代进程和内核对象均已消失；此时仍可见的同名对象来源不明，保留原物证。
        cross_boot = netns_recovery.boot_changed(record)
        # 身份发布前退出只留下预留名称。名称随预留唯一生成并先于创建落盘，预留仍属本记录时才接管当前身份。
        adopted = identity is None and observed is not None and not record["provisioned"] and not cross_boot
        if adopted:
            if row is None:
                return False
            identity = observed
        if observed is not None and (cross_boot or identity != observed or not self._namespace_quiesced(
            topo.netns_name, identity, ready.ip_path, timeout,
        )):
            return False
        veth_exists, host_table, ns_table = self._recover_kernel_flags(ready, plan, record["generation"],
                                                                       namespace_exists=observed is not None)
        if (adopted or cross_boot) and (veth_exists or host_table or ns_table):
            return False
        finalized = record["audit_finalized"]
        # 跨启动时内核计数已随启动清空，审计按已存水位和冻结批次收口。
        if (record["provisioned"] and not finalized and not cross_boot
                and (not ns_table or (plan.network_access and not host_table))):
            return False
        if row is None and (observed is not None or veth_exists or host_table):
            return False
        lease = None if row is None else NetnsSubnetLease(
            slot_key=slot, slot_index=record["slot_index"], lease_dir=lease_dir, topology=topo,
            reservation_id=reservation,
        )
        handle = NetnsEgressHandle(
            plan, ip_path=ready.ip_path, nft_path=ready.nft_path, runner=self._runner,
            timeout_seconds=timeout, subnet_lease=lease, restore_audit=not finalized,
            audit_reservation_id=reservation,
        )
        handle.netns_created, handle.veth_created = observed is not None, veth_exists
        handle.host_nft_loaded, handle.ns_nft_loaded = host_table, ns_table
        audit_counts = plan_record["audit_rule_counts"]
        if (not isinstance(audit_counts, dict) or not audit_counts.keys() <= {topo.table_name, topo.host_table_name}
                or any(type(count) is not int or count < 0 for count in audit_counts.values())):
            raise ValueError("invalid network namespace audit rule counts")
        handle._expected_audit_counts = audit_counts
        handle._native_generation = record["generation"]
        handle._terminal_probe = lambda: self._quiesce_handle_network(handle, ready.ip_path, identity, record["generation"])
        handle._audit_complete = finalized and bool(plan.host_root and plan.owner_id)
        handle._counters_reset = cross_boot
        if not finalized:
            handle._publish_final_audit = lambda: netns_recovery.publish_audit_cut(path, record)
        # 只让主管重试重建的句柄，避免终结器留住本次扫描的快照。
        handle._finalizer.detach()
        if not handle.teardown().ok:
            return False
        netns_recovery.remove_intent(path)
        return True

    def _recovery_kernel_read(self, argv: list[str], timeout: float):
        result = self._runner(argv, timeout=timeout)
        if result.returncode == 0:
            return json.loads(result.stdout)
        if _is_already_absent_error(result.stderr or ""):
            return None
        raise NetnsEgressError("NETNS_RECOVERY_PROBE_FAILED", Path(argv[0]).name)

    def _require_veth_generation(self, links, generation: str) -> None:
        expected = netns_recovery.peer_mac(generation, namespace=False)
        if (not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict)
                or links[0].get("address") != expected):
            raise NetnsEgressError("NETNS_RECOVERY_IDENTITY_UNCONFIRMED", "veth")

    def _recover_kernel_flags(
        self, ready: NetnsEgressReadiness, plan: NetnsEgressPlan, generation: str, *, namespace_exists: bool,
    ) -> tuple[bool, bool, bool]:
        topo, timeout = plan.topology, plan.config.command_timeout_seconds

        def table_exists(prefix, name):
            doc = self._recovery_kernel_read([*prefix, ready.nft_path, "-j", "list", "table", "inet", name], timeout)
            if doc is None:
                return False
            if _has_nft_generation(doc, name, generation):
                return True
            raise NetnsEgressError("NETNS_RECOVERY_IDENTITY_UNCONFIRMED", "nft table")

        links = (self._recovery_kernel_read([ready.ip_path, "-j", "link", "show", "dev", topo.veth_host], timeout)
                 if plan.network_access else None)
        if links is not None:
            self._require_veth_generation(links, generation)
        return (links is not None, plan.network_access and table_exists([], topo.host_table_name),
                namespace_exists and table_exists([ready.ip_path, "netns", "exec", topo.netns_name], topo.table_name))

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


def netns_status(*, agent_config: object | None = None) -> dict[str, object]:
    """返回 L2 netns/veth/nftables 后端配置、宿主就绪度与待清理句柄状态。"""
    mgr = _DEFAULT_NETNS_MANAGER
    active = mgr.active_count() if mgr is not None else 0
    handles = {"active_handles": active, "pending_teardown": active}
    try:
        cfg = NetnsEgressConfig.from_agent_config(agent_config)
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
