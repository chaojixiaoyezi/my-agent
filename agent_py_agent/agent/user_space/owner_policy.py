# LLM: Owner 权限只读原策略事实；存在但坏/不可读权限不得回退成网络开启，缺失仍沿原初始化合同，不自动修复。
# 模块用途: 合并用户、父级与临时授权策略，保留读取诊断并让失效网络授权安全关闭。
from __future__ import annotations

import builtins
import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..common import hot_json
from ..common.fast_dataclass import fast_frozen, fast_replace
from ..common.json_io import (
    JsonObjectReadReport,
    locked_json_path,
    read_json_object_report,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    open_directory_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)
from ..common.value_parsing import positive_int
from ..contracts.gates.network_safety import (
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    cap_network_egress,
    resolve_network_egress_policy,
    validate_network_egress,
)
from ..settings.defaults import config_value_or_default
from ..settings.netns_egress_config import netns_config_record
from .home_layout import MyAgentHomePaths
from .owner_access import is_local_admin_owner
from .owner_quota import (
    owner_logical_usage_bytes,
    parse_owner_quota_disk_mb,
    read_owner_quota_policy_report,
)
from .temporary_grants import list_temporary_grants

_NETWORK_TOOL_NAMES = frozenset({"web_search", "web_fetch", "http_request"})


@fast_frozen
@dataclass(frozen=True, slots=True)
class OwnerPolicyBundle:
    permissions: dict[str, Any]
    quota: dict[str, Any]
    retention: dict[str, Any]
    memory_policy: dict[str, Any]
    skill_policy: dict[str, Any]
    tool_policy: dict[str, Any]


@fast_frozen
@dataclass(frozen=True, slots=True)
class OwnerPolicyBundleReport:
    bundle: OwnerPolicyBundle
    load_errors: tuple[dict[str, object], ...] = field(default_factory=tuple)


@fast_frozen
@dataclass(frozen=True, slots=True)
class OwnerDiskUsage:
    total_bytes: int
    by_root: dict[str, int]


@fast_frozen
@dataclass(frozen=True, slots=True)
class EffectiveOwnerPolicy:
    owner_id: str
    owner_home: str
    filesystem_access_mode: str
    dangerous_paths: tuple[str, ...]
    shell_access_mode: str
    network_enabled: bool
    max_active_agents: int
    max_subagents: int
    max_depth: int
    max_disk_mb: int
    disabled_tools: tuple[str, ...]
    memory_enabled: bool
    skills_enabled: bool
    enabled_skill_sources: tuple[str, ...]
    enabled_shared_skills: tuple[str, ...]
    disabled_skills: tuple[str, ...]
    load_errors: tuple[dict[str, object], ...] = field(default_factory=tuple)
    active_grants: tuple[dict[str, str], ...] = field(default_factory=tuple)
    # Layer 3 出站策略（permissions.v1 network.egress，按 owner 身份取默认并受父级封顶）；默认 open 即旧行为。
    network_egress: NetworkEgressPolicy = field(default_factory=NetworkEgressPolicy)
    # 只标记原根策略的原始网络事实。由继承/替换得到的快照仍充当上界。
    _live_root_network: tuple[bool, NetworkEgressPolicy] | None = field(default=None, repr=False, compare=False)

    # 仅记录网络总闸派生的禁用项；同名显式禁用不能随开网消失。
    _network_only_disabled: frozenset[str] = field(default_factory=frozenset, repr=False, compare=False)

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": "effective-owner-policy.v1",
            "owner_id": self.owner_id,
            "owner_home": self.owner_home,
            "filesystem": {
                "access_mode": self.filesystem_access_mode,
                "dangerous_paths": list(self.dangerous_paths),
            },
            "shell": {"access_mode": self.shell_access_mode},
            "network": _network_payload(self.network_enabled, self.network_egress),
            "quota": {
                "max_active_agents": self.max_active_agents,
                "max_subagents": self.max_subagents,
                "max_depth": self.max_depth,
                "max_disk_mb": self.max_disk_mb,
            },
            "tools": {
                "disabled_tools": list(self.disabled_tools),
            },
            "memory": {
                "enabled": self.memory_enabled,
            },
            "skills": {
                "enabled": self.skills_enabled,
                "enabled_sources": list(self.enabled_skill_sources),
                "enabled_shared_skills": list(self.enabled_shared_skills),
                "disabled_skills": list(self.disabled_skills),
            },
            "active_grants": list(self.active_grants),
        }
        if self.load_errors:
            payload["load_errors"] = list(self.load_errors)
        return payload


def read_owner_policy_bundle(home: MyAgentHomePaths) -> OwnerPolicyBundle:
    return read_owner_policy_bundle_report(home).bundle


# LLM: 各原文件仍只有一份读取报告；权限文件额外验证存在性及网络 schema，坏原件保留、不写回默认值。
# 函数用途: 读取 owner 的原策略与错误，让调用方明确区分初次缺失和已存授权损坏。
def read_owner_policy_bundle_report(home: MyAgentHomePaths) -> OwnerPolicyBundleReport:
    permissions = _read_permissions_report(home.owner_permissions_json)
    quota = read_owner_quota_policy_report(home.owner_quota_json)
    retention = read_json_object_report(home.owner_retention_json, context="owner_policy.retention")
    memory_policy = read_json_object_report(home.owner_memory_policy_json, context="owner_policy.memory_policy")
    skill_policy = read_json_object_report(home.owner_skill_policy_json, context="owner_policy.skill_policy")
    tool_policy = read_json_object_report(home.owner_tool_policy_json, context="owner_policy.tool_policy")
    return OwnerPolicyBundleReport(
        bundle=OwnerPolicyBundle(
            permissions=permissions.payload,
            quota=quota.payload,
            retention=retention.payload,
            memory_policy=memory_policy.payload,
            skill_policy=skill_policy.payload,
            tool_policy=tool_policy.payload,
        ),
        load_errors=tuple(
            error
            for error in (
                permissions.load_error,
                quota.load_error,
                retention.load_error,
                memory_policy.load_error,
                skill_policy.load_error,
                tool_policy.load_error,
            )
            if error is not None
        ),
    )


# LLM: 权限读取诊断是安全输入；有权限文件错误时网络关闭并向子孙封顶，不能借默认 True 补出授权。
# 函数用途: 组合原 owner 与父级上界，保留错误供宿主修复，不替用户改坏策略。
def resolve_effective_owner_policy(
    home: MyAgentHomePaths,
    *,
    parent_policy: EffectiveOwnerPolicy | None = None,
) -> EffectiveOwnerPolicy:
    report = read_owner_policy_bundle_report(home)
    bundle = report.bundle
    permissions = bundle.permissions
    quota = bundle.quota
    tool_policy = bundle.tool_policy
    memory_policy = bundle.memory_policy
    skill_policy = bundle.skill_policy

    filesystem = _dict_value(permissions.get("filesystem"))
    shell = _dict_value(permissions.get("shell"))
    permissions_available = not any(error.get("context") == "owner_policy.permissions" for error in report.load_errors)
    network_enabled = permissions_available and _effective_network_enabled(permissions, parent_policy)
    network_egress = _effective_network_egress(permissions if permissions_available else {}, home, parent_policy)
    disabled_tools = set(_string_tuple(tool_policy.get("disabled_tools")))
    if parent_policy is not None:
        disabled_tools.update(parent_policy.disabled_tools)
    network_only_disabled = network_disabled_tools(network_enabled) - disabled_tools
    memory_enabled = _effective_memory_enabled(memory_policy, parent_policy)
    skills_enabled = _effective_skills_enabled(skill_policy, parent_policy)
    parent_quota_errors = (
        tuple(error for error in parent_policy.load_errors if error.get("context") == "owner_policy.quota")
        if parent_policy is not None else ()
    )

    return EffectiveOwnerPolicy(
        owner_id=str(getattr(home, "owner_id", "") or "local:main:main"),
        owner_home=str(getattr(home, "owner_home_dir", "") or home.root),
        filesystem_access_mode=_child_capped_access_mode(
            str(filesystem.get("access_mode") or "workspace-write"),
            parent_policy.filesystem_access_mode if parent_policy else "",
        ),
        dangerous_paths=_string_tuple(filesystem.get("dangerous_paths")),
        shell_access_mode=_child_capped_access_mode(
            str(shell.get("access_mode") or filesystem.get("access_mode") or "workspace-write"),
            parent_policy.shell_access_mode if parent_policy else "",
        ),
        network_enabled=network_enabled if parent_policy is None else bool(network_enabled and parent_policy.network_enabled),
        max_active_agents=_child_capped_limit(
            _positive_int(quota.get("max_active_agents"), 1000),
            parent_policy.max_active_agents if parent_policy else 0,
        ),
        max_subagents=_child_capped_limit(
            _positive_int(quota.get("max_subagents"), 50),
            parent_policy.max_subagents if parent_policy else 0,
        ),
        max_depth=_child_capped_limit(
            _positive_int(quota.get("max_depth"), 4),
            parent_policy.max_depth if parent_policy else 0,
        ),
        max_disk_mb=_child_capped_limit(
            parse_owner_quota_disk_mb(quota.get("max_disk_mb", 0)) or 0,
            parent_policy.max_disk_mb if parent_policy else 0,
            zero_is_unlimited=True,
        ),
        disabled_tools=tuple(sorted(disabled_tools | network_only_disabled)),
        memory_enabled=memory_enabled,
        skills_enabled=skills_enabled,
        enabled_skill_sources=_string_tuple(skill_policy.get("enabled_sources")),
        enabled_shared_skills=_child_capped_allowlist(
            _string_tuple(skill_policy.get("enabled_shared_skills")),
            parent_policy.enabled_shared_skills if parent_policy else (),
        ),
        disabled_skills=_string_tuple(skill_policy.get("disabled_skills")),
        load_errors=report.load_errors + parent_quota_errors,
        active_grants=tuple(_grant_payload(grant) for grant in list_temporary_grants(home, status="active")),
        network_egress=network_egress,
        _live_root_network=(network_enabled, network_egress) if parent_policy is None else None,
        _network_only_disabled=network_only_disabled,
    )


# LLM: 调用方已核权限文件 schema/读取可用性；真缺失仍是原 bootstrap 默认，已存网络只接受严格布尔。
# 函数用途: 计算当前网络开关并按原父级上界封顶。
def _effective_network_enabled(
    permissions: dict[str, Any],
    parent_policy: EffectiveOwnerPolicy | None,
) -> bool:
    network = _dict_value(permissions.get("network"))
    enabled = bool(network.get("enabled", True))
    return enabled if parent_policy is None else bool(enabled and parent_policy.network_enabled)


# LLM: 读取端已用同一校验器核过 network.egress（坏值整份权限按无效关网）；这里只按结构化身份取默认并与父级封顶，
#   未声明 egress 时所有 owner 缺省 open（用户决策 2）；普通 owner 的永久基线由 owner_egress_record 下发记录后经代理执行。
# 函数用途: 计算 owner 的 Layer 3 出站策略。
def _effective_network_egress(
    permissions: dict[str, Any],
    home: object,
    parent_policy: EffectiveOwnerPolicy | None,
) -> NetworkEgressPolicy:
    network = _dict_value(permissions.get("network"))
    try:
        own = resolve_network_egress_policy(network.get("egress"), local_admin=is_local_admin_owner(home))
    except NetworkEgressInvalid:
        own = NetworkEgressPolicy(mode="allowlist", source="invalid")
    parent = getattr(parent_policy, "network_egress", None) if parent_policy is not None else None
    return cap_network_egress(own, parent if isinstance(parent, NetworkEgressPolicy) else None)


# LLM: 只在策略实际收窄出站或显式给出时投影 egress，管理员默认 open 的旧快照逐字节不变。
# 函数用途: 生成 effective policy 里的 network 段。
def _network_payload(enabled: bool, egress: NetworkEgressPolicy) -> dict[str, object]:
    payload: dict[str, object] = {"enabled": enabled}
    if egress.restricts or egress.source != "default":
        payload["egress"] = egress.to_record()
    return payload


# LLM: 工具入口与宿主网络工具共用：创建期（含父级封顶）快照与本次重读的原策略取交集；坏权限或真实 owner 缺 home
#   一律视为关网；没有 owner 信息的独立库保持旧语义（开网、无出站层）。
# 函数用途: 返回 (网络是否开启, 出站策略或 None)，None 表示不施加 owner 出站层。
def owner_network_scope(agent: object) -> tuple[bool, NetworkEgressPolicy | None]:
    policy = getattr(agent, "owner_policy", None)
    enabled = bool(getattr(policy, "network_enabled", True))
    frozen = getattr(policy, "network_egress", None)
    frozen = frozen if isinstance(frozen, NetworkEgressPolicy) else None
    home = getattr(agent, "home_paths", None)
    if home is not None:
        live_root = _is_resident_root_policy(policy, home)
        if not enabled and not live_root:
            return False, None
        try:
            owner_id = home.owner_id
            if (not owner_id and not home.owner_provider and not home.owner_kind
                    and home.owner_home_dir == home.root / "owners" / "local" / "main"):
                # 原 ensure_my_agent_home 返回未加身份字段的 canonical main 路径。
                owner_id = "local/main"
            fresh, error = read_owner_network_authority(home.root, owner_id)
            if error or fresh is None:
                return False, None
        except (AttributeError, OSError, TypeError, ValueError):
            return False, None
        return True, fresh if live_root else cap_network_egress(fresh, frozen)
    if getattr(policy, "owner_home", "") or getattr(policy, "owner_id", ""):
        return False, None
    return enabled, frozen


def resolve_staging_owner_network(
    home: object,
    permissions_path: Path,
    *,
    ceiling: EffectiveOwnerPolicy | None = None,
) -> tuple[NetworkEgressPolicy | None, str]:
    """重新读取原 owner 的网络授权，并与宿主已保存的父级上界取交集。"""
    report = _read_permissions_report(permissions_path)
    if report.load_error is not None:
        return None, str(report.load_error['error_code'])
    if not _effective_network_enabled(report.payload, None):
        return None, "NETWORK_DISABLED"
    if not isinstance(ceiling, EffectiveOwnerPolicy):
        return None, "OWNER_PERMISSIONS_UNAVAILABLE"
    if not ceiling.network_enabled:
        return None, "NETWORK_DISABLED"
    return _effective_network_egress(report.payload, home, ceiling), ""


# LLM: 宿主下发给命令沙箱/脚本出站规划的唯一记录形状：策略本体 + owner_id（路由区分）+ 宿主全局内网白名单
#   （allowed_private_hosts，与宿主抓取工具同一授权口径）。普通 owner（非 local/main）无论 open 来自显式还是缺省都下发记录，
#   命令/插件/脚本因此一律经出站代理或 netns 执行永久基线（metadata、本机 Gateway 端口）；本机管理员与无 owner 的独立库
#   策略不收窄时仍返回 None（旧行为）；暂存验证显式投影 open。
# 函数用途: 把 owner 出站策略转成出站规划记录。
def owner_egress_record(agent: object, policy: NetworkEgressPolicy | None, *,
                        include_open: bool = False) -> dict[str, object] | None:
    home = getattr(agent, "home_paths", None)
    owner_id = getattr(home, "owner_id", "")
    if policy is None:
        return None
    ordinary_owner = isinstance(owner_id, str) and bool(owner_id) and owner_id != "local/main"
    if not (policy.restricts or include_open or ordinary_owner):
        return None
    record: dict[str, object] = dict(policy.to_record())
    record["owner_id"] = owner_id if isinstance(owner_id, str) else ""
    home_root = getattr(home, "root", None)
    if isinstance(home_root, Path) and home_root.is_absolute():
        record["host_root"] = str(home_root)
    config = getattr(agent, "config", None)
    hosts = config_value_or_default(config, "allowed_private_hosts") or ()
    record["private_grants"] = list(dict.fromkeys(item for item in hosts if isinstance(item, str) and item))
    if (settings := netns_config_record(config)) is not None:
        record["netns_config"] = settings
    return record


# LLM: lstat 区分真正不存在与坏链接/不可读；原 JSON 报告保留原因字段并明确权限失败码，禁止空 payload 补授权或自动重试。
# 函数用途: 只读检查原 permissions 文件及 network 布尔合同，不初始化或覆盖坏文件。
def _read_permissions_report(path: Path) -> JsonObjectReadReport:
    return _read_permissions_snapshot_at(path).report


def _validate_permissions_document(path, payload):
    network = payload.get("network")
    if (payload.get("schema_version") != "permissions.v1" or not isinstance(network, dict)
            or type(network.get("enabled")) is not bool):
        return JsonObjectReadReport(payload, _permissions_error(path, "OWNER_PERMISSIONS_INVALID"))
    try:
        validate_network_egress(network.get("egress"))
    except NetworkEgressInvalid as exc:
        error = _permissions_error(path, "OWNER_PERMISSIONS_INVALID")
        error["detail"] = f"用户权限策略 network.egress 不合法（{exc}），网络权限已关闭；请修复原策略文件。"
        return JsonObjectReadReport(payload, error)
    return JsonObjectReadReport(payload)


# LLM: 诊断只含固定 code/context 与原策略地址，不包含文件正文、模型描述或凭据。
# 函数用途: 为宿主显示已存权限不可使用的原因，提醒修复而不是自动重试打开网络。
def _permissions_error(path: Path, code: str) -> dict[str, object]:
    return {"context": "owner_policy.permissions", "error_code": code, "path": str(path),
            "recoverable": False, "detail": "用户权限策略不可使用，网络权限已关闭；请修复原策略文件。"}


def effective_memory_enabled(memory_policy: dict[str, Any]) -> bool:
    """Memory 总闸判定（唯一 authority；resolve 与 owner_wake_discovery 等全部消费点共用）。

    文件缺失/坏 JSON（read_json_object_report 报 load_error 但给空 payload）视为开启（老 owner
    兼容、发现层不因解析失败误杀）——只有显式 enabled=false 才短路。"""
    return bool(_dict_value(memory_policy).get("enabled", True))


def _effective_memory_enabled(
    memory_policy: dict[str, Any],
    parent_policy: EffectiveOwnerPolicy | None,
) -> bool:
    """Memory 总闸：子代理 and 继承父开关（判定本体见 effective_memory_enabled）。"""
    enabled = effective_memory_enabled(memory_policy)
    return enabled if parent_policy is None else bool(enabled and parent_policy.memory_enabled)


def _effective_skills_enabled(
    skill_policy: dict[str, Any],
    parent_policy: EffectiveOwnerPolicy | None,
) -> bool:
    """Skill 总闸：文件缺失视为开启（老 owner 兼容），子代理 and 继承父开关。"""
    enabled = bool(_dict_value(skill_policy).get("enabled", True))
    return enabled if parent_policy is None else bool(enabled and parent_policy.skills_enabled)


def network_disabled_tools(network_enabled: bool) -> frozenset[str]:
    return frozenset() if network_enabled else _NETWORK_TOOL_NAMES


def _is_resident_root_policy(policy, home):
    return (isinstance(policy, EffectiveOwnerPolicy)
            and policy._live_root_network == (policy.network_enabled, policy.network_egress)
            and policy.owner_id == getattr(home, "owner_id", None)
            and policy.owner_home == str(getattr(home, "owner_home_dir", "")))


def fixed_owner_disabled_tools(agent: object) -> set[str]:
    """显式禁用、父级上界始终保留，只有原根策略按网络开关生成的部分可重算。"""
    policy = getattr(agent, "owner_policy", None)
    disabled = set(getattr(policy, "disabled_tools", ()))
    if _is_resident_root_policy(policy, getattr(agent, "home_paths", None)):
        disabled.difference_update(policy._network_only_disabled)
    return disabled


def owner_policy_for_new_work(agent: object):
    """仅在新任务签发时取当前网络事实；返回的不可变上界与旧快照均不能再热扩大。"""
    policy = getattr(agent, "owner_policy", None)
    if not isinstance(policy, EffectiveOwnerPolicy):
        return policy
    enabled, egress = owner_network_scope(agent)
    disabled = fixed_owner_disabled_tools(agent)
    disabled.update(network_disabled_tools(enabled))
    return fast_replace(policy, network_enabled=enabled, network_egress=egress or policy.network_egress,
                        disabled_tools=tuple(sorted(disabled)), _live_root_network=None)


def owner_disk_usage(home: MyAgentHomePaths) -> OwnerDiskUsage:
    owner_root = home.owner_home_dir
    by_root: dict[str, int] = {}
    try:
        entries = tuple(owner_root.iterdir())
    except OSError:
        entries = ()
    for path in entries:
        if path.name == ".owner-quota.lock" or path.is_symlink():
            continue
        try:
            used = owner_logical_usage_bytes(path) if path.is_dir() else path.stat().st_size
        except (OSError, RuntimeError):
            used = 0
        by_root[str(path)] = max(0, int(used))
    return OwnerDiskUsage(total_bytes=sum(by_root.values()), by_root=by_root)


# LLM: 学习排除名单是 owner 级结构化数据，唯一权威位置是 memory_policy.json 的
#   learning_exclusions 列表（一个概念一个权威位置）：curator 读消息前按 channel_conversation_id
#   跳过名单会话；迁移工具只追加、不覆盖。文件缺失=没有排除；文件存在但读不动时返回读取错误，
#   由调用方决定 fail 行为（curator 侧 fail-closed：本轮不学任何会话）。
# 类用途: 保存一条学习排除会话的 channel_conversation_id 与出处。
@fast_frozen
@dataclass(frozen=True, slots=True)
class LearningExclusionEntry:
    channel_conversation_id: str
    reason: str = ""
    added_at: str = ""
    added_by: str = ""

    # 函数用途: 把一条排除条目转成 JSON 可序列化对象。
    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# LLM: 解析只认结构化字段；任何一条非法都整体作废（宁可 fail-closed 也不静默漏掉一条排除）。
# 函数用途: 读取 owner 的学习排除会话名单，返回 (条目, 读取错误)。
def read_learning_exclusions(
    home: MyAgentHomePaths,
) -> tuple[tuple[LearningExclusionEntry, ...], dict[str, object] | None]:
    report = read_json_object_report(
        home.owner_memory_policy_json,
        context="owner_policy.memory_policy",
    )
    if report.load_error is not None:
        return (), report.load_error
    raw = report.payload.get("learning_exclusions")
    if raw is None:
        return (), None
    if not isinstance(raw, list):
        return (), _learning_exclusions_invalid("learning_exclusions must be a list")
    entries: list[LearningExclusionEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            return (), _learning_exclusions_invalid("entry must be an object")
        conversation_id = str(item.get("channel_conversation_id") or "").strip()
        if not conversation_id:
            return (), _learning_exclusions_invalid("channel_conversation_id is required")
        entries.append(
            LearningExclusionEntry(
                channel_conversation_id=conversation_id,
                reason=str(item.get("reason") or "").strip(),
                added_at=str(item.get("added_at") or "").strip(),
                added_by=str(item.get("added_by") or "").strip(),
            )
        )
    return tuple(entries), None


# LLM: 名单修订号与名单同文件持久化：每次追加有新增就 +1，供晋升提交前记录「判定基于哪一版
#   名单」；缺失或非法按 0 处理（旧文件没有该字段）。
# 函数用途: 读取学习排除名单的修订号。
def read_learning_exclusions_revision(home: MyAgentHomePaths) -> int:
    report = read_json_object_report(
        home.owner_memory_policy_json,
        context="owner_policy.memory_policy",
    )
    if report.load_error is not None:
        return 0
    return _normalized_revision(report.payload)


# 函数用途: 解析 memory_policy 里的名单修订号，缺失/非法按 0。
def _normalized_revision(payload: dict[str, object]) -> int:
    try:
        return max(0, int(payload.get("learning_exclusions_revision") or 0))
    except (TypeError, ValueError):
        return 0


# LLM: 普通入口获取唯一 policy 锁；迁移已持该锁时走锁内版本，避免不可重入 flock 自死锁。
# 函数用途: 持 policy 锁幂等追加学习排除会话，返回新增条数。
def append_learning_exclusions(
    home: MyAgentHomePaths,
    entries: tuple[LearningExclusionEntry, ...],
) -> int:
    with locked_json_path(home.owner_memory_policy_json):
        return append_learning_exclusions_locked(home, entries)


# LLM: 调用方必须持 home 的 policy 锁；保留未知键与原名单，坏内容拒绝写入，新增才推进修订号。
# 函数用途: 在迁移外层 policy 临界区中原子追加排除名单，不重复取锁。
def append_learning_exclusions_locked(
    home: MyAgentHomePaths,
    entries: tuple[LearningExclusionEntry, ...],
) -> int:
    incoming = [item for item in entries if item.channel_conversation_id]
    if not incoming:
        return 0
    path = home.owner_memory_policy_json
    report = read_json_object_report(path, context="owner_policy.memory_policy")
    if report.load_error is not None:
        raise ValueError("memory policy is unreadable; refusing to append learning exclusions")
    payload = report.payload
    existing = _normalized_exclusions(payload)
    seen = {str(item.get("channel_conversation_id") or "").strip()
            for item in existing if isinstance(item, dict)}
    added = _extend_learning_exclusions(existing, incoming, seen)
    if added:
        payload["learning_exclusions"] = existing
        payload["learning_exclusions_revision"] = _normalized_revision(payload) + 1
        write_private_json_file_atomic_unlocked(path, payload)
    return added


# LLM: 名单字段只接受缺失（空表）或列表；其它类型直接拒绝，不静默覆盖已有条目。
# 函数用途: 读取并校验 memory_policy 里的 learning_exclusions 列表。
def _normalized_exclusions(payload: dict[str, object]) -> list[object]:
    raw = payload.get("learning_exclusions")
    if raw is None:
        return []
    if isinstance(raw, list):
        return list(raw)
    raise ValueError("learning_exclusions must be a list")


# LLM: 名单只追加不覆盖：按 channel_conversation_id 去重，重复条目跳过，写回由调用方在锁内完成。
# 函数用途: 把新名单条目追加到现有列表，返回实际新增条数。
def _extend_learning_exclusions(
    existing: list[object],
    incoming: list[LearningExclusionEntry],
    seen: set[str],
) -> int:
    added = 0
    for item in incoming:
        if item.channel_conversation_id in seen:
            continue
        seen.add(item.channel_conversation_id)
        existing.append(item.to_dict())
        added += 1
    return added


# LLM: 结构化错误只给稳定错误码和短说明，不夹带文件正文。
# 函数用途: 生成学习排除名单的解析错误。
def _learning_exclusions_invalid(detail: str) -> dict[str, object]:
    return {
        "context": "owner_policy.memory_policy.learning_exclusions",
        "error_code": "LEARNING_EXCLUSIONS_INVALID",
        "detail": detail,
    }


def _dict_value(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, (list, tuple, set)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    raw = str(value or "").strip()
    return (raw,) if raw else ()


def _positive_int(value: object, default: int) -> int:
    return positive_int(value, default=default) or default


# LLM: Most limits use zero as an ordinary lower bound, while disk quota uses zero as unlimited;
# callers must opt into that semantic so child inheritance cannot accidentally widen a parent cap.
# 函数用途: 合并当前 owner 与父 owner 的数字上限；磁盘模式下 0 表示不限制。
def _child_capped_limit(
    value: int,
    parent: int,
    *,
    zero_is_unlimited: bool = False,
) -> int:
    if parent <= 0:
        return value
    if zero_is_unlimited and value <= 0:
        return parent
    return min(value, parent)


def _child_capped_allowlist(value: tuple[str, ...], parent: tuple[str, ...]) -> tuple[str, ...]:
    if not parent:
        return value
    if not value:
        return parent
    allowed = set(parent)
    return tuple(item for item in value if item in allowed)


def _child_capped_access_mode(value: str, parent: str) -> str:
    ranks = {"restricted": 0, "workspace-write": 1, "full-access": 2}
    normalized = value if value in ranks else "workspace-write"
    parent_normalized = parent if parent in ranks else ""
    if not parent_normalized:
        return normalized
    if ranks[normalized] > ranks[parent_normalized]:
        return parent_normalized
    if parent_normalized == "full-access" and normalized == "full-access":
        return "workspace-write"
    return normalized


def _grant_payload(grant) -> dict[str, str]:
    return {
        "grant_id": str(grant.grant_id),
        "granted_to": str(grant.granted_to),
        "capability": str(grant.capability),
        "path_prefix": str(grant.path_prefix),
        "expires_at": str(grant.expires_at),
    }


def _read_owner_policy_bytes(path, *, root=None) -> bytes | None:
    """只读原策略叶子；坏链接和损坏内容不能变成一份空授权。"""
    path = Path(path)
    anchor = path.parent if root is None else Path(root)
    parts = path.relative_to(anchor).parts
    attempts = 5
    for attempt in range(attempts):
        try:
            return read_bytes_beneath(anchor, parts, max_bytes=1_048_576)
        except NoFollowPathError as error:
            # 只重读底层已核验的普通文件原子替换；链接、权限和其它路径错误仍立即失败。
            if not error.transient_open_race or attempt + 1 == attempts:
                raise
            time.sleep(0.001 * (attempt + 1))


def owner_policy_document_sha256(path) -> str:
    """将原文件字节绑定到后续 CAS；缺失必须显式匹配 absent。"""
    raw = _read_owner_policy_bytes(path)
    return 'absent' if raw is None else hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class OwnerPermissionsSnapshot:
    digest: str
    report: JsonObjectReadReport


class OwnerNetworkUpdateError(RuntimeError):
    def __init__(self, code: str, effect_outcome: str, *, digest: str = "") -> None:
        builtins.super(OwnerNetworkUpdateError, self).__init__(code)
        self.code = code
        self.effect_outcome = effect_outcome
        self.digest = digest


def _owner_policy_home(home_root: Path, owner_id: str):
    from .home_layout import home_paths
    from .owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    owner = resolve_owner_home(home_root, owner_identity_from_owner_id(owner_id))
    if owner.owner_id != owner_id:
        raise ValueError("owner_id must match the canonical record")
    directory = open_directory_beneath(owner.root, owner.home_dir.relative_to(owner.root).parts, require_dir_fd=True)
    os.close(directory)
    return home_paths_with_owner(home_paths(owner.root), owner)


def _read_permissions_snapshot_at(path, *, root=None):
    try:
        raw = _read_owner_policy_bytes(path, root=root)
    except NoFollowPathError as exc:
        code = "OWNER_PERMISSIONS_UNAVAILABLE" if exc.transient_open_race else "OWNER_PERMISSIONS_INVALID"
        return OwnerPermissionsSnapshot("", JsonObjectReadReport({}, _permissions_error(path, code)))
    except OSError:
        return OwnerPermissionsSnapshot("", JsonObjectReadReport({}, _permissions_error(path, "OWNER_PERMISSIONS_UNAVAILABLE")))
    except ValueError:
        return OwnerPermissionsSnapshot("", JsonObjectReadReport({}, _permissions_error(path, "OWNER_PERMISSIONS_INVALID")))
    if raw is None:
        return OwnerPermissionsSnapshot("absent", JsonObjectReadReport({}))
    return _permissions_snapshot_from_bytes(path, raw)


def _permissions_snapshot_from_bytes(path, raw):
    digest = hashlib.sha256(raw).hexdigest()
    from ..plugin_host.owner_context import reject_constant, unique_object

    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        return OwnerPermissionsSnapshot(digest, JsonObjectReadReport({}, _permissions_error(path, "OWNER_PERMISSIONS_INVALID")))
    return OwnerPermissionsSnapshot(digest, _validate_permissions_document(path, payload))


def read_owner_network_permissions(home_root: Path, owner_id: str):
    """原 owner 的有效根网络策略和 CAS 摘要来自同一份字节。"""
    home = _owner_policy_home(home_root, owner_id)
    snapshot = _read_permissions_snapshot_at(home.owner_permissions_json, root=home.root)
    if snapshot.report.load_error is not None:
        return snapshot, None
    return snapshot, _effective_network_egress(snapshot.report.payload, home, None)


def read_owner_network_authority(home_root: Path, owner_id: str) -> tuple[NetworkEgressPolicy | None, str]:
    """仅供可信持有者复核 root 权限。不存在的 owner 从不随读物化。"""
    try:
        snapshot, policy = read_owner_network_permissions(home_root, owner_id)
    except (OSError, TypeError, ValueError):
        return None, "OWNER_PERMISSIONS_UNAVAILABLE"
    if snapshot.report.load_error is not None:
        return None, str(snapshot.report.load_error["error_code"])
    if not _effective_network_enabled(snapshot.report.payload, None):
        return None, "NETWORK_DISABLED"
    return policy, ""


def _network_request_digest(enabled, egress):
    raw = json.dumps([enabled, egress], ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _network_intent_parts(owner_id):
    key = hashlib.sha256(owner_id.encode("utf-8")).hexdigest()
    return ("data", "egress-audit", "pending", key[:2], key + ".json")


def _publish_network_intent(root, parts, intent, append_audit):
    if not append_audit(intent):
        raise OwnerNetworkUpdateError("EGRESS_AUDIT_UNAVAILABLE", "committed", digest=intent["new_sha256"])
    try:
        unlink_file_beneath(root, parts)
    except OSError as exc:
        # 已记审计，留下的意图仍可用同一个 operation_id 幂等清理。
        raise OwnerNetworkUpdateError("EGRESS_AUDIT_CLEANUP_UNAVAILABLE", "committed",
                                      digest=intent["new_sha256"]) from exc


def _load_network_intent(root, parts, owner_id, digest):
    try:
        raw = read_bytes_beneath(root, parts, max_bytes=1_048_576)
        if raw is None:
            return None
        from ..plugin_host.owner_context import reject_constant, unique_object

        intent = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
        expected = {"operation_id", "owner_id", "actor_owner_id", "old_sha256", "new_sha256",
                    "request_sha256", "network_enabled", "policy_mode"}
        if (type(intent) is not dict or set(intent) != expected or intent.get("owner_id") != owner_id
                or type(intent.get("network_enabled")) is not bool
                or any(type(value) is not str for key, value in intent.items() if key != "network_enabled")):
            raise ValueError("invalid network audit intent")
        return intent
    except (OSError, ValueError, RecursionError) as exc:
        raise OwnerNetworkUpdateError("EGRESS_AUDIT_RECOVERY_UNKNOWN", "unknown", digest=digest) from exc


def cas_update_owner_network_permissions(home_root: Path, owner_id: str, *, expected_sha256: str,
                                         enabled: bool, egress: object, actor_owner_id: str,
                                         append_audit, verify_owner, deadline_s: float | None = None):
    """在原权限文件锁下串行处理 CAS、审计意图与幂等恢复。"""
    from .owner_policy_seed_payloads import default_permissions_payload

    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    validate_network_egress(egress)
    home = _owner_policy_home(home_root, owner_id)
    path = home.owner_permissions_json
    parts = _network_intent_parts(owner_id)
    request_digest = _network_request_digest(enabled, egress)
    try:
        with locked_json_path(path, deadline_s=deadline_s):
            verify_owner()
            home = _owner_policy_home(home_root, owner_id)
            before = _read_permissions_snapshot_at(home.owner_permissions_json, root=home.root)
            if not before.digest:
                raise OwnerNetworkUpdateError(str(before.report.load_error["error_code"]), "not_started")
            intent = _load_network_intent(home.root, parts, owner_id, before.digest)
            if intent is not None:
                matches_retry = (intent["old_sha256"] == expected_sha256 and intent["actor_owner_id"] == actor_owner_id
                                 and intent["request_sha256"] == request_digest)
                if before.digest == intent["new_sha256"]:
                    if not matches_retry and before.digest != expected_sha256:
                        raise OwnerNetworkUpdateError("OWNER_PERMISSIONS_CONFLICT", "not_started", digest=before.digest)
                    _publish_network_intent(home.root, parts, intent, append_audit)
                    if matches_retry:
                        return before, False, True
                elif before.digest == intent["old_sha256"]:
                    unlink_file_beneath(home.root, parts)
                else:
                    raise OwnerNetworkUpdateError("EGRESS_AUDIT_RECOVERY_UNKNOWN", "unknown", digest=before.digest)
            if before.digest != expected_sha256:
                raise OwnerNetworkUpdateError("OWNER_PERMISSIONS_CONFLICT", "not_started", digest=before.digest)
            if before.report.load_error is not None:
                raise OwnerNetworkUpdateError("OWNER_PERMISSIONS_INVALID", "not_started", digest=before.digest)
            payload = dict(before.report.payload) if before.digest != "absent" else default_permissions_payload()
            network = {**payload["network"], "enabled": enabled}
            if egress is None:
                network.pop("egress", None)
            else:
                network["egress"] = egress
            if before.digest != "absent" and network == payload["network"]:
                return before, False, False
            payload["network"] = network
            encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
            if len(encoded) > 1_048_576:
                raise ValueError("resulting permissions document exceeds the read limit")
            after = _permissions_snapshot_from_bytes(path, encoded)
            intent = {"operation_id": uuid4().hex, "owner_id": owner_id, "actor_owner_id": actor_owner_id,
                      "old_sha256": before.digest, "new_sha256": after.digest, "request_sha256": request_digest,
                      "network_enabled": enabled,
                      "policy_mode": _effective_network_egress(payload, home, None).mode}
            try:
                write_bytes_atomic_beneath(home.root, parts, hot_json.dumps(intent, sort_keys=True).encode("utf-8"))
            except OSError as exc:
                raise OwnerNetworkUpdateError("EGRESS_AUDIT_INTENT_UNAVAILABLE", "not_started",
                                              digest=before.digest) from exc
            try:
                write_bytes_atomic_beneath(home.root, path.relative_to(home.root).parts, encoded)
            except OSError as exc:
                observed = _read_permissions_snapshot_at(home.owner_permissions_json, root=home.root).digest
                effect = ("committed" if observed == after.digest else
                          "not_started" if observed == before.digest else "unknown")
                # 即使 replace 后同步失败，意图仍可从同一摘要进行审计恢复。
                raise OwnerNetworkUpdateError("OWNER_PERMISSIONS_WRITE_UNCERTAIN", effect, digest=observed) from exc
            _publish_network_intent(home.root, parts, intent, append_audit)
            return after, True, False
    except BlockingIOError as exc:
        raise OwnerNetworkUpdateError("OWNER_PERMISSIONS_BUSY", "not_started") from exc


def cas_update_owner_policy_disabled_list(path, field, names, visible, *, expected_sha256, schema_version) -> bool:
    """在原策略锁内重读并只改名单，保留其它字段，不吞并发写入。"""
    path = Path(path)
    names = tuple(str(name).strip() for name in names if str(name).strip())
    if not names or type(visible) is not bool or type(expected_sha256) is not str or not field or not schema_version:
        raise ValueError('invalid disabled-list update')
    with locked_json_path(path):
        raw = _read_owner_policy_bytes(path)
        current = 'absent' if raw is None else hashlib.sha256(raw).hexdigest()
        if current != expected_sha256:
            return False
        try:
            payload = {} if raw is None else json.loads(raw)
        except (ValueError, TypeError) as error:
            raise ValueError('policy document is not readable JSON') from error
        if not isinstance(payload, dict):
            raise ValueError('policy document must be an object')
        values = payload.get(field, [])
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError('policy disabled list must be a list of strings')
        # 读取端会去首尾空白；删除也按同一成员关系匹配，但不重写无关旧值。
        updated = {value for value in values if value.strip() not in set(names)}
        if not visible:
            updated.add(names[0])
        payload[field] = sorted(updated)
        if raw is None:
            payload['schema_version'] = schema_version
        write_private_json_file_atomic_unlocked(path, payload)
        return True


def cas_update_owner_tool_policy_disabled_tools(home, tool_id, visible, *, expected_sha256) -> bool:
    """工具可见性只有原 tool_policy.disabled_tools 一份权威。"""
    return cas_update_owner_policy_disabled_list(home.owner_tool_policy_json, 'disabled_tools', (tool_id,), visible,
        expected_sha256=expected_sha256, schema_version='tool-policy.v1')


def cas_update_owner_skill_policy_disabled_skills(home, skill_name, aliases, visible, *, expected_sha256) -> bool:
    """恢复技能时一起删除原策略支持的别名，不能另存可见性状态。"""
    return cas_update_owner_policy_disabled_list(home.owner_skill_policy_json, 'disabled_skills',
        (skill_name, *aliases), visible, expected_sha256=expected_sha256, schema_version='skill-policy.v1')


__all__ = [
    "EffectiveOwnerPolicy",
    "LearningExclusionEntry",
    "OwnerDiskUsage",
    "OwnerPolicyBundle",
    "OwnerPolicyBundleReport",
    "append_learning_exclusions",
    "cas_update_owner_policy_disabled_list",
    "cas_update_owner_skill_policy_disabled_skills",
    "cas_update_owner_tool_policy_disabled_tools",
    "fixed_owner_disabled_tools",
    "network_disabled_tools",
    "owner_policy_document_sha256",
    "owner_policy_for_new_work",
    "owner_disk_usage",
    "owner_egress_record",
    "owner_network_scope",
    "read_learning_exclusions",
    "read_owner_policy_bundle",
    "read_owner_policy_bundle_report",
    "resolve_effective_owner_policy",
]
