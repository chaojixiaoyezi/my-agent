from __future__ import annotations

from pathlib import Path, PureWindowsPath

# LLM: This module is the dependency-light authority for CLI workspace-root normalization. Keep
# it free of Agent/Core imports so lightweight clients and full agents resolve identical roots;
# owner helpers are imported lazily only when the default root is requested.
# 模块用途: 统一解析命令行工作区路径，兼容 owner home 默认值、显式单/多目录、相对路径和跨平台绝对路径。


# LLM: An explicit command argument overrides config only when it is a non-empty path-like value.
# 函数用途: 从命令参数中读取明确指定的工作区，并展开为绝对路径。
def explicit_workspace_root(args) -> Path | None:
    roots = explicit_workspace_roots(args)
    return roots[0] if roots else None


# LLM: 默认严格检查现存目录；仅原构造链显式initializing时归一化待创建目录，身份/模式仍由validate_requested_workspace_roots检查。
# 一次声明多个目录是显式意图，必须逐项解析而不是把整个字符串当一条路径
# （"a,b" 被当成一条路径会得到一个不存在的目录名）。逗号分隔与列表配置共用这条解析。
# 函数用途: 返回命令行显式声明的全部工作目录，保持声明顺序并去重。
def explicit_workspace_roots(args, *, initializing: bool = False) -> list[Path]:
    from ..agent.conversation.workspace_context import normalize_workspace_directory

    raw = getattr(args, "workspace_root", None)
    if raw is None:
        # --workspace 与既有 --workspace-root 共用同一条解析路径，避免两套语义。
        raw = getattr(args, "workspace", None)
    if isinstance(raw, (list, tuple)):
        values = [str(item) for item in raw]
    elif isinstance(raw, (str, Path)):
        values = str(raw).split(",")
    else:
        return []
    roots: list[Path] = []
    for value in values:
        text = value.strip()
        if not text:
            continue
        resolved = normalize_workspace_directory(text, must_exist=not initializing)
        if resolved not in roots:
            roots.append(resolved)
    return roots


# LLM: Process cwd is not an owner or permission fact. All CLI/Gateway entrypoints with no
# explicit workspace must derive the same canonical owner home without creating it here.
# 函数用途: 返回当前结构化 owner 的默认工作目录，让从 /root 或任意项目启动的 TUI 都先回到自己的家。
def owner_home_workspace_root(config) -> Path:
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.home_root import configured_home_root
    from ..agent.user_space.owner_resolver import owner_identity_from_config, resolve_owner_home

    base = home_paths(configured_home_root(config))
    owner = resolve_owner_home(base.root, owner_identity_from_config(config))
    return owner.home_dir.resolve(strict=False)


# LLM: CLI 也要拿到运行时权威路径：进程 cwd 与配置默认值都不是所有者事实，Agent 启动时会把同一份值
#   注入 config。这里只做定位，不创建目录、不读任何内容。
# 函数用途: 返回当前 owner 的运行时路径字典（键与 agent 启动时注入 config 的字段一一对应）。
def runtime_paths_for_config(config) -> dict[str, Path]:
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.home_root import configured_home_root
    from ..agent.user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from ..agent.user_space.runtime_paths import runtime_paths_for_agent

    base = home_paths(configured_home_root(config))
    owner = resolve_owner_home(base.root, owner_identity_from_config(config))
    scoped = home_paths_with_owner(base, owner)
    return runtime_paths_for_agent(config, owner.home_dir, scoped)


# LLM: 声明不授权限；本机管理员在workspace-write/full-access可绑定安全外部项目，restricted/workspace-only与普通owner仅限家内；不写文件。
# 函数用途: 先核实构造入口可创建的目录，其余绑定继续使用现存目录及宿主隔离规则，与Gateway服务端保持同一权限合同。
def validate_requested_workspace_roots(config, roots: list[Path], *, initializing: bool = False) -> None:
    from ..agent.conversation.workspace_context import validate_workspace_directory
    from ..agent.settings.defaults import config_value_or_default

    owner_home = owner_home_workspace_root(config)
    provider = str(config_value_or_default(config, "my_agent_owner_provider") or "local").strip().lower()
    owner_kind = str(config_value_or_default(config, "my_agent_owner_kind") or "main").strip().lower()
    is_admin = provider in {"", "local"} and owner_kind in {"", "main"}
    access = str(getattr(config, "access_mode", "") or "").strip().lower().replace("_", "-")
    for root in roots:
        # 首次启动的默认owner home可尚未创建，由原Agent初始化负责；不替外部显式目录补建。
        if root.resolve(strict=False) == owner_home and not owner_home.exists():
            continue
        validate_workspace_directory(root, owner_home=owner_home,
            is_admin=is_admin, initializing=initializing and (
                _is_relative_to(root, owner_home) or (is_admin and access == "full-access")),
            allow_home_ancestor=initializing and is_admin and access == "full-access")
    if access in {"restricted", "workspace-only"} and any(
        not _is_relative_to(root, owner_home) for root in roots
    ):
        raise ValueError("WorkspaceOnly 不能覆盖 owner home 之外的工作目录；请先开启 Full Access")


# LLM: The first normalized root is the canonical primary workspace; callers needing all roots
# must use resolve_workspace_roots rather than reparsing config themselves.
# 函数用途: 返回配置中第一个有效工作区；调用方可把 owner home 作为缺省目录传入。
def resolve_workspace_root(
    config,
    config_path: str | Path,
    *,
    current_dir: str | Path | None = None,
) -> Path:
    return resolve_workspace_roots(config, config_path, current_dir=current_dir)[0]


# LLM: Preserve declared order, remove duplicates, and ignore foreign Windows absolute paths on
# POSIX rather than accidentally treating them as relative local paths.
# 函数用途: 解析全部工作区路径并去重，列表为空或无有效项时回退调用方给定的缺省目录。
def resolve_workspace_roots(
    config,
    config_path: str | Path,
    *,
    current_dir: str | Path | None = None,
) -> list[Path]:
    raw_value = getattr(config, "workspace_root", "")
    raw_roots = _raw_workspace_roots(raw_value)
    cwd = (
        Path(current_dir).expanduser().resolve()
        if current_dir is not None
        else owner_home_workspace_root(config)
    )
    roots: list[Path] = []
    for raw in raw_roots:
        candidate = _resolve_one_workspace_root(raw, config_path, current_dir=cwd)
        if candidate is not None and candidate not in roots:
            roots.append(candidate)
    return roots or [cwd]


# LLM: Normalize scalar/list config shapes without interpreting path text.
# 函数用途: 把单个工作区值统一成列表，方便后续逐项处理。
def _raw_workspace_roots(raw_value: object) -> list[object]:
    if isinstance(raw_value, list):
        return raw_value
    # 显式声明支持"一次给多个目录"：字符串里的逗号分隔成多项，逐项仍走同一套硬门校验。
    text = str(raw_value or "")
    if "," in text:
        return [part.strip() for part in text.split(",") if part.strip()]
    return [raw_value]


# LLM: Relative config paths resolve beside the selected config file, matching the historical CLI
# contract. Empty values intentionally select the canonical owner home supplied by the caller.
# 函数用途: 解析一条工作区配置；空值使用 owner home，Windows 异机绝对路径在 POSIX 下跳过。
def _resolve_one_workspace_root(
    raw_value: object,
    config_path: str | Path,
    *,
    current_dir: Path,
) -> Path | None:
    raw = str(raw_value or "").strip()
    if not raw:
        return current_dir
    if _is_foreign_windows_absolute_path(raw):
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path(config_path).expanduser().resolve().parent / candidate
    return candidate.resolve()


# LLM: A native absolute Path is never foreign; drive-plus-root is the portable Windows signal.
# 函数用途: 判断当前系统不能安全解释的 Windows 绝对路径，防止误拼到本机目录。
def _is_foreign_windows_absolute_path(raw: str) -> bool:
    path = Path(raw)
    if path.is_absolute():
        return False
    windows_path = PureWindowsPath(raw)
    return bool(windows_path.drive and windows_path.root)


# LLM: Path containment always compares normalized absolute paths; callers must not use string
# prefixes because sibling owner identifiers may share text prefixes.
# 函数用途: 判断请求工作区是否真的位于当前 owner home 内。
def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


__all__ = [
    "explicit_workspace_root",
    "owner_home_workspace_root",
    "resolve_workspace_root",
    "resolve_workspace_roots",
    "runtime_paths_for_config",
    "validate_requested_workspace_roots",
]

# LLM: 用户在 F4 选的审批/权限模式存在 owner tool_policy.json，不在 YAML。显式工作目录的
# 硬门读的是 config.access_mode，因此校验前必须先应用持久化模式，否则管理员开了 Full Access
# 也会被判成 WorkspaceOnly（真机实测）。这条对 TUI 与完整 Agent 两条入口必须一致。
# 函数用途: 读取 owner 持久化权限模式并应用到 config，供工作目录校验使用。
def config_with_owner_permission_mode(config):
    from ..agent.settings.owner_permission_config import DamagedToolPolicyError
    from ..agent.user_space.approval_mode import (
        is_permission_admin,
        permission_config,
        reset_damaged_tool_policy,
    )
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.home_root import configured_home_root
    from ..agent.user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )

    base_home = home_paths(configured_home_root(config))
    owner = resolve_owner_home(base_home.root, owner_identity_from_config(config))
    home = home_paths_with_owner(base_home, owner)
    try:
        return permission_config(config, home)
    except DamagedToolPolicyError:
        if not is_permission_admin(home):
            raise
        reset_damaged_tool_policy(home)
    return permission_config(config, home)
