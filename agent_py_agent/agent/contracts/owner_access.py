"""按已解析的身份标签裁决本机管理员和 owner 目录范围。"""

from __future__ import annotations


# LLM: 只有结构化 local/main 与显式 Full Access 能解除 owner 墙；主工具组装与冷管理入口必须共用此裁决。
# 函数用途: 统一裁决 owner 硬边界和命令权限档位，供工作区、文件工具、Shell 与 Gateway 共用。
def resolve_owner_scope_and_access(home_paths: object, config: object, owner_policy: object | None = None) -> tuple[str, str]:
    """返回 (owner_scope_root, access_mode)。

    owner home 是普通用户和默认管理员的硬边界。只有 local/main 管理员显式请求
    full-access 才同时解除 owner 墙和 shell 限制；其他 owner 不能仅靠自己的配置
    文本或 owner 目录内文件提权。
    """
    owner_scope_root = str(getattr(home_paths, "owner_home_dir", "") or "")
    requested_access = str(getattr(config, "access_mode", "workspace-write") or "workspace-write")
    requested_access = requested_access.strip().lower().replace("_", "-")
    if requested_access not in {"restricted", "workspace-write", "full-access"}:
        requested_access = "workspace-write"
    if requested_access == "full-access":
        if is_local_admin_owner(home_paths):
            return "", "full-access"
        requested_access = "workspace-write"
    policy_access = str(
        getattr(owner_policy, "shell_access_mode", "") or ""
    ).strip().lower().replace("_", "-")
    requested_access = _narrower_access_mode(requested_access, policy_access)
    return owner_scope_root, requested_access


# LLM: 此函数只判原路径权限中的本机 owner，不代替 HTTP 角色认证；远程用户名为 admin 也不能解除目录墙。
# 函数用途: 判断当前 owner 是否为本机 TUI 的默认管理员身份。
def is_local_admin_owner(home_paths: object) -> bool:
    provider = str(getattr(home_paths, "owner_provider", "") or "").strip().lower()
    owner_kind = str(getattr(home_paths, "owner_kind", "") or "").strip().lower()
    return provider in {"", "local"} and owner_kind in {"", "main"}


# LLM: 管理动作的统一授权：provider/kind/id 都必须是已解析的非空字符串，且是本机 local/main。is_local_admin_owner 允许
#   空值（只适合目录墙裁决），管理入口不能因缺字段被当成管理员。/settings、插件管理（IM）、user_config 工具的本机配置动作、
#   记忆向量重建与 /recover owner（owner 历史未知执行轮）共用这一条；只读身份字段。
# 函数用途: 判断当前 owner 是否是身份完整的本机管理员，供管理命令授权。
def is_complete_local_admin_owner(home_paths: object) -> bool:
    identity = [getattr(home_paths, field, None) for field in ("owner_provider", "owner_kind", "owner_id")]
    return all(type(item) is str and item.strip() for item in identity) and is_local_admin_owner(home_paths)


# LLM: 管理员身份只认可信解析后的 local/main，空身份、同名 admin 和其他 provider 一律不能提权。
# 函数用途: 判断是否允许展示并选择 Full Access。
def is_permission_admin(home: object) -> bool:
    return getattr(home, "owner_provider", None) == "local" and getattr(home, "owner_kind", None) == "main"


# LLM: owner 策略只缩小非 Full 权限；未知值不构成授权，显式 Full Access 在调用本函数前裁决。
# 函数用途: 从全局请求和 owner 策略中选出更严格的 Shell 权限档位。
def _narrower_access_mode(requested: str, owner_policy: str) -> str:
    rank = {"restricted": 0, "workspace-write": 1, "full-access": 2}
    if owner_policy not in rank:
        return requested
    if requested not in rank:
        return owner_policy
    return min((requested, owner_policy), key=rank.__getitem__)


__all__ = [
    "is_complete_local_admin_owner",
    "is_local_admin_owner",
    "is_permission_admin",
    "resolve_owner_scope_and_access",
]
