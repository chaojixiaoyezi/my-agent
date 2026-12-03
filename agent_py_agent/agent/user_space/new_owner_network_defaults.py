"""按账号来源将宿主网络模板用于新 owner 的权限种子。"""

from __future__ import annotations

from pathlib import Path

from ..settings.new_owner_network_defaults import (
    AUDIT_ENTRY_FIELDS,
    GROUP_TEMPLATE_SOURCE,
    NETWORK_DEFAULTS_AUDIT_KIND,
    NETWORK_DEFAULTS_AUDIT_OWNER,
    NETWORK_DEFAULTS_DOCUMENT,
    NETWORK_DEFAULTS_SCHEMA,
    NETWORK_GROUP_DEFAULTS_DOCUMENT,
    NETWORK_GROUP_DEFAULTS_SCHEMA,
    TEMPLATE_CONFIG_KEYS,
    TEMPLATE_SOURCES,
    NetworkDefaultsSnapshot,
    NetworkDefaultsUnavailable,
    NetworkDefaultsUpdateError,
    audit_entry_fields,
    external_group_owner_network_block,
    external_owner_network_block,
    local_owner_network_block,
    normalize_network_template,
    packaged_network_templates,
    read_network_defaults,
    template_config_value,
    template_summary,
    update_network_defaults,
)


# LLM: 审计组账号的最小权限下限：关网且出站只到公网，与改动前本地种子逐字节相同；任何普通用户模板都不能放宽它。
#   本地账号登记不可读或未启用时的种子也取这一块（失败关闭）；没有账号登记的本地 owner 取 external 模板，不走这里。
# 函数用途: 返回审计组账号首次种子使用的 network 块（每次新副本）。
def audit_group_network_block() -> dict[str, object]:
    return {"enabled": False, "egress": {"mode": "public_only", "allow": []}}


# LLM: 审计组不读文档：模板文档损坏时审计组账号仍按最小权限创建，普通模板也无从放宽它；普通本地账号只读主文档。
# 函数用途: 返回新本地账号首次 permissions.json 的 network 块。
def local_user_network_block(root: str | Path, *, in_audit_group: bool) -> dict:
    if in_audit_group:
        return audit_group_network_block()
    return local_owner_network_block(root)


# LLM: local/<uid> 首次种子按 owner 的来历分三类：uid 不可能是登记账号（validate_local_user_id 拒绝）或账号登记不存在
#   （如瘦 TUI 以自己的 uid 首次连入）取管理员 external 模板，随包默认 {"enabled": true} 与 #203 前的种子逐字节相同；
#   账号登记不可读或不是 enabled 按最小权限（关网）；已启用账号与 LocalUserLifecycle 同口径（审计组最小权限，其余取本地模板）。
#   先校验 uid 再读登记，才能区分“不可能登记”与“登记不可读”；只读账号登记，不取账号锁、不改登记；
#   模板文档不可读时与外部来源同样抛 NetworkDefaultsUnavailable 拒绝初始化。
# 函数用途: 返回本地普通账号首次或重建 permissions.json 时的 network 块。
def reseeded_local_user_network_block(root: str | Path, user_id: str) -> dict:
    from ..plugin_host.errors import HostAPIError
    from ..plugin_host.owner_context import validate_local_user_id
    from .local_user_store import LocalUserStore

    try:
        validate_local_user_id(user_id)
    except HostAPIError:
        return external_owner_network_block(root)
    try:
        user = LocalUserStore(root).get(user_id)
    except (HostAPIError, OSError, ValueError, TypeError):
        return audit_group_network_block()
    if user is None:
        return external_owner_network_block(root)
    if user.status != "enabled":
        return audit_group_network_block()
    return local_user_network_block(root, in_audit_group=user.in_audit_group)


__all__ = [
    "AUDIT_ENTRY_FIELDS",
    "GROUP_TEMPLATE_SOURCE",
    "NETWORK_DEFAULTS_AUDIT_KIND",
    "NETWORK_DEFAULTS_AUDIT_OWNER",
    "NETWORK_DEFAULTS_DOCUMENT",
    "NETWORK_DEFAULTS_SCHEMA",
    "NETWORK_GROUP_DEFAULTS_DOCUMENT",
    "NETWORK_GROUP_DEFAULTS_SCHEMA",
    "TEMPLATE_CONFIG_KEYS",
    "TEMPLATE_SOURCES",
    "NetworkDefaultsSnapshot",
    "NetworkDefaultsUnavailable",
    "NetworkDefaultsUpdateError",
    "audit_entry_fields",
    "audit_group_network_block",
    "external_group_owner_network_block",
    "external_owner_network_block",
    "local_user_network_block",
    "normalize_network_template",
    "packaged_network_templates",
    "read_network_defaults",
    "reseeded_local_user_network_block",
    "template_config_value",
    "template_summary",
    "update_network_defaults",
]
