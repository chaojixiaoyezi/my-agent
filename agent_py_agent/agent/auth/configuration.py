# LLM: Gateway认证配置只有此构造/部署检查入口，CLI恢复预检和真实HTTP监听必须共用；不读取秘密或创建监听/账本。
# 模块用途: 防止漏接middleware或IM关闭owner分流形成管理员共享入口，只保留明确无多owner、无IM声明的单机模式。
from __future__ import annotations

from ipaddress import IPv6Address, ip_address

from .manager import AuthManager
from .middleware import AuthMiddleware


class AuthConfigurationError(RuntimeError):
    """认证或 owner 部署配置不安全，诊断只包含固定文案。"""

    error_code = 'AUTH_CONFIGURATION_UNSAFE'

    def __init__(self, reason_code: str, message: str):
        self.reason_code = reason_code
        super().__init__(f'Gateway 配置不可安全启动（{self.error_code} / {reason_code}）。{message}')


def _is_loopback_host(host: str) -> bool:
    name = (host or '').strip().lower().strip('[]')
    if name == 'localhost':
        return True
    try:
        address = ip_address(name)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def validate_gateway_auth_listener(bind_host: str, *, auth_enabled: bool) -> None:
    """校验配置候选或真实 HTTP 监听地址。"""
    if not auth_enabled and not _is_loopback_host(bind_host):
        raise AuthConfigurationError(
            'nonloopback_without_auth',
            '非回环 HTTP 监听要求 auth_enabled: true。纯本机单用户部署可将 gateway_bind_host 设为 127.0.0.1。',
        )


# LLM: 仅字面False表示明确关闭认证，缺配置默认保护；声明与当前凭据可用性分离，不解析消息或解引用secret。
#   显式依赖不得用disabled manager抵触启用配置，但合法调用方的token和manager不被替换。
#   IM关闭分流会把USER请求赋给管理员owner，必须在恢复/绑定前拒；scoping/manager真值沿实际消费者，单机例外仍须字面False。
# 函数用途: 检查原部署配置与注入依赖是否满足认证边界，返回是否需原middleware；失败不写盘、不恢复任务。
def validate_gateway_auth_configuration(config: object, middleware: AuthMiddleware | None = None) -> bool:
    enabled = getattr(config, 'auth_enabled', True) is not False
    scope_value = getattr(config, 'gateway_per_user_owner_scoping', True)
    scoped = bool(scope_value)
    fields = ('feishu_app_id', 'feishu_app_secret', 'feishu_verification_token', 'feishu_encrypt_key',
              'qq_app_id', 'qq_app_secret')
    declared_im = any(str(getattr(config, field, '') or '').strip() for field in fields)
    if declared_im and not scoped:
        raise AuthConfigurationError(
            'im_without_owner_scoping',
            '已声明 IM 通道。请启用 gateway_per_user_owner_scoping，或移除 IM 通道声明。',
        )
    if not enabled:
        if scope_value is not False:
            raise AuthConfigurationError(
                'multiowner_without_auth',
                '多 owner 隔离要求 auth_enabled: true。纯本机单用户部署须关闭多 owner 隔离并移除 IM 通道声明。',
            )
        return False
    if middleware is not None and not bool(getattr(middleware.auth_manager, 'auth_enabled', True)):
        raise AuthConfigurationError('middleware_disabled', '请为 auth_enabled: true 装配已启用鉴权的中间件。')
    return True


def validate_configured_gateway_auth(config: object) -> None:
    """按配置预检鉴权和已启用的 HTTP 监听，监听关闭时不检查绑定地址。"""
    auth_enabled = validate_gateway_auth_configuration(config)
    if (getattr(config, 'gateway_port', 0) or 0) > 0:
        validate_gateway_auth_listener(getattr(config, 'gateway_bind_host', '127.0.0.1'), auth_enabled=auth_enabled)


# LLM: 原CLI构造点传入同一可热刷配置及兼容flag；middleware逐请求读取身份要求，角色、部署token与G1绑定不变。
# 函数用途: 按配置创建受保护middleware，合法单机返回None，不提前读凭据或建立另一身份协议。
def build_gateway_auth_middleware(config: object) -> AuthMiddleware | None:
    if not validate_gateway_auth_configuration(config):
        return None
    manager = AuthManager(admin_user_id=getattr(config, 'admin_user_id', 'admin'), auth_enabled=True)
    return AuthMiddleware(manager, auth_token=getattr(config, 'gateway_auth_token', ''),
                          edge_identity_required=bool(getattr(config, "gateway_edge_identity_required", False)), config=config)
