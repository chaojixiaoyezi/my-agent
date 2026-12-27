# LLM: Owner 权限只读原策略事实；存在但坏/不可读权限不得回退成网络开启，缺失仍沿原初始化合同，不自动修复。
# 模块用途: 合并用户、父级与临时授权策略，保留读取诊断并让失效网络授权安全关闭。
from __future__ import annotations

import base64
import builtins
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from collections.abc import MutableMapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..common import hot_json, step_looks
from ..common.directory_lock import locked_private_directory
from ..common.fast_dataclass import fast_frozen, fast_replace
from ..common.json_io import (
    JsonObjectReadReport,
    locked_json_path,
    read_json_object_once_per_step,
    read_json_object_report,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    list_names_beneath,
    open_directory_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)
from ..common.settled_files import settled_bytes
from ..common.value_parsing import positive_int
from ..contracts.gates.network_safety import (
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    cap_network_egress,
    resolve_network_egress_policy,
    validate_network_egress,
)
from ..conversation.business_access import BusinessError
from ..settings.defaults import config_value_or_default
from ..settings.netns_egress_config import netns_config_record
from ..user_space.owner_quota import OwnerQuotaChange, owner_quota_enforcer_from_policy
from .home_layout import MyAgentHomePaths
from .owner_access import is_local_admin_owner
from .owner_quota import (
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
def read_owner_policy_bundle_report(home: MyAgentHomePaths, *, live_permissions: bool = False) -> OwnerPolicyBundleReport:
    permissions = _read_permissions_snapshot_at(home.owner_permissions_json, once_per_step=not live_permissions).report
    quota = read_owner_quota_policy_report(home.owner_quota_json, once_per_step=True)
    retention = read_json_object_once_per_step(home.owner_retention_json, context="owner_policy.retention")
    memory_policy = read_json_object_once_per_step(home.owner_memory_policy_json, context="owner_policy.memory_policy")
    skill_policy = read_json_object_once_per_step(home.owner_skill_policy_json, context="owner_policy.skill_policy")
    tool_policy = read_json_object_once_per_step(home.owner_tool_policy_json, context="owner_policy.tool_policy")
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
    # 正在执行的工具也会经此入口核对权限，管理员可能在另一个线程刚刚撤权。
    report = read_owner_policy_bundle_report(home, live_permissions=True)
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
        active_grants=step_looks.once(
            ("active grants", str(home.owner_temporary_grants_dir)),
            lambda: tuple(_grant_payload(grant) for grant in list_temporary_grants(home, status="active"))),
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
    report = _read_permissions_snapshot_at(permissions_path).report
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
    report = read_json_object_once_per_step(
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


# 函数用途: 没变过就用上次逐级核对过的内容；名字不在时，到底是真没有还是上级目录被换成了链接，由逐级核对的读法回答。
def _checked_policy_bytes(path, anchor, parts) -> bytes | None:
    def read(_name):
        return read_bytes_beneath(anchor, parts, max_bytes=1_048_576)

    try:
        step_looks.require_owner_directory(path.parent)
        return settled_bytes(path, read, checked=True)
    except FileNotFoundError:
        return read(path)


def _read_owner_policy_bytes(path, *, root=None) -> bytes | None:
    """只读原策略叶子；坏链接和损坏内容不能变成一份空授权。"""
    path = Path(path)
    anchor = path.parent if root is None else Path(root)
    parts = path.relative_to(anchor).parts
    attempts = 5
    for attempt in range(attempts):
        try:  # measured: 次数和等待沿用发布版（最多 5 次，每次 1～4 毫秒），这里只换了读法
            return _checked_policy_bytes(path, anchor, parts)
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


# LLM: 联网授权是执行前当场核对的：工具跑到一半时撤回，下一次核对就要看得见，所以每次都现看，不用这一步里记下的那一眼。
#   文件没变过时只多一次 lstat，不再打开。
def _read_permissions_snapshot_at(path, *, root=None, once_per_step=False):
    def read():
        return _read_owner_policy_bytes(path, root=root)

    try:
        raw = step_looks.file_look(path, ("policy", root), read) if once_per_step else read()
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
    home = step_looks.once(("policy home", str(home_root), owner_id), lambda: _owner_policy_home(home_root, owner_id))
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
            finally:
                step_looks.forget_all()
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
    "OwnerPolicyBundle",
    "OwnerPolicyBundleReport",
    "cas_update_owner_policy_disabled_list",
    "cas_update_owner_skill_policy_disabled_skills",
    "cas_update_owner_tool_policy_disabled_tools",
    "fixed_owner_disabled_tools",
    "network_disabled_tools",
    "owner_policy_document_sha256",
    "owner_policy_for_new_work",
    "owner_egress_record",
    "owner_network_scope",
    "read_learning_exclusions",
    "read_owner_policy_bundle",
    "read_owner_policy_bundle_report",
    "resolve_effective_owner_policy",
]


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


# LLM: 拷贝只在单个被访问的值上执行，不复制整个历史集合。
# 函数用途: 隔离原地变更前的值和返回值。
def copy_value(value):
    return json.loads(encode(value))


# LLM: owner、集合、行种类和原始 key 同时封存在行内；文件名只用摘要，不接受路径片段。
# 类用途: 通过 no-follow 私有文件实现逐键历史行与不可改写的回执唯一键。
class HistoryRows:
    # LLM: 不执行 I/O；可信 Store 先验证 collection，并持有原 quota/目录锁再写。
    # 函数用途: 绑定一个 owner 集合的行位置。
    def __init__(self, home, owner, collection):
        self.home, self.owner, self.collection = home, owner, collection
        self.base = ('data', 'business_v13', 'history', collection)

    # LLM: hash 只用于文件定位，身份仍须从行封套核对。
    # 函数用途: 为记录、回执或审计的原始键生成单个叶子名称。
    def parts(self, kind, key):
        if kind not in {'records', 'receipts', 'metadata'} or type(key) is not str or not key:
            raise BusinessError('STORE_UNAVAILABLE')
        return (*self.base, kind, hashlib.sha256(key.encode('utf-8')).hexdigest() + '.json')

    # LLM: 只看集合历史根的固定子目录与迁移标记，不枚举永久行。
    # 函数用途: 缺失快照时辨别已有库，避免回执仍在却重置修订。
    def has_history(self):
        return bool(list_names_beneath(self.home, self.base)) or read_bytes_beneath(
            self.home, ('data', 'business_v13', '.migrate-' + self.collection + '.json')) is not None

    # LLM: 解码边界不容忍 owner/key 换代、损坏封套或非 JSON 字典记录；None 是删除墓碑。
    # 函数用途: 核对逐键行的身份和值。
    def decode(self, raw, kind, key=None):
        try:
            row = json.loads(raw)
            if (type(row) is not dict or set(row) != {'schema', 'owner', 'collection', 'kind', 'key', 'value'}
                    or row['schema'] != 'business-v13-row.v1' or row['owner'] != self.owner
                    or row['collection'] != self.collection or row['kind'] != kind
                    or type(row['key']) is not str or not row['key']
                    or key is not None and row['key'] != key
                    or row['value'] is not None and type(row['value']) is not dict):
                raise ValueError('row identity')
            if kind == 'metadata' and type(row['value']) is not dict:
                raise ValueError('metadata fact')
            if kind == 'receipts':
                value = row['value']
                if (type(value) is not dict or set(value) != {'fingerprint', 'result'}
                        or type(value['result']) is not dict or type(value['fingerprint']) is not str
                        or re.fullmatch(r'[0-9a-f]{64}', value['fingerprint']) is None):
                    raise ValueError('receipt')
            return row
        except (ValueError, TypeError, KeyError) as error:
            raise BusinessError('STORE_UNAVAILABLE') from error

    # LLM: 缺失返回 None；坏行和跨 owner 行不能变成不存在。
    # 函数用途: 按准确原始键读取一条历史记录或回执。
    def get(self, kind, key):
        raw = read_bytes_beneath(self.home, self.parts(kind, key))
        return None if raw is None else self.decode(raw, kind, key)['value']

    # LLM: 返回完整写入计划给原 quota；回执唯一约束在同一目录锁中检查，绝不覆盖不同的证明。
    # 函数用途: 编码单个行的幂等物化内容。
    def payload(self, kind, key, value):
        if kind in {'receipts', 'metadata'}:
            previous = self.get(kind, key)
            if previous is not None and previous != value:
                raise BusinessError('STORE_UNAVAILABLE')
        raw = encode({'schema': 'business-v13-row.v1', 'owner': self.owner,
                      'collection': self.collection, 'kind': kind, 'key': key, 'value': value})
        self.decode(raw, kind, key)
        return self.parts(kind, key), raw

    # LLM: 仅显式 list/整体替换才枚举；只排除原 no-follow 协议精确临时名，其余异常项仍拒绝。
    # 函数用途: 读取正式记录，避免中断遗留或并发候选文件阻断恢复后的列表。
    def items(self):
        result = {}
        for name in list_names_beneath(self.home, (*self.base, 'records')):
            if re.fullmatch(r'\.[0-9a-f]{64}\.json\.tmp-[0-9a-f]{32}', name) is not None:
                continue
            if re.fullmatch(r'[0-9a-f]{64}\.json', name) is None:
                raise BusinessError('STORE_UNAVAILABLE')
            raw = read_bytes_beneath(self.home, (*self.base, 'records', name))
            if raw is None:
                raise BusinessError('HOST_NOT_READY')
            row = self.decode(raw, 'records')
            if self.parts('records', row['key'])[-1] != name:
                raise BusinessError('STORE_UNAVAILABLE')
            if row['value'] is not None:
                result[row['key']] = row['value']
        return result


# LLM: 只保存本事务访问过的键及其 before 值；values/get 返回的字典原地编辑仍会参与 delta。
# 类用途: 为原 mutate(dict) 协议提供惰性可变映射，不改变调用者签名。
class TouchedRows(MutableMapping):
    # LLM: overlay 是同一 journal 已提交的增量；读阶段不运行物化。
    # 函数用途: 绑定行后端及可选日志覆盖值。
    def __init__(self, rows, *, overlay=None):
        self.rows = rows
        self.cache = {} if overlay is None else copy_value(overlay)
        self.before = {key: copy_value(value) for key, value in self.cache.items()}
        self.enumerated = False

    # LLM: 每个键至多从后端加载一次，缺失也缓存；初值与可变字典不共享。
    # 函数用途: 读取并记住一个目标的变更前状态。
    def _load(self, key):
        if type(key) is not str or not key:
            raise BusinessError('DOMAIN_RESULT_INVALID')
        if key not in self.cache:
            value = self.rows.get('records', key)
            self.cache[key] = value
            self.before[key] = copy_value(value)

    # LLM: MutableMapping 的 get 也走这里；None 墓碑对调用方就是缺失键。
    # 函数用途: 返回可原地编辑的单个记录字典。
    def __getitem__(self, key):
        self._load(key)
        if self.cache[key] is None:
            raise KeyError(key)
        return self.cache[key]

    # LLM: 记录只能是 JSON 字典；提交前仍由原 Store 再次严格序列化。
    # 函数用途: 捕获插入或替换的目标记录。
    def __setitem__(self, key, value):
        if type(value) is not dict:
            raise BusinessError('DOMAIN_RESULT_INVALID')
        self._load(key)
        self.cache[key] = value

    # LLM: 删除保留墓碑直到 journal 物化，以免中断后重新出现旧值。
    # 函数用途: 捕获已有记录的删除操作。
    def __delitem__(self, key):
        self[key]
        self.cache[key] = None

    # LLM: 只有调用者明确遍历映射时读取所有记录；不把这一步混入单条更新。
    # 函数用途: 实现原 dict 的遍历协议并保留逐键 before。
    def __iter__(self):
        if not self.enumerated:
            for key, value in self.rows.items().items():
                if key not in self.cache:
                    self.cache[key], self.before[key] = value, copy_value(value)
            self.enumerated = True
        return iter([key for key, value in self.cache.items() if value is not None])

    # LLM: len 属于显式整体访问；不用于热路径的隐式真假检查。
    # 函数用途: 返回现存记录数量。
    def __len__(self):
        return sum(1 for _key in self)

    # LLM: 比较范围严格限于 cache，不扫描全部原始文件。
    # 函数用途: 返回本事务插入、删除或原地编辑的键和值。
    def delta(self):
        return {key: copy_value(value) for key, value in self.cache.items() if self.before[key] != value}


_CURSOR_KEY = os.urandom(32)


def discard_pending_candidates(root, payloads, admission):
    parents = {}
    for parts, _raw in payloads:
        parents.setdefault(parts[:-1], set()).add(parts[-1])
    candidates = []
    for parent, leaves in parents.items():
        for name in list_names_beneath(root, parent):
            match = re.fullmatch(r'\.(.+)\.tmp-[0-9a-f]{32}', name)
            if match is not None and match.group(1) in leaves:
                candidates.append((*parent, name))
    if candidates:
        admission.check([OwnerQuotaChange(root.joinpath(*parts), final_size=None) for parts in candidates])
        for parts in candidates:
            unlink_file_beneath(root, parts)


def v13_digest(value):
    # 幂等指纹使用紧凑 JSON，不包含持久化行尾的换行符。
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# LLM: 严格 JSON 同时拒绝不可序列化结果和非有限数字。
# 函数用途: 生成稳定的私有 JSON 字节，用于指纹和原子写。
def _encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


# LLM: 不把可变的调用方字典暴露为持久状态或回执引用。
# 函数用途: 复制纯 JSON 值。
def _copy(value):
    return json.loads(_encode(value))


# LLM: 根仅由可信组合根传入；路径推导不等于授权。
# 函数用途: 从规范 owner 路径推导编号，非规范测试根使用目录名。
def _owner_id(owner_home):
    path = Path(owner_home)
    if path.parent.name == 'local' and path.parent.parent.name == 'owners':
        return 'local/' + path.name
    if (path.parent.name in ('users', 'groups') and path.parents[2].name == 'providers'
            and path.parents[3].name == 'owners'):
        return '/'.join(path.parts[-4:])
    return path.name


# LLM: 时间来自注入时钟，统一输出可排序的 UTC 时间。
# 函数用途: 把 epoch 秒转为审计时间。
def _timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


# LLM: 绑定范围、修订、筛选和可见行；游标内容不授予访问权限。
# 函数用途: 在进程内跨 Store 实例安全分页，拒绝篡改或过期游标。
def _page_rows(rows, binding_context, *, cursor=None, limit=50):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BusinessError('INVALID_SCHEMA')
    binding = hashlib.sha256(_encode(binding_context)).hexdigest()
    position = 0
    if cursor is not None:
        try:
            if type(cursor) is not str or len(cursor) > 4096:
                raise ValueError('cursor')
            token = json.loads(base64.b64decode(cursor.encode('ascii'), altchars=b'-_', validate=True))
            if (type(token) is not dict or set(token) != {'binding', 'position', 'signature'}
                    or token['binding'] != binding or type(token['position']) is not int
                    or not 0 <= token['position'] <= len(rows) or type(token['signature']) is not str):
                raise ValueError('cursor')
            signature = hmac.digest(_CURSOR_KEY, _encode([binding, token['position']]), 'sha256').hex()
            if not hmac.compare_digest(signature, token['signature']):
                raise ValueError('cursor')
            position = token['position']
        except (ValueError, UnicodeError, TypeError, KeyError) as error:
            raise BusinessError('CURSOR_EXPIRED') from error
    end = min(position + limit, len(rows))
    next_cursor = None
    if end < len(rows):
        signature = hmac.digest(_CURSOR_KEY, _encode([binding, end]), 'sha256').hex()
        next_cursor = base64.urlsafe_b64encode(_encode(
            {'binding': binding, 'position': end, 'signature': signature})).decode('ascii')
    return {'items': _copy(rows[position:end]), 'next_cursor': next_cursor,
            'coverage': 'partial' if next_cursor else 'complete'}


class OwnerServiceStore:
    """宿主显式绑定 owner；transaction 的 CAS 针对整个集合修订。"""

    # LLM: 构造仅绑定位置和实时末核回调，不读盘或写盘。
    # 函数用途: 创建 owner 存储句柄。
    def __init__(self, owner_home, *, owner_id=None, subject_id='host', action='',
                 clock=time.time, authorize=None):
        self.owner_home = Path(os.path.abspath(owner_home))
        self.owner_id = _owner_id(self.owner_home) if owner_id is None else owner_id
        if (type(self.owner_id) is not str or not self.owner_id or type(subject_id) is not str
                or not subject_id or not callable(clock) or (authorize is not None and not callable(authorize))):
            raise BusinessError('ACTOR_REQUIRED')
        self.subject_id, self.action = subject_id, action
        self.clock, self.authorize = clock, authorize
        self._readonly = False

    # LLM: 跨 owner 只读句柄没有准入、锁或回执写入路径。
    # 函数用途: 创建拒绝所有写操作的存储句柄。
    @classmethod
    def read_only(cls, owner_home):
        store = cls(owner_home)
        store._readonly = True
        return store

    # LLM: 主体与集合 scope 在操作时核，不只在工厂构造时核。
    # 函数用途: 验证集合名和注册 scope，阻止路径穿越或选错 home。
    def _collection(self, collection):
        if type(collection) is not str or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', collection) is None:
            raise BusinessError('INVALID_SCHEMA')
        return ('data', 'business_v13', collection + '.json')

    # LLM: 缺失元数据必须与已有历史区别；读者采样journal后核缺失，写者在锁内立即核验。
    # 函数用途: 读取校验集合状态，拒绝把损坏库重置成空库。
    def _read_file(self, collection, *, allow_missing=False):
        raw = read_bytes_beneath(self.owner_home, ('data', 'business_v13', collection + '.json'))
        if raw is None:
            if not allow_missing and self._rows(collection).has_history():
                raise BusinessError('STORE_UNAVAILABLE')
            return {'schema_version': 'business-v13.v1', 'owner_id': self.owner_id,
                    'collection': collection, 'revision': 0, 'records': {}, 'receipts': {},
                    **({'_missing_snapshot': True} if allow_missing else {})}
        try:
            state = json.loads(raw)
            self._validate_state(state, collection)
            return state
        except (ValueError, TypeError, KeyError) as error:
            raise BusinessError('STORE_UNAVAILABLE') from error

    # LLM: 持久边界同时校验旧快照与新行日志；业务 schema 仍由拥有集合的分片维护。
    # 函数用途: 检查状态、增量删除标记与回执结构。
    def _validate_state(self, state, collection):
        if (type(state) is not dict or state.get('schema_version') != 'business-v13.v1'
                or state.get('owner_id') != self.owner_id or state.get('collection') != collection
                or type(state.get('revision')) is not int or state['revision'] < 0
                or type(state.get('records')) is not dict or type(state.get('receipts')) is not dict
                or any(type(k) is not str or not k or type(v) is not dict for k, v in state['records'].items())):
            raise ValueError('state')
        if ('history_rows' in state and type(state['history_rows']) is not bool
                or 'deleted_records' in state and (type(state['deleted_records']) is not list
                    or any(type(key) is not str or not key for key in state['deleted_records']))):
            raise ValueError('row state')
        if 'metadata' in state and type(state['metadata']) is not dict:
            raise ValueError('metadata')
        if 'metadata_facts' in state and (type(state['metadata_facts']) is not dict
                or any(type(key) is not str or not key or type(value) is not dict
                       for key, value in state['metadata_facts'].items())):
            raise ValueError('metadata facts')
        for key, receipt in state['receipts'].items():
            if (type(key) is not str or re.fullmatch(r'[0-9a-f]{64}', key) is None or type(receipt) is not dict
                    or set(receipt) != {'fingerprint', 'result'} or type(receipt['result']) is not dict
                    or type(receipt['fingerprint']) is not str
                    or re.fullmatch(r'[0-9a-f]{64}', receipt['fingerprint']) is None):
                raise ValueError('receipt')

    # LLM: 永久运行及审计按键物化；其它自然有界实体仍保留小快照。
    # 函数用途: 判断哪些集合使用惰性目标记录。
    def _incremental(self, collection):
        return collection in {'script_runs', 'async_jobs', 'audit_log'}

    # LLM: 调用方已经核验集合 scope，行封套再次绑定准确 owner。
    # 函数用途: 获取没有持久连接的逐键历史后端。
    def _rows(self, collection):
        return HistoryRows(self.owner_home, self.owner_id, collection)

    # LLM: 新格式元数据不携带永久回执；记录增量只存在于同一 transaction journal。
    # 函数用途: 从已提交的日志状态生成有界物化快照。
    def _snapshot(self, state):
        return {key: value for key, value in state.items() if key not in {'deleted_records', 'metadata_facts'}} | {
            'history_rows': True, 'receipts': {},
            'records': {} if self._incremental(state['collection']) else state['records']}

    # LLM: 只在 quota→目录锁内迁移；内部审计路径不走公开 scope 检查，每批先准入再 checkpoint。
    # 函数用途: 可中断续传地迁移旧回执和永久记录，保留原指纹、修订及全部证明。
    def _prepare(self, collection, admission):
        state = self._read_file(collection)
        if state.get('history_rows') is True and not state['receipts']:
            return state
        entries = [('receipts', key, value) for key, value in sorted(state['receipts'].items())]
        if self._incremental(collection):
            entries.extend(('records', key, value) for key, value in sorted(state['records'].items()))
        if entries:
            rows = self._rows(collection)
            checkpoint = ('data', 'business_v13', '.migrate-' + collection + '.json')
            digest = hashlib.sha256(_encode(state)).hexdigest()
            raw = read_bytes_beneath(self.owner_home, checkpoint)
            offset = 0
            if raw is not None:
                try:
                    saved = json.loads(raw)
                    if (type(saved) is not dict or saved.get('owner_id') != self.owner_id
                            or saved.get('source_digest') != digest or type(saved.get('offset')) is not int
                            or not 0 <= saved['offset'] <= len(entries)):
                        raise ValueError('checkpoint')
                    offset = saved['offset']
                except (ValueError, TypeError, KeyError) as error:
                    raise BusinessError('STORE_UNAVAILABLE') from error
            for start in range(0, len(entries), 256):
                end = min(start + 256, len(entries))
                payloads = []
                for position in range(start, end):
                    kind, key, value = entries[position]
                    if position < offset:
                        existing = rows.get(kind, key)
                        if existing == value:
                            continue
                        if existing is not None:
                            raise BusinessError('STORE_UNAVAILABLE')
                    payloads.append(rows.payload(kind, key, value))
                if not payloads:
                    continue
                payloads.append((checkpoint, _encode({'owner_id': self.owner_id,
                    'source_digest': digest, 'offset': max(offset, end)})))
                self._write_payloads(payloads, admission)
        # 新空集合无需先写元数据；有旧内容才做最后切换，避免改变首次 journal 提交语义。
        snapshot = self._snapshot(state)
        if entries:
            path = ('data', 'business_v13', collection + '.json')
            self._write_payloads([(path, _encode(snapshot))], admission)
        return snapshot

    # LLM: 精确回收已校验旧源/日志的目标候选后再检查配额；不把候选当作已提交事实。
    # 函数用途: 按同一个准入上下文恢复并写入有界物化批次。
    def _write_payloads(self, payloads, admission):
        discard_pending_candidates(self.owner_home, payloads, admission)
        admission.check([OwnerQuotaChange(self.owner_home.joinpath(*path), final_size=len(raw))
                         for path, raw in payloads])
        for path, raw in payloads:
            write_bytes_atomic_beneath(self.owner_home, path, raw)

    # LLM: 兼容旧全快照 journal；新 journal 只物化本笔回执、记录 delta 和审计行。
    # 函数用途: 生成一次提交的全部可幂等滚前写入，不增加第二个提交点。
    def _materialized(self, pending):
        payloads = []
        for collection, state in (*sorted(pending['states'].items()), ('audit_log', pending['audit'])):
            path = ('data', 'business_v13', collection + '.json')
            if state.get('history_rows') is not True:
                payloads.append((path, _encode(state)))
                continue
            rows = self._rows(collection)
            payloads.extend(rows.payload('receipts', key, value) for key, value in state['receipts'].items())
            payloads.extend(rows.payload('metadata', key, value) for key, value in state.get('metadata_facts', {}).items())
            if self._incremental(collection):
                payloads.extend(rows.payload('records', key, value) for key, value in state['records'].items())
                payloads.extend(rows.payload('records', key, None) for key in state.get('deleted_records', []))
            payloads.append((path, _encode(self._snapshot(state))))
        return payloads

    # LLM: 日志是唯一跨文件提交点，读取只投影，不执行恢复写入。
    # 函数用途: 读取未完成物化的已提交集合与审计快照。
    def _pending(self):
        # 读取不持锁：并发提交原子替换日志时 open 可能撞上换名窗口（transient_open_race），有界重读；非瞬态照常上抛。
        for attempt in range(3):
            try:
                raw = read_bytes_beneath(self.owner_home, ('data', 'business_v13', '.transaction.json'))
                break
            except NoFollowPathError as error:
                if not error.transient_open_race or attempt == 2:
                    raise
        if raw is None:
            return {}
        try:
            pending = json.loads(raw)
            if pending == {}:
                return {}
            if type(pending) is not dict:
                raise ValueError('journal')
            # 旧单集合提交点沿同一日志读取，不产生第二份权威。
            if set(pending) == {'collection', 'state', 'audit'}:
                pending = {'states': {pending['collection']: pending['state']}, 'audit': pending['audit']}
            if (set(pending) != {'states', 'audit'} or type(pending['states']) is not dict
                    or not pending['states']):
                raise ValueError('journal')
            for collection, state in pending['states'].items():
                if (type(collection) is not str or collection == 'audit_log'
                        or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', collection) is None):
                    raise ValueError('journal')
                self._validate_state(state, collection)
            self._validate_state(pending['audit'], 'audit_log')
            return pending
        except (ValueError, TypeError, KeyError) as error:
            raise BusinessError('STORE_UNAVAILABLE') from error

    # LLM: 前后读取同一个提交点；历史映射只加载实际访问的目标，日志覆盖仍是唯一已提交视图。
    # 函数用途: 取得包含未完成物化日志的逻辑集合状态，不恢复写盘。
    def _read(self, collection):
        self._collection(collection)
        for attempt in range(3):
            before = self._pending()
            state = self._read_file(collection, allow_missing=True)
            after = self._pending()
            if before == after:
                if after:
                    state = after['audit'] if collection == 'audit_log' else after['states'].get(collection, state)
                if state.pop('_missing_snapshot', False) and self._rows(collection).has_history():
                    raise BusinessError('STORE_UNAVAILABLE')
                if state.get('history_rows') is True and self._incremental(collection):
                    overlay = dict(state['records'])
                    overlay.update(dict.fromkeys(state.get('deleted_records', [])))
                    state = {**state, 'records': TouchedRows(self._rows(collection), overlay=overlay)}
                return state
        raise BusinessError('HOST_NOT_READY')

    # LLM: 回调由可信组合根绑定，每次提交前重查实时权限。
    # 函数用途: 执行可选的写入末核，拒绝失效授权。
    def _authorize(self):
        if self.authorize is not None and self.authorize() is not True:
            raise BusinessError('CAPABILITY_DENIED')

    # LLM: 固定journal叶子的未发布候选可在同锁内回收；只有校验通过的正式日志允许滚前。
    # 函数用途: 回收发布前孤儿并恢复上一笔提交，不重做mutate或豁免quota。
    def _recover(self, admission):
        pending = self._pending()
        journal = ('data', 'business_v13', '.transaction.json')
        discard_pending_candidates(self.owner_home, [(journal, b'')], admission)
        if not pending:
            return
        payloads = self._materialized(pending)
        self._write_payloads(payloads, admission)
        self._write_payloads([(journal, _encode({}))], admission)

    # LLM: 幂等键按主体和动作隔离，参数摘要与 CAS 都参与指纹；第一次响应和回执分别复制。
    # 函数用途: 同笔提交记录、可选集合元数据及回执；元数据不另建提交点或永久回执副本。
    def transaction(self, collection, mutate, *, idempotency_key, params_digest,
                    expected_revision=None, receipt_view=None, metadata_update=None, record_receipt=True):
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise BusinessError('INVALID_SCHEMA')
        if not callable(mutate) or metadata_update is not None and not callable(metadata_update):
            raise BusinessError('INVALID_SCHEMA')

        # LLM: 单集合入口只适配参数，提交逻辑与多集合完全共用。
        # 函数用途: 把集合记录传给原 mutate。
        def single(records):
            return mutate(records[collection])

        def update_metadata(metadata, result):
            metadata_update(metadata[collection], result)

        return self.transaction_many((collection,), single, idempotency_key=idempotency_key,
            params_digest=params_digest, expected_revision=expected_revision, receipt_view=receipt_view,
            metadata_update=update_metadata if metadata_update is not None else None, record_receipt=record_receipt)

    # LLM: 同一日志提交修订、逐键回执、目标 delta 及本笔审计；重放先点查回执，不加载历史运行。
    # 函数用途: 原锁内共同更新记录和元数据；同键重放不重跑回调，原journal仍是唯一提交点。
    def transaction_many(self, collections, mutate, *, idempotency_key, params_digest,
                         expected_revision=None, receipt_view=None, metadata_update=None, record_receipt=True):
        if self._readonly:
            raise BusinessError('CAPABILITY_DENIED')
        if (type(collections) not in (tuple, list) or not collections
                or any(type(name) is not str for name in collections)
                or len(set(collections)) != len(collections)):
            raise BusinessError('INVALID_SCHEMA')
        names = sorted(collections)
        for name in names:
            self._collection(name)
        if 'audit_log' in names:
            raise BusinessError('CAPABILITY_DENIED')
        revisions = dict.fromkeys(names, expected_revision)
        if type(expected_revision) is dict:
            if set(expected_revision) != set(names):
                raise BusinessError('INVALID_SCHEMA')
            revisions = dict(expected_revision)
        if (type(idempotency_key) is not str or not idempotency_key or len(idempotency_key) > 128
                or type(params_digest) is not str or not params_digest or not callable(mutate)
                or any(value is not None and (type(value) is not int or value < 0) for value in revisions.values())
                or (receipt_view is not None and not callable(receipt_view))
                or (metadata_update is not None and not callable(metadata_update))
                or type(record_receipt) is not bool or (not record_receipt and metadata_update is None)):
            raise BusinessError('INVALID_SCHEMA')
        key = hashlib.sha256(_encode([self.subject_id, self.action, idempotency_key])).hexdigest()
        # 保持原单集合回执指纹稳定；多集合名称按排序后的集合绑定。
        identity = names[0] if len(names) == 1 else names
        fingerprint = hashlib.sha256(_encode([identity, self.action, params_digest, expected_revision])).hexdigest()
        self._authorize()
        gate = owner_quota_enforcer_from_policy(self.owner_home)
        journal_parts = ('data', 'business_v13', '.transaction.json')
        journal_path = self.owner_home.joinpath(*journal_parts)
        with gate.admission() as admission:
            if not journal_path.parent.is_dir():
                # 首次打开锁会创建目录。先登记零字节前像，让有界快照未完成时也能正确定量结算。
                admission.check([OwnerQuotaChange(journal_path, final_size=0)])
            with locked_private_directory(self.owner_home, relative_parts=journal_parts[:-1], lock_name='.store.lock'):
                self._authorize()
                self._recover(admission)
                states = {name: self._prepare(name, admission) for name in names}
                receipts = [self._rows(name).get('receipts', key) for name in names]
                if any(receipt is not None for receipt in receipts):
                    if any(receipt is None or receipt['fingerprint'] != fingerprint for receipt in receipts):
                        raise BusinessError('IDEMPOTENCY_CONFLICT')
                    if any(receipt['result'] != receipts[0]['result'] for receipt in receipts):
                        raise BusinessError('STORE_UNAVAILABLE')
                    self._authorize()
                    return _copy(receipts[0]['result'])
                for name, state in states.items():
                    if revisions[name] is not None and state['revision'] != revisions[name]:
                        raise BusinessError('REVISION_CONFLICT')
                before = {name: _copy(state['records']) for name, state in states.items()
                          if not self._incremental(name)}
                records = {name: TouchedRows(self._rows(name)) if self._incremental(name) else state['records']
                           for name, state in states.items()}
                original_records = dict(records)
                result = mutate(records)
                if set(records) != set(names):
                    raise BusinessError('DOMAIN_RESULT_INVALID')
                if type(result) is not dict:
                    raise BusinessError('DOMAIN_RESULT_INVALID')
                result = _copy(result)
                if metadata_update is not None:
                    metadata = {name: _MetadataChanges(state.get('metadata', {}), self._rows(name))
                                for name, state in states.items()}
                    metadata_update(metadata, _copy(result))
                    if set(metadata) != set(names) or any(not isinstance(value, dict) for value in metadata.values()):
                        raise BusinessError('DOMAIN_RESULT_INVALID')
                    for name, state in states.items():
                        state['metadata'] = _copy(metadata[name])
                        if isinstance(metadata[name], _MetadataChanges) and metadata[name].facts:
                            state['metadata_facts'] = _copy(metadata[name].facts)
                receipt_result = result if receipt_view is None else receipt_view(_copy(result))
                if type(receipt_result) is not dict:
                    raise BusinessError('DOMAIN_RESULT_INVALID')
                audit = self._prepare('audit_log', admission)
                at = _timestamp(self.clock())
                audit['revision'] += 1
                for name, state in states.items():
                    if self._incremental(name):
                        if records[name] is original_records[name]:
                            delta = records[name].delta()
                        else:
                            if (type(records[name]) is not dict or any(
                                    type(item) is not str or not item or type(value) is not dict
                                    for item, value in records[name].items())):
                                raise BusinessError('DOMAIN_RESULT_INVALID')
                            # 显式整体替换才枚举，前像必须取变更前的 before 而非已经改过的 cache。
                            list(original_records[name])
                            previous = original_records[name].before
                            delta = {item: records[name].get(item) for item in previous.keys() | records[name].keys()
                                     if previous.get(item) != records[name].get(item)}
                        state['records'] = {item: value for item, value in delta.items() if value is not None}
                        state['deleted_records'] = [item for item, value in delta.items() if value is None]
                        changed = sorted(delta)
                    else:
                        state['records'] = records[name]
                        changed = sorted(k for k in before[name].keys() | state['records'].keys()
                                         if before[name].get(k) != state['records'].get(k))
                    state['revision'] += 1
                    if record_receipt:
                        state['receipts'][key] = {'fingerprint': fingerprint, 'result': _copy(receipt_result)}
                    try:
                        self._validate_state(state, name)
                    except (ValueError, TypeError, KeyError) as error:
                        raise BusinessError('DOMAIN_RESULT_INVALID') from error
                    # 审计单行受100个ID上限约束；所有分段仍在同一journal与quota提交内，不拆产品事务。
                    for offset in range(0, max(1, len(changed)), 100):
                        entry_id = 'audit-' + uuid.uuid4().hex
                        audit['records'][entry_id] = {'entry_id': entry_id, 'owner_id': self.owner_id,
                            'at': at, 'subject_id': self.subject_id, 'action': self.action or name,
                            'collection': name, 'record_ids': changed[offset:offset + 100], 'outcome': 'committed',
                            'revision': state['revision'], 'created_at': at, 'updated_at': at}
                pending = {'states': states, 'audit': audit}
                materialized = self._materialized(pending)
                payloads = [*materialized, (journal_parts, _encode(pending))]
                admission.check([OwnerQuotaChange(self.owner_home.joinpath(*path), final_size=len(raw))
                                 for path, raw in payloads])
                self._authorize()
                # 日志替换即提交；此后的异常不能谎称未开始，同键可安全重放。
                write_bytes_atomic_beneath(self.owner_home, journal_parts, _encode(pending))
                for path, raw in materialized:
                    write_bytes_atomic_beneath(self.owner_home, path, raw)
                write_bytes_atomic_beneath(self.owner_home, journal_parts, _encode({}))
                return result

    # LLM: 惰性行在读取后再次核集合修订，正文与用于游标的 revision 必须一起返回。
    # 函数用途: 读取一个一致的记录值或完整列表及其同笔修订。
    def _record_view(self, collection, record_id, *, all_rows=False):
        for _attempt in range(3):
            state = self._read(collection)
            records = state['records']
            result = ([_copy(records[key]) for key in sorted(records)] if all_rows
                      else _copy(records.get(record_id)))
            if not isinstance(records, TouchedRows) or state['revision'] == self._read(collection)['revision']:
                return result, state['revision']
        raise BusinessError('HOST_NOT_READY')

    # LLM: 排序按记录键，显式全列表才枚举历史；返回副本，不创建目录或回执。
    # 函数用途: 读取集合全部记录并复核惰性视图的修订。
    def list(self, collection):
        return self._record_view(collection, None, all_rows=True)[0]

    # LLM: 点查只加载准确目标行，不读取旧运行；记录与元数据必须属于同一逻辑修订。
    # 函数用途: 读取指定记录，缺失返回 None。
    def get(self, collection, record_id):
        return self._record_view(collection, record_id)[0]

    # LLM: 修订由集合状态提供，不另建索引。
    # 函数用途: 返回集合级 CAS 版本。
    def revision(self, collection):
        return self._read(collection)['revision']

    # LLM: 精确筛选与一致读取后核验的修订共同绑定游标，不能先取旧修订再拼接新行。
    # 函数用途: 分页读取同一逻辑提交的集合内容。
    def page(self, collection, *, cursor=None, limit=50, filters=None):
        filters = {} if filters is None else filters
        if type(filters) is not dict:
            raise BusinessError('INVALID_SCHEMA')
        records, revision = self._record_view(collection, None, all_rows=True)
        rows = [row for row in records
                if all(row.get(k) == v for k, v in filters.items())]
        return _page_rows(rows, [str(self.owner_home), self.owner_id, self.subject_id, collection,
                                revision, filters, rows], cursor=cursor, limit=limit)


# LLM: 只在原事务锁内使用；快照保留小型活动元数据，永久完成事实由原journal逐键物化。
# 类用途: 为元数据回调提供准确事实点查与不可覆盖的本笔事实增量。
class _MetadataChanges(dict):
    def __init__(self, current, rows):
        dict.__init__(self, _copy(current))
        self.rows, self.facts, self.seen = rows, {}, {}

    # 每个事实在本事务最多点查一次，副本不能篡改已提交事实。
    def fact(self, key):
        if key in self.facts:
            return _copy(self.facts[key])
        if key not in self.seen:
            self.seen[key] = self.rows.get('metadata', key)
        return _copy(self.seen[key])

    def seal_fact(self, key, value):
        if type(value) is not dict:
            raise BusinessError('DOMAIN_RESULT_INVALID')
        previous = self.fact(key)
        if previous is not None and previous != value:
            raise BusinessError('STORE_UNAVAILABLE')
        if previous is None:
            self.facts[key] = _copy(value)
