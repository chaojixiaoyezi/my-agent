# LLM: /portal-auth/* 登记在独立控制车道（http_lanes.HTTP_CONTROL_ROUTES），不经普通执行池、模型推理或会话执行锁。
#   顺序固定：先核传输（回环或直接 TLS）、拒绝浏览器 Origin、再核门户令牌，之后才读正文；portal_id 只取自已验证令牌。
#   响应、审计与日志都不含密码、散列、盐、令牌或宿主路径；每次核验与失败尝试都写脱敏审计账，成功结果入账失败时失败关闭。
# 模块用途: 受信任门户的统一密码核验、会话复核与就绪查询 HTTP 入口。
from __future__ import annotations

import ipaddress
import re
import sqlite3
import ssl
from pathlib import Path

from ..auth.middleware import _handler_peer_ip, _is_loopback_peer
from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import REQUEST_MAX_BYTES, strict_json
from ..user_space import portal_identity as identity
from ..user_space.owner_access import is_complete_local_admin_owner
from ..user_space.portal_credentials import PortalCredentialError, authenticate_portal_token

# 门户令牌请求头；值为管理员经 `my-agent credentials portal-create` 取得的 <portal_id>.<secret>。
PORTAL_TOKEN_HEADER = "X-My-Agent-Portal-Token"
# 用户名最长 128 个字符：远长于管理员、本地账号与飞书登录账号名的合法长度，同时约束审计记录体积。
PORTAL_USERNAME_MAX_CHARS = 128
_PWD_FP = re.compile(r"[0-9a-f]{1,64}")
_REFUSALS = {
    "PORTAL_AUTH_REQUIRED": (401, "缺少或无效的门户凭据。请在 X-My-Agent-Portal-Token 头携带管理员签发的门户令牌。"),
    "PORTAL_TRANSPORT_FORBIDDEN": (403, "跨主机调用须经 TLS；当前 Gateway 只接受本机回环或直接 TLS 连接。请在本机部署反向代理或经回环调用。"),
    "PORTAL_ORIGIN_FORBIDDEN": (403, "门户认证接口只供服务端调用，不接受浏览器跨源请求。请从门户后端发起调用。"),
    "PORTAL_AUTH_REQUEST_INVALID": (400, "请求格式不符合门户认证接口合同。请按文档提交字段完整、类型正确的 JSON。"),
}


# 函数用途: 构造本入口自身的拒绝错误。
def _refuse(code: str) -> identity.PortalAuthError:
    status, message = _REFUSALS[code]
    return identity.PortalAuthError(code, status, message)


# LLM: 只服务以本机管理员为基 owner 的宿主根；其它部署失败关闭。
# 函数用途: 取得身份存储所在的宿主根。
def _root(server) -> Path:
    home = getattr(getattr(server, "agent", None), "home_paths", None)
    root = getattr(home, "root", None)
    if not isinstance(root, Path) or not is_complete_local_admin_owner(home):
        raise identity.portal_error("PORTAL_AUTH_UNAVAILABLE")
    return root


# LLM: 传输与 Origin 先于凭据核验；门户令牌必须恰好一个，散列核验失败与未登记不区分。
# 函数用途: 核验调用方是经认证的受信任门户并返回其 portal_id。
def _authorize(handler, root: Path) -> str:
    if (not _is_loopback_peer(_handler_peer_ip(handler) or "")
            and not isinstance(getattr(handler, "connection", None), ssl.SSLSocket)):
        raise _refuse("PORTAL_TRANSPORT_FORBIDDEN")
    if handler.headers.get_all("Origin"):
        raise _refuse("PORTAL_ORIGIN_FORBIDDEN")
    tokens = handler.headers.get_all(PORTAL_TOKEN_HEADER, [])
    if len(tokens) != 1:
        raise _refuse("PORTAL_AUTH_REQUIRED")
    try:
        portal_id = authenticate_portal_token(root, tokens[0].strip())
    except PortalCredentialError:
        raise identity.portal_error("PORTAL_AUTH_UNAVAILABLE") from None
    if portal_id is None:
        raise _refuse("PORTAL_AUTH_REQUIRED")
    return portal_id


# 函数用途: 读取长度明确、字段闭合的 JSON 对象正文。
def _json_body(handler, required: set[str], optional: set[str]) -> dict:
    lengths = handler.headers.get_all("Content-Length", [])
    if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
            or handler.headers.get("Transfer-Encoding") is not None
            or handler.headers.get_content_type() != "application/json"):
        raise _refuse("PORTAL_AUTH_REQUEST_INVALID")
    length = int(lengths[0])
    if not 0 < length <= REQUEST_MAX_BYTES:
        raise _refuse("PORTAL_AUTH_REQUEST_INVALID")
    raw = handler.rfile.read(length)
    try:
        data = strict_json(raw) if len(raw) == length else None
    except HostAPIError:
        data = None
    if type(data) is not dict or not required <= data.keys() or data.keys() - required - optional:
        raise _refuse("PORTAL_AUTH_REQUEST_INVALID")
    return data


# 函数用途: 校验用户名为有界可打印文本。
def _username(value: object) -> str:
    if type(value) is not str or not 0 < len(value) <= PORTAL_USERNAME_MAX_CHARS or not value.isprintable():
        raise _refuse("PORTAL_AUTH_REQUEST_INVALID")
    return value


# 函数用途: 处理 POST /portal-auth/verify-password。
def _verify(handler, root: Path, portal_id: str, audit: dict) -> tuple[dict, str]:
    data = _json_body(handler, {"username", "password", "client_ip"}, {"totp_code"})
    audit["target"] = _username(data["username"])
    try:
        audit["client_ip"] = str(ipaddress.ip_address(data["client_ip"])) if type(data["client_ip"]) is str else None
    except ValueError:
        audit["client_ip"] = None
    if (audit["client_ip"] is None or type(data["password"]) is not str or not data["password"]
            or data.get("totp_code") is not None and type(data["totp_code"]) is not str):
        raise _refuse("PORTAL_AUTH_REQUEST_INVALID")
    principal = identity.verify_portal_password(root, data["username"], data["password"], portal_id=portal_id,
                                                totp_code=data.get("totp_code"))
    audit["auth_source"], audit["target"] = principal.auth_source, principal.username
    audit["target_resolved"] = True
    return {"ok": True, "principal": principal.to_dict()}, "OK"


# 函数用途: 处理 POST /portal-auth/introspect。
def _introspect(handler, root: Path, portal_id: str, audit: dict) -> tuple[dict, str]:
    data = _json_body(handler, {"owner_id", "username", "auth_source", "revision", "pwd_fp"}, set())
    audit["target"] = _username(data["username"])
    if (data["auth_source"] not in identity.PORTAL_AUTH_SOURCES or type(data["owner_id"]) is not str
            or type(data["revision"]) is not int or type(data["pwd_fp"]) is not str
            or _PWD_FP.fullmatch(data["pwd_fp"]) is None):
        raise _refuse("PORTAL_AUTH_REQUEST_INVALID")
    audit["auth_source"] = data["auth_source"]
    result = identity.introspect_portal_session(root, data)
    return {"ok": True, **result}, str(result["reason_code"])


# 函数用途: 处理 GET /portal-auth/status。
def _status(handler, root: Path, portal_id: str, audit: dict) -> tuple[dict, str]:
    return {"ok": True, **identity.portal_auth_status(root)}, ""


# LLM: 审计在写回前完成；成功结果无法入账时改回 503，不把未留痕的核验结论交给门户。状态查询成功不入账。
# 函数用途: 统一授权、执行、审计与写回。
def _dispatch(handler, server, route: str, action) -> None:
    audit = {"route": route, "portal_id": None, "peer_ip": _handler_peer_ip(handler), "client_ip": None,
             "target": None, "auth_source": None}
    root = None
    try:
        root = _root(server)
        audit["portal_id"] = _authorize(handler, root)
        body, result_code = action(handler, root, audit["portal_id"], audit)
        status = 200
    except identity.PortalAuthError as error:
        status, body, result_code = error.status, error.body(), error.code
    except HostAPIError as error:
        mapped = identity.PortalAuthError(error.code, error.status, error.message)
        status, body, result_code = mapped.status, mapped.body(), mapped.code
    except (OSError, sqlite3.Error):
        error = identity.portal_error("PORTAL_AUTH_UNAVAILABLE")
        status, body, result_code = error.status, error.body(), error.code
    except (ValueError, OverflowError, RecursionError):
        error = _refuse("PORTAL_AUTH_REQUEST_INVALID")
        status, body, result_code = error.status, error.body(), error.code
    if root is not None and result_code:
        # 未经核验解析的输入用户名不入账原文（可能是误填的密码），只记现存账号名或带密钥摘要。
        if not audit.pop("target_resolved", False) and audit["target"] is not None:
            try:
                audit["target"], audit["target_digest"] = identity.portal_audit_target(root, audit["target"])
            except (HostAPIError, OSError, ValueError, TypeError, sqlite3.Error):
                audit["target"], audit["target_digest"] = None, None
        try:
            identity.record_portal_auth_event(root, {**audit, "result_code": result_code})
        except OSError:
            if status == 200:
                error = identity.portal_error("PORTAL_AUTH_UNAVAILABLE")
                status, body = error.status, error.body()
    handler._send_json(status, body)


# 函数用途: POST /portal-auth/verify-password 入口。
def handle_portal_auth_verify_password(handler, server) -> None:
    _dispatch(handler, server, "verify-password", _verify)


# 函数用途: POST /portal-auth/introspect 入口。
def handle_portal_auth_introspect(handler, server) -> None:
    _dispatch(handler, server, "introspect", _introspect)


# 函数用途: GET /portal-auth/status 入口。
def handle_portal_auth_status(handler, server) -> None:
    _dispatch(handler, server, "status", _status)
