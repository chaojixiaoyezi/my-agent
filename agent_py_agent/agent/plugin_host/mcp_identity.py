# LLM: 全局MCP身份凭据唯一领域实现：动作只认user_space.identity.resolve且只解析绑定owner本人；请求体、as_user与用户会话都不能选owner。
#   每次请求现读账号启用状态、维护状态与管理员停用标记，不缓存有效性；全部拒绝都发生在写入之前，副作用固定not_started。
#   身份解析复用门户同一实现（gateway_composition.identity_resolve_result），只追加角色与审计组事实，不给任何写入、文件或跨owner能力。
# 模块用途: 校验全局MCP身份凭据请求，返回绑定owner的规范身份、角色与审计组成员事实。
from __future__ import annotations

from .errors import HostAPIError

IDENTITY_ACTION = "user_space.identity.resolve"
# 账号现读失败时按原错误码给出的固定说明；文案不含身份、路径或底层异常。
_OWNER_MESSAGES = {
    "USER_DISABLED": "绑定账号已被管理员停用，MCP 身份凭据暂不可用；本次请求未执行（not_started）。账号恢复启用后再重试；若该 MCP 客户端已随停用关闭，重新启动后会发放新凭据。",
    "USER_NOT_FOUND": "绑定账号不存在或未登记，无法解析身份；本次请求未执行（not_started）。请管理员核对账号后重启该 MCP 客户端。",
    "STORE_UNAVAILABLE": "账号状态暂时无法读取；本次请求未执行（not_started），可稍后原样重试。",
}
_OWNER_FALLBACK_MESSAGE = "绑定账号当前不能解析身份；本次请求未执行（not_started）。请管理员核对账号状态后重启该 MCP 客户端。"


# LLM: 文案只说明唯一可用动作和改用方式，不回显请求动作、令牌或owner。
# 函数用途: 构造身份凭据越出唯一动作、入口或主题时的403拒绝。
def scope_denied() -> HostAPIError:
    return HostAPIError("HOST_IDENTITY_SCOPE_DENIED", 403, message=(
        "MCP 身份凭据只允许调用 user_space.identity.resolve；本次请求未执行（not_started）。"
        "其它宿主能力须使用插件授权令牌，不能改用身份凭据重试。"))


# 函数用途: 构造身份凭据试图指定其它owner或目标时的403拒绝。
def _target_denied() -> HostAPIError:
    return HostAPIError("HOST_IDENTITY_TARGET_DENIED", 403, message=(
        "MCP 身份凭据只能解析绑定账号本人：payload 必须是空对象，且不能带 as_user 或 X-Plugin-User-Session；"
        "本次请求未执行（not_started），请改用空 payload 重试。"))


# 函数用途: 把账号现读失败转换为带固定说明、未开始副作用的同码错误。
def _owner_error(code: str, status: int) -> HostAPIError:
    return HostAPIError(code, status, message=_OWNER_MESSAGES.get(code, _OWNER_FALLBACK_MESSAGE))


# LLM: 只要正文给出了动作名且不是唯一允许动作，就先按越权403拒绝（不因其它字段形状先报400）；再拒绝任何目标选择
#   （非空payload、as_user、用户会话头）；最后复用原decode_call对唯一允许动作做规范校验。没有动作名的坏正文仍按原400。
# 函数用途: 解析并核验一次身份凭据调用，越出范围或携带目标即拒绝。
def check_identity_call(raw: bytes, *, user_session: str | None) -> None:
    from .contracts import decode_call
    from .schemas import strict_json

    row = strict_json(raw)
    row = row if type(row) is dict else {}
    action = row.get("action")
    if type(action) is str and action != IDENTITY_ACTION:
        raise scope_denied()
    payload = row.get("payload")
    if type(payload) is dict and payload or "as_user" in row or user_session is not None:
        raise _target_denied()
    decode_call(raw)


# LLM: 管理员计为审计组成员（与审计名册、宿主执行策略同口径）；本地普通账号读登记标记；飞书用户不属审计组。
#   本地账号走原require_enabled，飞书用户走原owner_state（目录与维护状态），再读原工具策略的管理员停用标记，任一失败即拒绝。
# 函数用途: 现读绑定owner的启用状态，返回(规范home, 角色, 是否审计组成员)。
def live_owner_facts(owner):
    from ..audit_group.access_policy import AuditGroupError, current_tool_policy
    from ..auth.models import Role
    from ..user_space.local_user_store import LocalUserStore
    from ..user_space.owner_resolver import OwnerIdentity
    from .owner_context import owner_state, validate_local_user_id

    identity = owner.identity
    store = LocalUserStore(owner.root)
    try:
        if identity == OwnerIdentity.local_main():
            home, role, member = owner, Role.ADMIN.value, True
        elif identity.provider == "local":
            try:
                uid = validate_local_user_id(identity.owner_id)
            except HostAPIError:
                raise HostAPIError("USER_NOT_FOUND", 404) from None
            user = store.require_enabled(uid)
            home, role, member = store.owner_home(user.user_id), Role.USER.value, user.in_audit_group is True
        else:
            home, _revision = owner_state(store, identity)
            role, member = Role.USER.value, False
        _policy, controls = current_tool_policy(owner.root, home)
    except AuditGroupError:
        raise _owner_error("STORE_UNAVAILABLE", 503) from None
    except HostAPIError as error:
        raise _owner_error(error.code, error.status) from None
    if controls.get("disabled", False) is not False:
        raise _owner_error("USER_DISABLED", 403)
    return home, role, member


# LLM: 只解析本人（空目标），飞书认证仅由宿主传入；结果在门户同形结果上追加角色与审计组事实。
# 函数用途: 为一枚存活的MCP身份凭据生成绑定owner本人的身份结果。
def resolve_identity(grant, credentials=None) -> dict:
    from .gateway_composition import identity_resolve_result

    home, role, member = live_owner_facts(grant.owner)
    data = identity_resolve_result(home, grant.owner.identity, {}, credentials)
    return {**data, "role": role, "in_audit_group": member}
