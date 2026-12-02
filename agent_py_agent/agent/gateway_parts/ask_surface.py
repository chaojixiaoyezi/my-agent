# LLM: 信任规则：接入面只认已通过 /ask 原宿主凭据门（AuthMiddleware.check_trusted：本机或部署 Gateway 凭据、身份头无冲突）
#   的入口进程写在 X-Surface 头里的单个结构化标识；不可信来源在分发层已被 403，到不了这里。正文与 metadata 不是声明通道，
#   其中的同名字段一律不读，宿主请求键由 request_owner_binding 在首次受理时按本绑定覆盖。头格式非法或多值一律
#   400 INVALID_ARGUMENTS，未开始执行。未声明即通用接入面，飞书适配器与终端不需要发送任何新字段。
#   接入面只收窄 MCP 目录或让已授权工具首轮直出，不授予执行、角色、owner 或审批。
# 模块用途: Gateway /ask 的接入面声明入口：校验后在本次 HTTP 处理期间绑定，再交给原 ask 处理器。
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from ..tooling.mcp_surface import SurfaceIdentifierError, validated_surface

REQUEST_SURFACE_HEADER = "X-Surface"
REQUEST_SURFACE_KEY = "host_request_surface.v1"
_ASK_SURFACE: ContextVar[str] = ContextVar("gateway_ask_surface", default="")


# LLM: 遍历原始头副本而不是 dict 合并，重复声明（即使同值）也拒绝；值不做 strip 或大小写归一。
# 函数用途: 读取并校验请求声明的接入面；未声明返回空串，非法时抛 SurfaceIdentifierError。
def declared_request_surface(headers) -> str:
    values = [value for key, value in headers.items() if str(key or "").casefold() == REQUEST_SURFACE_HEADER.casefold()]
    if not values:
        return ""
    if len(values) != 1:
        raise SurfaceIdentifierError("X-Surface 只能声明一次")
    return validated_surface(values[0])


# LLM: 绑定只覆盖原 ask 处理器同步执行的这一段；退出复位，同一连接上的下一请求不会继承。
# 函数用途: 在一次 /ask 处理期间绑定已校验的接入面。
@contextmanager
def ask_surface_scope(surface: str) -> Iterator[None]:
    token = _ASK_SURFACE.set(surface)
    try:
        yield
    finally:
        _ASK_SURFACE.reset(token)


# 函数用途: 读取当前 /ask 处理期间绑定的接入面；不在作用域内时为空串（通用接入面）。
def current_ask_surface() -> str:
    return _ASK_SURFACE.get()


# LLM: 分发层已按 credential 档完成原来源校验；这里只校验头格式，原 ask 处理器（含测试替身）照旧经实例方法调用。
# 函数用途: /ask 路由入口：校验 X-Surface 后在绑定作用域内执行原 ask 处理器。
def handle_surface_ask(handler, server) -> None:
    del server
    try:
        surface = declared_request_surface(handler.headers)
    except SurfaceIdentifierError as exc:
        handler._send_json(400, {"ok": False, "error_code": "INVALID_ARGUMENTS", "effect_outcome": "not_started",
                                 "message": f"{exc}。未声明时按通用接入面处理。"})
        return
    with ask_surface_scope(surface):
        handler._handle_ask()
