# LLM: 普通请求的 owner 只由认证通道解析并在首次落盘前冻结；请求正文和模型自报身份不能设置这份宿主字段。
# 模块用途: 为原 Gateway 队列和适配器入站记录保存明确归属，重放不因管理员绑定变化串户。
from __future__ import annotations

from dataclasses import asdict

from ..runtime_errors import DataCorruptionError
from ..user_space import admin_channel_identity, owner_resolver
from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from .ask_surface import REQUEST_SURFACE_KEY, current_ask_surface

REQUEST_OWNER_KEY = 'host_request_owner.v1'
MANAGED_BUSINESS_INGRESS_KEY = "host_managed_business_ingress.v1"


# LLM: 冻结记录完整规范且须与认证写端同一OwnerIdentity闭包，含local/user；路径清洗不能改成另一个身份，main仍仅local/main/main。
# 函数用途: 从宿主请求记录恢复准确 owner，损坏时失败关闭。
def frozen_request_owner(payload: dict) -> OwnerIdentity | None:
    raw = payload.get(REQUEST_OWNER_KEY)
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {'provider', 'owner_kind', 'owner_id'}:
        raise DataCorruptionError('请求 owner 绑定损坏')
    if any(not isinstance(x, str) or not x for x in raw.values()):
        raise DataCorruptionError('请求 owner 绑定缺少身份')
    if raw['provider'] == 'local' and raw['owner_kind'] == 'main' and raw['owner_id'] == 'main':
        result = OwnerIdentity.local_main()
    elif raw['owner_kind'] in {'user', 'group'}:
        factory = OwnerIdentity.provider_user if raw['owner_kind'] == 'user' else OwnerIdentity.provider_group
        result = factory(raw['provider'], raw['owner_id'])
    else:
        raise DataCorruptionError('请求 owner 绑定不规范')
    if asdict(result) != raw:
        raise DataCorruptionError('请求 owner 绑定越界')
    return result


# LLM: 仅首次认证入口调用；纯队列替身无 Agent 不做身份裁决，生产宿主必须存在。已有冻结字段不能改绑。
#   接入面与 owner 同时冻结：只取 /ask 入口按可信头绑定的值，正文自带的同名宿主键先被丢弃，未声明时不写键（旧载荷不变）。
# 函数用途: 在原载荷添加准确 owner、规范目录编号与接入面，不创建用户或会话。
def bind_request_owner(agent: object, payload: dict) -> dict:
    payload = _with_request_surface(payload)
    if agent is None:
        return payload
    from .request_worker import _resolve_request_owner_identity
    owner = _resolve_request_owner_identity(agent, payload)
    encoded = asdict(owner)
    expected = (payload.get('metadata') or {}).get(REQUEST_OWNER_KEY)
    if expected is not None and expected != encoded:
        raise DataCorruptionError('入站与 Gateway owner 归属不一致')
    return {**payload, REQUEST_OWNER_KEY: encoded, 'owner_id': resolve_owner_home(agent.home_paths.root, owner).owner_id}


# LLM: 宿主键只能来自本次入口绑定；客户端正文里的同名键无论真假都丢弃，避免把自报值当成可信声明。
# 函数用途: 按当前 /ask 绑定写入或移除请求载荷中的接入面宿主键。
def _with_request_surface(payload: dict) -> dict:
    surface = current_ask_surface()
    if not surface and REQUEST_SURFACE_KEY not in payload:
        return payload
    prepared = {key: value for key, value in payload.items() if key != REQUEST_SURFACE_KEY}
    if surface:
        prepared[REQUEST_SURFACE_KEY] = surface
    return prepared


_BASE_OWNER_CHANNELS = frozenset({"local", "cli", "chat", "gateway-cli", "http"})
# IM 管理员身份只接受 adapter 明确标成一对一私聊的结构化 chat_type；缺失或群聊一律不匹配。
_ADMIN_CHANNEL_CHAT_TYPES = frozenset({"p2p", "private"})


# LLM: 只读 adapter 经认证 /ask 带来的结构化 user_id、metadata.channel、metadata.channel_chat_type；本机基础通道、
#   匿名、缺 chat_type 或群聊都返回 None。不看昵称、会话名或正文。
# 函数用途: 取出一条请求的 IM 私聊身份 (channel, user_id)，供管理员绑定匹配与 /admin 作用域检查共用。
def private_channel_identity(request_payload: dict) -> tuple[str, str] | None:
    meta = request_payload.get("metadata") if isinstance(request_payload.get("metadata"), dict) else {}
    user_id = str(request_payload.get("user_id") or meta.get("user_id") or "").strip()
    channel = str(meta.get("channel") or "").strip().casefold()
    chat_type = str(meta.get("channel_chat_type") or "").strip().lower()
    if not user_id or user_id == "anonymous" or not channel or channel in _BASE_OWNER_CHANNELS:
        return None
    if chat_type not in _ADMIN_CHANNEL_CHAT_TYPES:
        return None
    return channel, user_id


# LLM: 开关读显式配置，基础owner必须正是local/main；C与Agent不能各自推导另一管理员目标。
# 函数用途: 在不物化Agent时复用原管理员私聊启用条件。
def _admin_channel_identity_enabled_for_config(config) -> bool:
    if not bool(getattr(config, "admin_channel_identity_enabled", False)):
        return False
    return owner_resolver.owner_identity_from_config(config) == owner_resolver.OwnerIdentity.local_main()


# LLM: Agent查询与C查询共用唯一安全绑定读；此适配只传真实配置/根，不从请求或模型声明构造宿主。
# 函数用途: 返回本请求命中的管理员 IM 身份绑定；不是已绑定的管理员私聊时返回 None。
def admin_channel_identity_for_request(agent, request_payload: dict):
    return _admin_channel_identity_from_config(
        getattr(agent, "config", None), getattr(getattr(agent, "home_paths", None), "root", None), request_payload,
    )


# LLM: 只认原私聊字段及当前local/main管理员目标；C快照须是原typed只读载体，默认沿原find读取，不以角色、群或版本补权限。
# 函数用途: 供C和原Agent同源匹配管理员私聊，不创建业务目录，沿原安全读取次数与权限门。
def _admin_channel_identity_from_config(config, home_root, request_payload: dict, *, binding_snapshot=None):
    identity = private_channel_identity(request_payload) if isinstance(request_payload, dict) else None
    if identity is None or not _admin_channel_identity_enabled_for_config(config):
        return None
    if not home_root:
        return None

    if binding_snapshot is not None:
        if type(binding_snapshot) is not admin_channel_identity.AdminChannelIdentitySnapshot:
            raise ValueError("admin_binding_snapshot_required")
        return next((item for item in binding_snapshot.identities if (item.channel, item.user_id) == identity), None)

    return admin_channel_identity.find_admin_channel_identity(home_root, *identity)
