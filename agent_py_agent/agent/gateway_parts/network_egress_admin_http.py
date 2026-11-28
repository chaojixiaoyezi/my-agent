"""管理出站策略的独立 HTTP 入口，认证在读取参数前完成。"""

from __future__ import annotations

import re
import ssl
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ..auth.middleware import _handler_peer_ip, _is_loopback_peer
from ..auth.models import Role
from ..common.global_write_guard import GlobalWriteInWorkerError, require_global_writer
from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import REQUEST_MAX_BYTES, strict_json
from ..user_space.admin_password import verify_admin_password
from ..user_space.owner_access import is_complete_local_admin_owner
from ..user_space.owner_resolver import OwnerIdentity, owner_identity_from_config
from . import network_egress_admin as service
from .control_plane import GatewayControlPlane
from .multiprocess_coordinator import (
    CoordinatorUnavailable,
    pin_coordinator_commit,
    retire_coordinator_commit,
    serving_coordinator,
)

# 仅在具名管理员的本机或直接 TLS 连接上接受已有管理员密码作为本次调用的证明。
_ADMIN_PASSWORD_HEADER = "X-My-Agent-Admin-Password"


def _deny():
    return service.NetworkEgressAdminError(403, "ADMIN_AUTHORITY_REQUIRED",
        "请从受保护的宿主连接使用具名管理员身份及原管理员密码。可用 my-agent admin-password set 配置。")


def _single_header(headers, name):
    values = headers.get_all(name, [])
    if len(values) > 1:
        raise _deny()
    return values[0].strip() if values else ""


def _active_control_lease(control):
    lease = serving_coordinator(control.paths.root)
    controller = control.controller()
    if (lease is None or lease.control_plane is not control or controller is None or not controller.active()):
        raise service.NetworkEgressAdminError(503, "COORDINATOR_CONTEXT_REQUIRED", "请连接当前在役 Gateway 协调器。")
    return lease


def _authority_root(server):
    control = getattr(server, "control_plane", None)
    if control is not None:
        if (type(control) is not GatewayControlPlane or control.paths is not server.paths
                or owner_identity_from_config(control.config) != OwnerIdentity.local_main()
                or not isinstance(control.home_root, Path)):
            raise _deny()
        _active_control_lease(control)
        return control.home_root, control
    agent = getattr(server, "agent", None)
    home = getattr(agent, "home_paths", None)
    root = getattr(home, "root", None)
    if not isinstance(root, Path) or not is_complete_local_admin_owner(home):
        raise _deny()
    return root, None


@contextmanager
def _commit_scope(control):
    if control is None:
        yield
        return
    lease = _active_control_lease(control)
    try:
        with lease._lifecycle_gate:
            if _active_control_lease(control) is not lease:
                raise CoordinatorUnavailable("COORDINATOR_CONTEXT_REQUIRED")
            pin = pin_coordinator_commit(lease, ("network_egress_admin",))
    except CoordinatorUnavailable as exc:
        raise service.NetworkEgressAdminError(503, "COORDINATOR_CONTEXT_REQUIRED",
                                            "请连接当前在役 Gateway 协调器。") from exc
    try:
        yield
    finally:
        retire_coordinator_commit(lease, pin)


def _authorize(handler, server):
    middleware = getattr(handler, "_auth_middleware", None)
    if middleware is None or server is None:
        raise _deny()
    headers = handler.headers
    peer = _handler_peer_ip(handler)
    try:
        require_global_writer("network_egress_admin")
    except GlobalWriteInWorkerError as exc:
        raise _deny() from exc
    root, control = _authority_root(server)
    if not _is_loopback_peer(peer) and not isinstance(getattr(handler, "connection", None), ssl.SSLSocket):
        raise _deny()
    # 同源比较只采信实际 Host，不采信客户端转发头。
    origin = _single_header(headers, "Origin")
    if origin:
        try:
            parsed = urlsplit(origin)
        except ValueError as exc:
            raise _deny() from exc
        if parsed.scheme not in {"http", "https"} or parsed.netloc != _single_header(headers, "Host"):
            raise _deny()
    user = _single_header(headers, middleware.HEADER_USER_ID)
    channel = _single_header(headers, middleware.HEADER_CHANNEL)
    chat_type = _single_header(headers, "X-Channel-Chat-Type")
    if (not user or user != middleware.auth_manager.admin_user_id or channel not in {"chat", "cli", "terminal", "web"}
            or chat_type not in {"", "p2p", "private"}
            or not middleware.check_trusted(headers, peer)
            or middleware.get_permission(headers, peer).role is not Role.ADMIN):
        raise _deny()
    password = _single_header(headers, _ADMIN_PASSWORD_HEADER)
    if not password:
        raise _deny()
    try:
        check = verify_admin_password(root, password, attempt_key="network-egress-admin")
    except (OSError, ValueError, RuntimeError) as exc:
        raise _deny() from exc
    if not check.ok:
        raise _deny()
    return root, control


def _query(handler, allowed):
    try:
        fields = parse_qs(urlsplit(handler.path).query, keep_blank_values=True, max_num_fields=len(allowed))
    except ValueError as exc:
        raise service.invalid_request("query", "请只提供受支持的单值查询字段。") from exc
    if fields.keys() - allowed:
        raise service.invalid_request("query", "请移除不受支持的查询字段。")
    for key, values in fields.items():
        if len(values) != 1 or not values[0]:
            raise service.invalid_request(key, "请只传一个非空值。")
    return {key: values[0] for key, values in fields.items()}


def _limit(params, maximum):
    value = params.get("limit", str(maximum))
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= maximum:
        raise service.invalid_request("limit", f"请传 1 到 {maximum} 的整数。")
    return int(value)


def _json_body(handler):
    lengths = handler.headers.get_all("Content-Length", [])
    if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
            or handler.headers.get("Transfer-Encoding") is not None
            or handler.headers.get("Content-Encoding") is not None
            or handler.headers.get_content_type() != "application/json"):
        raise service.invalid_request("body", "请提交一个长度明确的 application/json 请求体。")
    length = int(lengths[0])
    if not 0 < length <= REQUEST_MAX_BYTES:
        raise service.invalid_request("body", "请提交非空且在大小限制内的 JSON 请求体。")
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise service.invalid_request("body", "请重新发送完整的 JSON 请求体。")
    try:
        return strict_json(raw)
    except HostAPIError as exc:
        raise service.invalid_request("body", "请发送无重复字段的标准 JSON 对象。") from exc


def _dispatch(handler, server, action, *, mutating=False):
    from .http_service import HTTPReadDeadlineExpired, cooperative_http_read

    try:
        root, control = _authorize(handler, server)
        if mutating:
            result = action(root, handler, control)
        else:
            try:
                with cooperative_http_read(handler):
                    result = action(root, handler)
            except HTTPReadDeadlineExpired as exc:
                raise service.NetworkEgressAdminError(
                    503, "GATEWAY_HTTP_READ_DEADLINE_EXPIRED", "只读查询超过请求时限，未提交变更，请重新发起查询。", retry=True,
                ) from exc
    except service.NetworkEgressAdminError as error:
        body = {"ok": False, "error_code": error.code, "effect_outcome": error.effect,
                "next_action": error.next_action, "retry": error.retry}
        if error.digest:
            body["permissions_sha256"] = error.digest
        if error.field:
            body["field"] = error.field
        handler._send_json(error.status, body)
        return
    except (ValueError, OverflowError, RecursionError):
        handler._send_json(422, {"ok": False, "error_code": "INVALID_NETWORK_POLICY_REQUEST",
            "field": "request", "effect_outcome": "not_started", "retry": False,
            "next_action": "请求无法按原格式解析，请重新获取当前策略后提交标准 JSON 或查询参数。"})
        return
    handler._send_json(200, {"ok": True, **result})


def _list(root, handler):
    params = _query(handler, {"limit", "cursor"})
    return service.list_owner_network(root, limit=_limit(params, service.MAX_EGRESS_ADMIN_PAGE_SIZE), cursor=params.get("cursor"))


def _get(root, handler):
    params = _query(handler, {"owner_id"})
    return {"policy": service.get_owner_network(root, params.get("owner_id"))}


def _update(root, handler, control):
    from .io import gateway_request_remaining_seconds

    _query(handler, set())
    data = _json_body(handler)
    if isinstance(data, dict) and "delegated_scope" in data:
        raise _deny()
    remaining = gateway_request_remaining_seconds()
    deadline = None if remaining is None else time.monotonic() + remaining
    with _commit_scope(control):
        return service.update_owner_network(root, data, actor_owner_id="local/main", deadline_s=deadline)


def _audit(root, handler):
    from ..attempt.egress_audit import EGRESS_AUDIT_PAGE_MAX

    params = _query(handler, {"owner_id", "decision", "limit", "cursor"})
    return service.list_egress_audit(root, owner_id=params.get("owner_id"), decision=params.get("decision"),
                                    limit=_limit(params, EGRESS_AUDIT_PAGE_MAX), cursor=params.get("cursor"))


def handle_network_egress_list(handler, server):
    _dispatch(handler, server, _list)


def handle_network_egress_get(handler, server):
    _dispatch(handler, server, _get)


def handle_network_egress_update(handler, server):
    _dispatch(handler, server, _update, mutating=True)


def handle_network_egress_audit(handler, server):
    _dispatch(handler, server, _audit)
