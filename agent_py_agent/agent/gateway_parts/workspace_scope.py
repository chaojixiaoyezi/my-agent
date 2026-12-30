# LLM: 普通请求和控制入口共用宿主目录校验；输入只是路径声明，不能替代 owner 权限或持久线程事实。
# 模块用途: 校验执行目录与工作区根，拒绝远程覆盖、身份冲突、不存在及越权路径，保持唯一规则实现。
from __future__ import annotations

from pathlib import Path

# 只在受理方核验后写入队列，客户端字段无权提供该快照。
GATEWAY_WORKSPACE_RECEIPT_KEY = "gateway_workspace_receipt"


# LLM: 非法目录是客观路径或权限错误；必须在历史写入和模型执行之前返回稳定错误码，不能静默改用 daemon 目录。
# 类用途: 表示 TUI/CLI 提交的工作目录不存在、格式错误或越过当前 owner 边界。
class GatewayWorkspaceScopeError(ValueError):
    error_code = "GATEWAY_WORKSPACE_INVALID"


# LLM: 请求声明不授权限；绑定须经现存目录、owner隔离及WorkspaceOnly硬门，不能依靠客户端预检。
# 函数用途: 校验客户端执行目录和根，拒绝危险根、控制面与跨owner路径，不改默认owner home语义。
def gateway_request_workspace_scope(
    agent: object,
    request: dict[str, object],
    *,
    managed_personal: bool = False,
) -> tuple[str, tuple[str, ...]]:
    if "workspace" not in request:
        return "", ()
    raw = request.get("workspace")
    if not isinstance(raw, dict):
        raise GatewayWorkspaceScopeError("workspace 必须是对象")
    cwd, roots = _declared_workspace_paths(raw)
    _validate_owner_workspace(agent, [cwd, *roots], managed_personal=managed_personal)
    return str(cwd), tuple(str(path) for path in roots)


def _declared_workspace_paths(raw):
    # 只合并同一份声明中的相同拼写；下一次验收连同原始链接一并重查。
    checked = {}

    def directory(value, field):
        if not isinstance(value, str):
            raise GatewayWorkspaceScopeError(f"workspace.{field} 必须是绝对目录")
        if value not in checked:
            checked[value] = _existing_absolute_workspace_dir(value, field_name=field)
        return checked[value]

    cwd = directory(raw.get("cwd"), "cwd")
    raw_roots = raw.get("roots")
    if raw_roots is None:
        raw_roots = []
    if not isinstance(raw_roots, list):
        raise GatewayWorkspaceScopeError("workspace.roots 必须是数组")
    roots = list(dict.fromkeys(directory(value, "roots") for value in raw_roots))
    if not roots:
        roots.append(cwd)
    if not any(path_is_within(cwd, root) for root in roots):
        raise GatewayWorkspaceScopeError("workspace.cwd 不在声明的 roots 内")
    return cwd, roots


# LLM: 远程config先拒绝，管理员须同时符合HomePaths身份；restricted/workspace-only与普通用户不能覆盖家外目录，仅同一Full Access宿主原构造根可包含私有Home。
# 函数用途: 核对用户及目录边界；保持与CLI客户端一致的WorkspaceWrite外部项目规则，不借客户端路径为其它数据根祖先授权。
def _validate_owner_workspace(agent: object, roots: list[Path], *, managed_personal: bool = False) -> None:
    from ..conversation.workspace_context import validate_workspace_directory
    from ..path_access_policy import real_path
    from ..user_space.owner_access import is_local_admin_owner

    home = getattr(agent, "home_paths", None)
    config = getattr(agent, "config", None)
    provider = str(getattr(config, "my_agent_owner_provider", "local") or "local").strip().lower()
    if provider not in {"", "local"}:
        raise GatewayWorkspaceScopeError("远程 owner 不能覆盖主机工作目录")
    if home is not None:
        cfg_kind = str(getattr(config, "my_agent_owner_kind", "") or "").strip().lower()
        is_admin = is_local_admin_owner(home) and cfg_kind in {"", "main"}
        owner_text = getattr(home, "owner_home_dir", "")
    else:
        kind = getattr(config, "my_agent_owner_kind", None)
        is_admin = provider in {"", "local"} and kind in {"", "main"}
        owner_text = getattr(getattr(agent, "tools", None), "owner_scope_root", "")
    if managed_personal:
        _require_managed_personal_owner(home, config)
    if not owner_text:
        raise GatewayWorkspaceScopeError("缺少规范的owner home，不能绑定目录")
    access = str(getattr(config, "access_mode", "") or "").strip().lower().replace("_", "-")
    startup_root = getattr(agent, "root", None)
    startup = (real_path(Path(startup_root).expanduser())
               if is_admin and access == "full-access" and startup_root else None)
    try:
        for root in dict.fromkeys(roots):
            checked = validate_workspace_directory(root, owner_home=Path(owner_text), is_admin=is_admin,
                # absent: 只有 owner 目录的入口仍从该目录向上确定宿主数据根。
                home_root=getattr(home, "root", None), personal_workspace_only=managed_personal,
                allow_home_ancestor=root == startup)
            if checked != root:
                raise ValueError("工作区路径已偏离声明的目录")
    except ValueError as error:
        raise GatewayWorkspaceScopeError(str(error)) from error
    if access in {"restricted", "workspace-only"}:
        owner_root = real_path(Path(owner_text).expanduser())
        if any(not path_is_within(root, owner_root) for root in roots):
            raise GatewayWorkspaceScopeError("WorkspaceOnly 不能覆盖 owner home 之外的工作目录；请先开启 Full Access")



def _require_managed_personal_owner(home: object, config: object) -> None:
    from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    owner_id = getattr(home, "owner_id", "")
    uid = owner_id.removeprefix("local/") if isinstance(owner_id, str) and owner_id.startswith("local/") else ""
    if (not uid or getattr(home, "owner_provider", "") != "local" or getattr(home, "owner_kind", "") != "user"
            or getattr(config, "my_agent_owner_provider", "local") != "local"
            or getattr(config, "my_agent_owner_kind", "user") != "user"):
        raise GatewayWorkspaceScopeError("个人工作区必须绑定受管的本机普通用户")
    try:
        owner = resolve_owner_home(home.root, OwnerIdentity.local_user(uid))
        home_path = Path(home.owner_home_dir).resolve(strict=True)
        if (owner.owner_id != owner_id or owner.home_dir != home_path
                or (home_path / "workspace").resolve(strict=True) != home_path / "workspace"):
            raise ValueError("owner path changed")
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise GatewayWorkspaceScopeError("个人工作区根不存在或与规范用户目录不一致") from error


def prepare_gateway_workspace_receipt(
    agent: object,
    request: dict[str, object],
    *,
    thread: object | None = None,
    managed_personal: bool = False,
) -> dict[str, object] | None:
    """受理时冻结目录身份。调用方先完成 owner 认证和权限核验。"""
    from ..tooling.registry_workspace import freeze_workspace_ref

    cwd, roots = gateway_request_workspace_scope(agent, request, managed_personal=managed_personal)
    if not cwd:
        return None
    try:
        reference = freeze_workspace_ref(cwd, roots=roots)
    except ValueError as error:
        raise GatewayWorkspaceScopeError("无法确认工作目录身份") from error
    if reference is None:
        raise GatewayWorkspaceScopeError("无法确认工作目录身份")
    record = {"workspace_path": cwd, "workspace_roots": list(roots), "workspace_ref": reference.to_record()}
    return revalidate_gateway_workspace_receipt(agent, record, thread=thread, managed_personal=managed_personal,
                                               request=request)


def require_gateway_workspace_thread(record: dict[str, object], thread: object, *,
                                     allow_metadata_unbound: bool = False, confirm_move=None) -> None:
    """在调用方持有线程原锁时核对当前 cwd 和根，不读写线程文件。"""
    if allow_metadata_unbound:
        from ..conversation.store_threads import metadata_workspace_is_unbound

        if metadata_workspace_is_unbound(thread):
            return
    cwd = getattr(thread, "cwd", "")
    roots = getattr(thread, "runtime_workspace_roots", ())
    # 旧线程空根的原执行语义是以已记录 cwd 为唯一根。
    if (cwd != record["workspace_path"] or not isinstance(roots, (tuple, list))
            or list(roots or (cwd,)) != record["workspace_roots"]):
        if confirm_move is not None and confirm_move(thread):
            return
        raise GatewayWorkspaceScopeError("线程工作目录已变化或与请求声明不一致")


def active_input_workspace_matches(prepared: dict, authority_ref: object) -> bool:
    """同一活动执行只能接纳原受理方冻结且所有目录身份仍相同的工作区。"""
    if "workspace" not in prepared:
        return True
    from ..tooling.registry_workspace import read_workspace_ref

    receipt = prepared.get(GATEWAY_WORKSPACE_RECEIPT_KEY)
    if type(receipt) is not dict or set(receipt) != {"workspace_ref", "workspace_path", "workspace_roots"}:
        return False
    raw = receipt["workspace_ref"]
    roots = receipt["workspace_roots"]
    if not isinstance(roots, list) or not roots or not all(type(root) is str and root for root in roots):
        return False
    declaration = prepared["workspace"]
    if type(declaration) is not dict or raw != authority_ref:
        return False
    try:
        cwd, declared_roots = _declared_workspace_paths(declaration)
        ref = read_workspace_ref(raw)
        current = read_workspace_ref(authority_ref)
    except (ValueError, OSError, RuntimeError):
        return False
    if (ref is None or current != ref or ref.to_record() != raw or str(cwd) != receipt["workspace_path"]
            or list(map(str, declared_roots)) != roots or ref.root != cwd):
        return False
    expected = tuple(dict.fromkeys((cwd, *declared_roots)))
    return _workspace_roots_current(ref, expected)


def _workspace_roots_current(ref, roots):
    if (ref is None or ref.root != roots[0] or ref.roots != roots or len(ref.root_identities) != len(roots)
            or ref.root_identity != ref.root_identities[0]):
        return False
    try:
        for root, identity in zip(roots, ref.root_identities):
            info = root.lstat()
            if (info.st_dev, info.st_ino) != identity:
                return False
    except (OSError, ValueError):
        return False
    return True


def revalidate_gateway_workspace_receipt(
    agent: object,
    record: object,
    *,
    thread: object | None = None,
    managed_personal: bool = False,
    request: dict[str, object] | None = None,
) -> dict[str, object]:
    """重核权限、规范路径和已冻结目录身份；坏记录或漂移一律拒绝。"""
    from ..tooling.registry_workspace import read_workspace_ref

    if not isinstance(record, dict) or set(record) != {"workspace_path", "workspace_roots", "workspace_ref"}:
        raise GatewayWorkspaceScopeError("受理工作区快照无效")
    cwd, roots = record["workspace_path"], record["workspace_roots"]
    if type(cwd) is not str or not cwd or not isinstance(roots, list) or not roots or any(
        type(root) is not str or not root for root in roots
    ):
        raise GatewayWorkspaceScopeError("受理工作区路径或根快照无效")
    expected = cwd, tuple(roots)
    declaration = request if request is not None else {"workspace": {"cwd": cwd, "roots": roots}}
    if gateway_request_workspace_scope(agent, declaration, managed_personal=managed_personal) != expected:
        raise GatewayWorkspaceScopeError("工作区路径已偏离受理时的目录")
    try:
        reference = read_workspace_ref(record["workspace_ref"])
    except ValueError as error:
        raise GatewayWorkspaceScopeError("受理工作区身份快照无效") from error
    canonical = tuple(dict.fromkeys(Path(path) for path in (cwd, *roots)))
    if not _workspace_roots_current(reference, canonical):
        raise GatewayWorkspaceScopeError("工作区目录身份已变化或无法核验")
    if thread is not None:
        require_gateway_workspace_thread(record, thread)
    return record


# LLM: 将符号链接解析为现存绝对目录；缺失或相对路径不能改用 daemon cwd，以免在别处执行。
# 函数用途: 将一个客户端目录字段校验为现存绝对目录。
def _existing_absolute_workspace_dir(value: object, *, field_name: str) -> Path:
    from ..path_access_policy import real_path

    text = value.strip() if isinstance(value, str) else ""
    try:
        candidate = Path(text).expanduser()
    except RuntimeError as error:
        raise GatewayWorkspaceScopeError(f"workspace.{field_name} 目录不存在或不可访问") from error
    if not text or not candidate.is_absolute():
        raise GatewayWorkspaceScopeError(f"workspace.{field_name} 必须是绝对目录")
    try:
        resolved = real_path(candidate, strict=True)
        is_directory = resolved.is_dir()
    except (OSError, RuntimeError, ValueError) as exc:
        raise GatewayWorkspaceScopeError(f"workspace.{field_name} 目录不存在或不可访问") from exc
    if not is_directory:
        raise GatewayWorkspaceScopeError(f"workspace.{field_name} 不是目录")
    return resolved



# LLM: 只比较已规范化的路径关系，不用字符串前缀猜目录包含关系。
# 函数用途: 判断 cwd 是否位于某个声明的工作区根目录内。
def path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
