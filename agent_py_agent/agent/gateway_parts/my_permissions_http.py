# LLM: 本人有效权限只读入口；owner 只取原 HTTP 认证身份（凭据 + X-User-Id/X-Channel，受管门户沿原本人主体核验），
#   不接受任何 owner 选择参数或写动作；冷 owner 不构造 Agent、不建目录，快照与 self_map 权限分块共用同一构建器。
# 模块用途: 处理 /client/my-permissions：GET 返回本人实时快照，带参数或非 GET 请求一律 403 且不产生副作用。
from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

from ..plugin_host.errors import HostAPIError
from ..user_space.effective_permissions import build_effective_permissions

_READ_ONLY_NEXT = ("本入口只读，未执行任何修改。改网络出站请由管理员使用 /admin/network-policies/update；"
                   "改本人审批模式用 /client/permissions。")
_SELF_ONLY_NEXT = "本入口只返回当前认证身份本人的权限，不接受任何查询参数；请去掉参数后用 GET 重试，未执行任何读取。"


# LLM: 方法与参数门先于身份解析和任何读盘；拒绝回执不回显参数值，只列参数名。
# 函数用途: 分派 /client/my-permissions 请求并发送 JSON 回执。
def handle_client_my_permissions(handler, server) -> None:
    from .http_handlers import require_trusted_source

    if str(getattr(handler, "command", "GET") or "GET").upper() != "GET":
        _reject(handler, 403, "MY_PERMISSIONS_READ_ONLY", _READ_ONLY_NEXT)
        return
    if require_trusted_source(handler):
        return
    base = getattr(server, "agent", None) if server is not None else None
    if base is None or getattr(base, "home_paths", None) is None:
        _reject(handler, 503, "HOST_NOT_READY", "Gateway 尚未就绪，未执行读取；稍后用同一 GET 重试即可。", retryable=True)
        return
    query = urlsplit(str(getattr(handler, "path", "") or "")).query
    if query:
        names = sorted({name for name, _value in parse_qsl(query, keep_blank_values=True)}) or ["<query>"]
        _reject(handler, 403, "MY_PERMISSIONS_SELF_ONLY", _SELF_ONLY_NEXT, fields=names)
        return
    try:
        owner, home = _caller_owner_home(handler, base)
    except HostAPIError as error:
        _reject(handler, error.status if isinstance(error.status, int) else 403, error.code,
                "请使用本人的原宿主凭据与身份重新连接后重试；未执行任何读取。")
        return
    except (PermissionError, RuntimeError, ValueError) as error:
        _reject(handler, 403, str(getattr(error, "error_code", "") or "OWNER_SCOPE_UNAVAILABLE"),
                "请求缺少可信的本人身份（user_id/channel），无法确定本人 owner；请由原客户端携带认证身份重试。未执行任何读取。")
        return
    agent = _resident_owner_agent(base, owner)
    tools = getattr(agent, "tools", None) if agent is not None else None
    reader = tools.runtime_snapshot if callable(getattr(tools, "runtime_snapshot", None)) else None
    config = getattr(agent, "config", None) if agent is not None else None
    try:
        if config is None:
            config = _cold_owner_config(base, owner)
        snapshot = build_effective_permissions(home, config,
                                               tool_snapshot_reader=reader,
                                               owner_policy=getattr(agent, "owner_policy", None) if agent is not None else None)
    except (OSError, RuntimeError, TypeError, AttributeError, ValueError, KeyError) as error:
        # 各分块已自行失败关闭；这里只兜住未预期的来源异常，给类型名而不回显正文、路径或凭据。
        _reject(handler, 503, "SELF_MAP_SOURCE_UNAVAILABLE",
                "本人权限来源读取失败，未推测任何权限、未执行修改；可稍后用同一 GET 重试，持续失败请联系管理员。",
                retryable=True, error_type=type(error).__name__)
        return
    handler._send_json(200, {"ok": True, "read_only": True, "snapshot": snapshot})


# LLM: 与 native_business_context 同一身份链：受管本地门户账号先核本人主体，其余沿 resolve_gateway_scope_owner；
#   只算规范路径，不调用 ensure_owner_home，不读或写其它 owner。
# 函数用途: 返回当前认证身份对应的 owner 及其规范 home 路径。
def _caller_owner_home(handler, base, *, metadata=None):
    from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
    from .control_service import resolve_gateway_scope_owner
    from .http_handlers import _gateway_control_scope, _request_channel
    from .managed_workspace_submit import managed_portal_owner, require_managed_portal_principal

    base_home = base.home_paths
    user_id, channel = _request_channel(handler)
    scope = _gateway_control_scope(handler, {"metadata": metadata} if metadata else {}, user_id=user_id, channel=channel)
    owner = None
    middleware = getattr(handler, "_auth_middleware", None)
    hint = managed_portal_owner(base_home.root, user_id, channel)
    headers = getattr(handler, "headers", None)
    if (hint is not None and middleware is not None and headers is not None
            and middleware.credential_kind(headers) in {"local", "deployment"}):
        require_managed_portal_principal(handler, hint, base_home.root, user_id, channel)
        owner = hint
    owner = owner or resolve_gateway_scope_owner(base, scope)
    return owner, home_paths_with_owner(base_home, resolve_owner_home(base_home.root, owner))


# LLM: 只复用已常驻的本人 Agent（基础 owner、普通池或受管池的 peek），绝不构造、租用或续期；失败即视为未常驻。
# 函数用途: 取得本人已加载 Agent 供能力清单观测，冷 owner 返回 None。
def _resident_owner_agent(base, owner):
    from ..user_space.owner_resolver import owner_identity_from_config
    from .request_worker import _resolve_loaded_request_agent_for_owner

    try:
        if owner == owner_identity_from_config(getattr(base, "config", None)):
            return base
        managed = getattr(base, "_managed_owner_pool", None)
        if managed is not None and owner.provider == "local" and owner.owner_kind == "user":
            resident = managed.peek(owner)
            if resident is not None:
                return resident
        return _resolve_loaded_request_agent_for_owner(base, owner)
    except (HostAPIError, PermissionError, RuntimeError, ValueError, AttributeError, TypeError):
        return None


# LLM: 冷 owner 不构造 Agent，按运行时同口径取配置：已登记的本地普通用户用受管运行配置（白名单字段，不继承宿主的
#   allowed_private_hosts / access_mode / path_access_mode），其余 owner 的运行配置只替换 owner 字段，沿用宿主配置即可；
#   账号登记不可读时 HostAPIError（ValueError 子类）上抛，由调用方回 503 SELF_MAP_SOURCE_UNAVAILABLE，不用宿主配置推测。
# 函数用途: 返回冷 owner 的有效权限快照应使用的配置。
def _cold_owner_config(base, owner):
    from ..settings.model_scope import deployment_model_config
    from .managed_owner_runtime import managed_local_user_id, managed_owner_config

    root = base.home_paths.root
    if managed_local_user_id(root, owner) is not None:
        return managed_owner_config(root, owner, deployment_model_config(base))
    return base.config


# LLM: 拒绝回执统一带原因码、未开始副作用与下一步；不回显参数值、路径或异常正文。
# 函数用途: 发送一条结构化拒绝回执。
def _reject(handler, status: int, code: str, next_action: str, *, retryable: bool = False, fields=None,
            error_type: str = "") -> None:
    body = {"ok": False, "error_code": code, "effect_outcome": "not_started", "retryable": retryable,
            "next_action": next_action}
    if fields:
        body["fields"] = list(fields)
    if error_type:
        body["error_type"] = error_type
    handler._send_json(status, body)
