# LLM: 完整代理与冷宿主管理共用原 owner 权限裁决；这里只接受路径、配置与策略，不初始化 Agent 或持久状态。
# 模块用途: 统一普通 owner 的目录墙和本机管理员显式 Full Access 边界。

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from ..contracts.owner_access import (
    is_complete_local_admin_owner as is_complete_local_admin_owner,
)
from ..contracts.owner_access import (
    is_local_admin_owner as is_local_admin_owner,
)
from ..contracts.owner_access import (
    resolve_owner_scope_and_access as resolve_owner_scope_and_access,
)


# LLM: owner 隔离 Shell 要拒读的宿主根只按结构化身份、全局配置和平台事实裁决，不看命令或自然语言。my-agent 根总是给出
#   （沙箱只在 owner 隔离时用它，Full Access 不生效）；开关 shell_sandbox_hide_user_home 打开、owner 不是本机管理员、且平台
#   沙箱本身不隐藏宿主路径（macOS；Linux bwrap 已不挂载家目录）时，再加用户家目录。配置来自全局配置，owner 无法自行覆盖。
# 函数用途: 算出 owner 隔离的 Shell 沙箱要拒读的宿主目录，供工具装配传给前台、后台和终端三条执行路径。
def owner_hidden_host_roots(home_paths: object, config: object, *, platform_hides_host_paths: bool) -> tuple[str, ...]:
    roots = [str(getattr(home_paths, "root", "") or "")]
    hide_home = bool(getattr(config, "shell_sandbox_hide_user_home", False))
    if hide_home and not platform_hides_host_paths and not is_local_admin_owner(home_paths):
        home = Path.home()
        roots.append(str(home) if home.is_absolute() else "")
    return tuple(dict.fromkeys(root for root in roots if root))


# LLM: 仅在已解除owner墙的Shell使用；沿当前owner祖先拆容器，兄弟容器整体收紧，原H2/H3保护不变，不读业务正文。
# 函数用途: 将其他owner目录并入只读或隐藏视图，当前owner仍由原精确保护管理。
def apply_other_owner_home_policy(paths, owner_home: str, mode: str):
    from ..path_access_policy import agent_home_root_for_owner

    if mode not in {"read_only", "isolate"}:
        raise ValueError("invalid full-access other-owner policy")
    root = agent_home_root_for_owner(owner_home) if owner_home else None
    if root is None:
        return paths
    own, owners = Path(owner_home).resolve(), (root / "owners").resolve()
    pending, selected, seen = [owners], [], set()
    while pending:
        current = pending.pop().resolve()
        if not current.is_relative_to(owners):
            raise ValueError("owner container escapes canonical owners root")
        if current == own or current in seen:
            continue
        seen.add(current)
        if own.is_relative_to(current):
            pending.extend(path for path in sorted(current.iterdir()) if path.is_dir())
        else:
            selected.append(current)
    covered, owners_prefix, own_prefix = set(selected), f"{owners}/", f"{own}/"
    covered_directories: dict[Path, bool] = {}

    def covers(path: Path) -> bool:
        actual = path.resolve(strict=False)
        return not covered.isdisjoint((actual, *actual.parents))

    # LLM: 其他owner的目录已整体收紧，里面还不存在的、或真实位置仍在里面的保护名称不必再单独挂一遍。每个名称仍当场核存在和
    #   是否链接，所在目录每次构造解析一次：指到用户目录之外或本人家里的，那边没有整体保护，照旧逐个只读；不在用户目录下的
    #   和本人的名称一律保留。
    # 函数用途: 判断一个保护名称是否已被其他用户目录的整体只读或隐藏盖住。
    def already_covered(path: Path) -> bool:
        text = os.fspath(path)
        if not text.startswith(owners_prefix) or text.startswith(own_prefix):
            return False
        if not os.path.lexists(text):
            return True
        if path.is_symlink():
            return covers(path)
        if path.parent not in covered_directories:
            covered_directories[path.parent] = covers(path.parent)
        return covered_directories[path.parent]

    paths = replace(paths, readonly=tuple(path for path in paths.readonly if not already_covered(path)))
    field = "readonly" if mode == "read_only" else "hidden"
    return replace(paths, **{field: tuple(dict.fromkeys((*getattr(paths, field), *selected)))})


def is_foreground_admin_interactive(agent: object, *, params: object | None = None) -> bool:
    """每次工具调用重新核验宿主前台事实和当前绑定；不从模型属性恢复授权。"""
    params = params if params is not None else getattr(agent, "_current_run_params", None)
    home = getattr(agent, "home_paths", None)
    from ..runtime_context import current_subagent_run_id

    if (getattr(params, "host_foreground_interactive", False) is not True
            or not is_complete_local_admin_owner(home)
            or getattr(home, "owner_provider", None) != "local"
            or getattr(home, "owner_kind", None) != "main"
            or getattr(home, "owner_id", None) != "local/main"
            or current_subagent_run_id(agent)
            or getattr(params, "turn_trigger", None) is not None
            or getattr(params, "context_scope", "default") not in {"default", "conversation"}
            or getattr(params, "source", "") in {"background", "background_main_agent", "scheduler", "system", "plugin", "subagent"}):
        return False
    boundary = getattr(params, "write_boundary", None) or {}
    if any(boundary.get(key) for key in ("effective_permissions", "exact_read_roots", "artifact_read_scope_mode")):
        return False
    actor = getattr(params, "host_channel_actor", None)
    if actor is None:
        return True
    from ..conversation.host_actor import HostChannelActor, _validate_scope
    from .admin_channel_identity import find_admin_channel_identity
    if not isinstance(actor, HostChannelActor) or actor.owner_id != home.owner_id:
        return False
    try:
        _validate_scope(agent, actor.source_thread_id, actor)
        return find_admin_channel_identity(home.root, actor.channel, actor.actor_id) is not None
    except (ValueError, OSError, AttributeError):
        return False
