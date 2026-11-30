"""宿主 Linux 出站后端的部署配置与旧环境变量兼容入口。"""
from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from types import MappingProxyType

from ..contracts.gates.network_safety import PERMANENT_BLOCKED_NETWORKS, PERMANENT_LOOPBACK_NETWORKS

netns_identifier = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
NETNS_COMMAND_TIMEOUT_RANGE = (0.1, 120.0)
NETNS_AUDIT_FLUSH_RANGE = (1, 4096)
NETNS_GATEWAY_PORT_DROP_MODES = ("strict", "local_only")
NETNS_LEGACY_ENV = MappingProxyType({
    "veth_ipv4_pool": "MY_AGENT_NETNS_VETH_POOL",
    "veth_ipv6_pool": "MY_AGENT_NETNS_VETH_V6_POOL",
    "table_name": "MY_AGENT_NETNS_TABLE",
    "command_timeout_seconds": "MY_AGENT_NETNS_TIMEOUT_SECONDS",
    "ipv6_enabled": "MY_AGENT_NETNS_IPV6",
    "gateway_port_drop_mode": "MY_AGENT_NETNS_GATEWAY_DROP_MODE",
    "lease_dir": "MY_AGENT_NETNS_LEASE_DIR",
    "audit_flush_max_events": "MY_AGENT_NETNS_AUDIT_MAX_EVENTS",
})


class NetnsEgressConfigError(ValueError):
    """保留无效设置名，状态投影不公开设置原值。"""

    def __init__(self, field: str):
        super().__init__(f"NETNS_CONFIG_INVALID: {field}")
        self.field = field


@dataclass(frozen=True)
class NetnsEgressConfig:
    """新建 L2 规划使用的宿主设置快照。"""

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
        for item in fields(self):
            validate_netns_setting(item.name, getattr(self, item.name), ipv6_enabled=self.ipv6_enabled)

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        configured: Mapping[str, object] | None = None,
    ) -> NetnsEgressConfig:
        """正式配置给出基础值，非空旧环境变量按各自字段覆盖。"""
        if configured is not None and (
            not isinstance(configured, Mapping) or not configured.keys() <= NETNS_AGENT_FIELDS.keys()
        ):
            raise NetnsEgressConfigError("netns_config")
        source = os.environ if environ is None else environ
        values = dict(configured or {})
        for field, env_name in NETNS_LEGACY_ENV.items():
            raw = str(source.get(env_name) or "").strip()
            if raw:
                values[field] = parse_netns_setting_text(field, env_name, raw)
        return cls(**values)

    @classmethod
    def from_agent_config(
        cls, config: object | None, *, environ: Mapping[str, str] | None = None,
    ) -> NetnsEgressConfig:
        return cls.from_environment(environ, configured=netns_config_record(config))


NETNS_AGENT_FIELDS = MappingProxyType({item.name: item.default for item in fields(NetnsEgressConfig)})
_DEPLOYMENT_FIELDS = (
    "netns_veth_ipv4_pool",
    "netns_veth_ipv6_pool",
    "netns_table_name",
    "netns_command_timeout_seconds",
    "netns_ipv6_enabled",
    "netns_benchmark_resolution_allowed",
    "netns_gateway_port_drop_mode",
    "netns_lease_dir",
    "netns_audit_flush_max_events",
)
NETNS_DEPLOYMENT_KEYS = frozenset(_DEPLOYMENT_FIELDS)


def netns_config_record(config: object | None) -> dict[str, object] | None:
    """供宿主转交部署设置，输入策略无需重复写入这些字段。"""
    if config is None:
        return None
    values = {}
    for key in _DEPLOYMENT_FIELDS:
        field = key.removeprefix("netns_")
        values[field] = getattr(config, key, NETNS_AGENT_FIELDS[field])
    return values


def netns_env_source(field: str) -> str:
    """有非空兼容输入时返回其真实来源名。"""
    name = NETNS_LEGACY_ENV.get(field)
    return f"env:{name}" if name is not None and os.environ.get(name, "").strip() else ""


def validate_netns_setting(name: str, value: object, *, ipv6_enabled: bool) -> None:
    default = NETNS_AGENT_FIELDS[name]
    expected = type(default)
    if name == "command_timeout_seconds":
        if type(value) not in (int, float) or not NETNS_COMMAND_TIMEOUT_RANGE[0] <= value <= NETNS_COMMAND_TIMEOUT_RANGE[1]:
            raise NetnsEgressConfigError(name)
        return
    if type(value) is not expected:
        raise NetnsEgressConfigError(name)
    if name == "veth_ipv4_pool":
        _validate_pool(name, value, 4, 29)
    elif name == "veth_ipv6_pool" and ipv6_enabled:
        _validate_pool(name, value, 6, 124)
    elif name == "table_name" and not netns_identifier.fullmatch(value) or name == "gateway_port_drop_mode" and value not in NETNS_GATEWAY_PORT_DROP_MODES or name == "audit_flush_max_events" and not NETNS_AUDIT_FLUSH_RANGE[0] <= value <= NETNS_AUDIT_FLUSH_RANGE[1]:
        raise NetnsEgressConfigError(name)


def _validate_pool(name: str, value: str, version: int, max_prefix: int) -> None:
    try:
        candidate = ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        raise NetnsEgressConfigError(name) from exc
    if candidate.version != version or candidate.prefixlen > max_prefix:
        raise NetnsEgressConfigError(name)
    if any(candidate.overlaps(net) for net in (*PERMANENT_BLOCKED_NETWORKS, *PERMANENT_LOOPBACK_NETWORKS)
           if net.version == version):
        raise NetnsEgressConfigError(f"{name}_overlaps_baseline")


def parse_netns_setting_text(field: str, source_name: str, raw: str) -> object:
    try:
        if field == "command_timeout_seconds":
            return float(raw)
        if field == "audit_flush_max_events":
            return int(raw)
        if field == "ipv6_enabled":
            if raw.lower() in ("1", "true", "yes", "on"):
                return True
            if raw.lower() in ("0", "false", "no", "off"):
                return False
            raise ValueError
    except ValueError as exc:
        raise NetnsEgressConfigError(source_name) from exc
    return raw
