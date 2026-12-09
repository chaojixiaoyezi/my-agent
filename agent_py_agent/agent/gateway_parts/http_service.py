# LLM: 真实Agent认证配置与CLI共用原factory，漏middleware不得降为无鉴权；HTTP传输沿唯一结构化分发表，观察复用同一路由模板；启动先确保/绑定持久凭据，秘密不进状态、日志或环境。
# 模块用途: 提供有界Gateway HTTP监听器；单向推送独立鉴权，不能进入其它路由。
from __future__ import annotations

"""HTTP service for gateway using a bounded standard-library HTTP server.

这个文件实现 gateway 的 HTTP 接口：POST /ask、POST /control、GET /control-status/<id>、
GET /result/<id>、GET /progress/<id>、GET /status、POST /stop、POST /client/models（私有模型配置，不入聊天队列）。
用标准库 http.server + 固定 daemon worker 池实现有界并发。
支持多租户鉴权：外部通道请求需要 X-User-Id / X-Channel header。
"""

# 路由导入按对外 HTTP 分组顺序排列，保持和下方分派表一致。
# ruff: noqa: I001

import builtins
import errno
import importlib
import inspect
import itertools
import json
import logging
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from operator import attrgetter
from pathlib import Path
from socketserver import _SocketWriter
from typing import TYPE_CHECKING, Any

from ..auth.configuration import (
    build_gateway_auth_middleware,
    validate_gateway_auth_configuration,
    validate_gateway_auth_listener,
)
from ..auth.middleware import compatible_gateway_headers, require_trusted_source
from ..common import hot_json
from ..common.cancellation import (
    CancellationToken, ToolCancelled, bind_cancellation_token, current_cancellation_token,
)
from ..common.direct_socket_io import makefile_rb
from ..common.fast_dataclass import fast_frozen
from ..runtime_errors import runtime_error_report
from ..settings.defaults import config_value_or_default
from . import http_handlers, openai_compat_routes
from .bounded_http_server import GatewayBoundedHTTPServer
from .http_handlers import (
    handle_admin_summary,
    handle_ask,
    handle_client_history,
    handle_client_notices,
    handle_client_memory,
    handle_client_agent_guidance,
    handle_client_agent_permission,
    handle_client_agent_stop,
    handle_client_agent_view,
    handle_control,
    handle_control_status,
    handle_input_status,
    handle_progress,
    handle_result,
    handle_session_bind,
    handle_session_channels,
    handle_status,
    collect_gateway_status,
    _STATUS_COUNTS_REFRESH_SECONDS,
    handle_stop,
    send_gateway_lock_busy,
)
from . import http_lanes
from .io import (
    GatewayLockDeadlineExpired,
    gateway_http_effect_reference,
    gateway_request_deadline_scope,
    gateway_request_effect_started,
    gateway_request_remaining_seconds,
    gateway_request_response_committed,
    update_json_file_atomic,
)
from .local_client_token import LocalClientCredentialError, ensure_local_client_credential
from .http_routes import GATEWAY_HTTP_ROUTES as GATEWAY_HTTP_ROUTES, match_gateway_http_route
from ..path_access_policy import agent_home_root_for_owner

if TYPE_CHECKING:
    from ..agent.core import SimpleAgent
    from ..auth.middleware import AuthMiddleware
    from ..session.admin_query import AdminCrossChannelQuery
    from ..session.cross_channel import CrossChannelSession
    from .paths import GatewayPaths


_LOGGER = logging.getLogger(__name__)


# Global server instance for signal handler access
_server_instance: GatewayHTTPServer | None = None
_ROUTE_HANDLER_ACCESSORS = {
    route.handler_name: attrgetter(route.handler_name)
    for routes in GATEWAY_HTTP_ROUTES.values()
    for route in routes
}
_route_handler_modules = {".http_handlers": http_handlers, ".openai_compat_routes": openai_compat_routes}


def _route_module(relative_name: str):
    # 已知路由模块的数量由固定路由表限定。缓存模块，让热路径直接读属性并保留现有惰性冷启动。
    if (module := _route_handler_modules.get(relative_name)) is not None:
        return module
    return _route_handler_modules.setdefault(relative_name, importlib.import_module(relative_name, __package__))


# 类用途: 绑定宿主 Agent、原认证服务和监听地址，标准启动必须准备 G1 凭据。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayHTTPServerParams:
    cross_channel: CrossChannelSession | None = None
    admin_query: AdminCrossChannelQuery | None = None
    auth_middleware: AuthMiddleware | None = None
    bind_host: str = "127.0.0.1"  # 默认仅本机可达，非回环地址须配鉴权。
    agent: SimpleAgent | None = None


_CLIENT_DISCONNECT_ERRNOS = frozenset({
    errno.EPIPE,
    errno.ECONNABORTED,
    errno.ECONNRESET,
})


# LLM: Only socket-close errno values qualify as routine client departure.
# Do not broaden this to all OSError: disk, encoding and business I/O failures
# must still reach the HTTP error path with their traceback.
# 函数用途: 判断一次 HTTP 写回失败是否只是客户端已提前关闭连接。
def _is_client_disconnect_error(exc: OSError) -> bool:
    return isinstance(
        exc,
        (BrokenPipeError, ConnectionAbortedError, ConnectionResetError),
    ) or exc.errno in _CLIENT_DISCONNECT_ERRNOS


class _HTTPRequestBodyRejected(Exception):
    """JSON 请求体在读取前被拒绝。"""

    def __init__(self, *, limit: int | None = None):
        self.status = 400 if limit is None else 413
        self.payload = {
            "ok": False,
            "effect_outcome": "not_started",
        }
        if limit is None:
            self.payload.update(
                error_code="INVALID_CONTENT_LENGTH",
                error="Content-Length 必须是单个可表示的 ASCII 非负十进制整数。",
                next_action="请仅发送一个 Content-Length，并按请求体的字节数填写。",
            )
        else:
            self.payload.update(
                error_code="GATEWAY_REQUEST_BODY_TOO_LARGE",
                error="JSON 请求体超过 Gateway 字节上限。",
                next_action="请缩减请求体，或改用附件或产物传递大内容。",
                limit=limit,
            )
        Exception.__init__(self, self.payload["error_code"])


class HTTPReadDeadlineExpired(TimeoutError):
    """已声明只读的 HTTP 业务超过原入队截止。"""


class _HTTPReadCancellationToken(CancellationToken):
    """只在真实 HTTP 只读业务的同步处理范围内绑定。"""


def http_read_cancellation_requested() -> bool:
    token = current_cancellation_token()
    return isinstance(token, _HTTPReadCancellationToken) and token.cancelled


@contextmanager
def cooperative_http_read(handler):
    """只让已确认只读的业务共享入队期限，并在可观察到传输中止时退出。"""
    if gateway_request_remaining_seconds() is None:
        yield
        return
    peer = getattr(handler, "connection", None)
    abort = None

    def cancelled():
        nonlocal abort
        if abort is not None:
            return True
        # 读取 SO_ERROR 不消费正文。正常 FIN 也可能来自仍在等待响应的半关闭客户端。
        try:
            socket_error = peer.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) if peer is not None else 0
            disconnected = type(socket_error) is int and socket_error != 0
        except OSError as exc:
            disconnected = _is_client_disconnect_error(exc)
        if disconnected:
            abort = ConnectionAbortedError("HTTP read peer disconnected")
        elif gateway_request_remaining_seconds() == 0:
            abort = HTTPReadDeadlineExpired("HTTP read deadline expired")
        return abort is not None

    token = _HTTPReadCancellationToken(_external_check=cancelled)
    try:
        with bind_cancellation_token(token):
            token.raise_if_cancelled()
            yield
            token.raise_if_cancelled()
    except ToolCancelled as exc:
        if abort is not None:
            raise abort from exc
        raise


# 进程内单调计数器:ThreadingHTTPServer 下并发请求跑在同进程多线程,同毫秒同 pid 会撞出相同
# request_id,两请求写进同一个队列文件→文件被拼成两段 JSON→读取时 "Extra data" 解析失败→
# GATEWAY_REQUEST_LOAD_ERROR,请求整个挂掉(冷启动并发实测 ~1-2/10)。加计数器保证同进程内唯一;
# next() 在 CPython 是 GIL 原子操作,ThreadingHTTPServer(线程非进程)下线程安全。
_REQUEST_ID_COUNTER = itertools.count()


def _generate_request_id() -> str:
    return f"req_{int(time.time() * 1000)}_{os.getpid()}_{next(_REQUEST_ID_COUNTER)}"


# LLM: 原路由 access_tier 决定宿主凭据前检；通过后仍复核角色、owner 和操作授权，无中间件仅属显式单机。
# 类用途: 先阻止无凭据特权请求，再交原业务入口处理，计数不含身份或秘密。
class GatewayHTTPHandler(BaseHTTPRequestHandler):

    protocol_version = "HTTP/1.1"
    # 原JSON/文件/流响应均明确Connection:close；运输预读可据此只接一条完整请求。
    single_request_connection = True

    def setup(self) -> None:
        self.connection = self.request
        if self.timeout is not None:
            self.connection.settimeout(self.timeout)
        if self.disable_nagle_algorithm:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, True)
        self.rfile = makefile_rb(self.connection, self.rbufsize)
        try:
            self.wfile = (_SocketWriter(self.connection) if self.wbufsize == 0
                          else self.connection.makefile("wb", self.wbufsize))
        except BaseException:
            self.rfile.close()
            raise

    def handle_one_request(self):
        BaseHTTPRequestHandler.handle_one_request(self)
        # 此时原请求已完成认证和页面选择，独立工位仍持有未写出的同一 socket。
        commit = getattr(self, "_binding_commit", None)
        if commit is not None:
            self._binding_commit = None
            commit()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _inject_auth_middleware(self) -> None:
        server = _server_instance
        if server is not None and server.auth_middleware is not None:
            self._auth_middleware = server.auth_middleware

    # LLM: The socket write boundary treats only explicit disconnect errno as a
    # completed transport handoff. Header/body writes share this one boundary so
    # a departing poll client never becomes a product failure or traceback storm.
    # 函数用途: 发送短连接响应；客户端已离开时安静收口，其他 I/O 错误继续抛出。
    def _send_payload(self, status: int, content_type: str, body: bytes) -> None:
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError as exc:
            if _is_client_disconnect_error(exc):
                return
            raise

    # LLM: JSON encoding remains outside the disconnect catcher so serialization
    # bugs cannot be mislabeled as a client departure.
    # 函数用途: 编码并发送 JSON，统一复用短连接写回和断连收口语义。
    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        payload = hot_json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._send_payload(status, "application/json; charset=utf-8", payload)

    def _read_json(self) -> dict[str, Any]:
        lengths = self.headers.get_all("Content-Length")
        if not lengths:
            return {}
        value = lengths[0].strip(" \t")
        if len(lengths) != 1 or not (value.isascii() and value.isdecimal()):
            self.close_connection = True
            raise _HTTPRequestBodyRejected()
        value = value.lstrip("0")
        if not value:
            return {}

        config = getattr(getattr(_server_instance, "agent", None), "config", None)
        limit = config_value_or_default(config, "gateway_inbox_owner_pending_max_bytes")
        # 单次 read 只接受 Py_ssize_t；先限制转换位数，避免解释器的十进制转换上限。
        content_length = int(value) if len(value) <= len(str(sys.maxsize)) else sys.maxsize + 1
        if 0 < limit < content_length:
            self.close_connection = True
            raise _HTTPRequestBodyRejected(limit=limit)
        if content_length > sys.maxsize:
            self.close_connection = True
            raise _HTTPRequestBodyRejected()
        body = self.rfile.read(content_length)
        return json.loads(body.decode("utf-8", "replace"))

    # LLM: GET/POST 共用实际分发表，未知路径 404，公开/插件档不进入宿主凭据门。
    # 函数用途: 沿结构化分发表分发只读HTTP请求。
    def do_GET(self) -> None:
        self._dispatch_route("GET")

    # HEAD 仅有路由表中两个固定 UI 入口；保留原凭据/同源/协调器门和无正文写回。
    def do_HEAD(self) -> None:
        self._dispatch_route("HEAD")

    # LLM: 写请求同样先核宿主凭据，角色/owner/副作用仍由原处理器复核。
    # 函数用途: 分发HTTP写入口并只观察旧客户端流量。
    def do_POST(self) -> None:
        self._dispatch_route("POST")

    # LLM: push头在读body前隔离到唯一POST路由，即使混带Gateway/Plugin凭据也不能提升；其余原认证、C与私卡边界不变。
    # 函数用途: 先隔离单向推送凭据，再沿原路由档位核验并分派请求。
    def _dispatch_route(self, method: str) -> None:
        budget = (http_lanes.HTTP_STATUS_LANE_DEADLINE_SECONDS
                  if (method, self.path) in http_lanes.HTTP_STATUS_LANE_ROUTES
                  else http_lanes.HTTP_REQUEST_DEADLINE_SECONDS)
        with gateway_request_deadline_scope(
            budget, http=True, enqueued_at=http_lanes.http_enqueued_at.get(),
        ) as deadline:
            deadline.post_action_commit_seconds = getattr(self.server, "request_queue_timeout", None)
            self._headers_committed = False
            try:
                self._dispatch_gateway_route(method)
            except GatewayLockDeadlineExpired as error:
                if self._headers_committed:
                    # 流式响应已经发表，只能结束连接，不能再送一套 HTTP 状态行。
                    self.close_connection = True
                    return
                self._headers_buffer = []
                try:
                    send_gateway_lock_busy(self, error)
                except OSError as exc:
                    if not _is_client_disconnect_error(exc):
                        raise
            except _HTTPRequestBodyRejected as error:
                if not self._headers_committed:
                    self._headers_buffer = []
                    self._send_json(error.status, error.payload)
            except Exception as error:
                self.close_connection = True
                if isinstance(error, OSError) and _is_client_disconnect_error(error):
                    return
                _LOGGER.exception("Gateway HTTP 路由处理失败")
                if not self._headers_committed:
                    # 丢弃已经准备但尚未发送的状态行和响应头。
                    self._headers_buffer = []
                    self._send_route_failure()

    def _send_route_failure(self) -> None:
        started = gateway_request_effect_started()
        payload = {
            "ok": False,
            "error_code": "GATEWAY_HTTP_ROUTE_FAILED",
            "effect_outcome": "unknown" if started else "not_started",
            "error": "Gateway 处理请求时发生异常。",
            "next_action": ("请先核对原操作状态，再决定是否重试。" if started
                            else "请检查 Gateway 运行日志，修复错误后重试原请求。"),
        }
        reference = gateway_http_effect_reference() if started else None
        if reference is not None:
            identifier_key, status_route = {
                "control": ("operation_id", "/control-status/"),
                "input": ("request_id", "/input-status/"),
                "request": ("request_id", "/result/"),
            }[reference.kind]
            payload.update({
                identifier_key: reference.identifier,
                "status_path": status_route + reference.identifier,
                "next_action": "请先查询 status_path 中的原操作状态，再决定是否重试。",
            })
            if reference.reconciliation_owner:
                payload["reconciliation_owner"] = reference.reconciliation_owner
        self._send_json(500, payload)

    def end_headers(self) -> None:
        self._headers_committed = True
        gateway_request_response_committed()
        builtins.super(GatewayHTTPHandler, self).end_headers()

    def _dispatch_gateway_route(self, method: str) -> None:
        self._inject_auth_middleware()
        if any(key.casefold() == "x-agent-push-token" for key in self.headers) and (method, self.path) != ("POST", "/remote-agent/push"):
            self._send_json(403, {"ok": False, "error_code": "REMOTE_PUSH_TOKEN_SCOPE_DENIED"})
            return
        route = match_gateway_http_route(method, self.path)
        if route is None:
            self._send_json(404, {"error": "not found"})
            return
        middleware = getattr(self, "_auth_middleware", None)
        if middleware is not None:
            compatible = self.path.startswith('/v1/') or self.path == '/api/llm/test'
            if compatible:
                try:
                    self.headers = compatible_gateway_headers(self.headers)
                except ValueError:
                    openai_compat_routes.send_error(self, 401, 'CAPABILITY_DENIED')
                    return
            middleware.observe_loopback_request(self, route)
            if route.access_tier in {"credential", "admin"}:
                if route.handler_module == ".business_api":
                    rejected = _route_module(route.handler_module).reject_untrusted_business_source(self)
                else:
                    rejected = (
                        openai_compat_routes.reject_untrusted(self, middleware)
                        if compatible else require_trusted_source(self)
                    )
                if rejected:
                    return
        foreground = nullcontext()
        passive_notices = (method, route.template, route.handler_name) == (
            "POST", "/client/notices", "_handle_client_notices",
        )
        if middleware is not None and route.access_tier in {"credential", "admin"} and not passive_notices:
            # 通知轮询仅观察已发布投影；其他已认证业务请求仍使升级片让步。
            from ..user_space.storage_migration import foreground_activity

            foreground = foreground_activity()
        with foreground:
            handler_accessor = _ROUTE_HANDLER_ACCESSORS[route.handler_name]
            if route.handler_module:
                handler_accessor(_route_module(route.handler_module))(self, _server_instance)
                return
            handler_accessor(self)()

    def _handle_status(self) -> None:
        handle_status(self, _server_instance)

    # LLM: Metrics uses the same short-connection boundary as JSON routes so
    # a scraper cannot retain one of the finite Gateway request workers.
    # 函数用途: 返回 Prometheus 指标并立即释放当前 HTTP 工作线程。
    def _handle_metrics(self) -> None:
        # §6-A 量化端点:Prometheus 文本暴露(LLM RED/token/cost + 并发占用探针同端点)。
        # 只读、无副作用;渲染失败不崩网关。
        try:
            from ..observability.concurrency_metrics import ensure_concurrency_metrics_registered
            from ..observability.metrics import default_registry

            # 并发探针是首次埋点才懒注册;重启后无流量时注册表为空,"没部署"和"没流量"
            # 分不清——渲染前主动注册,5 个系列恒以 0 值可见,scrape 侧可稳定 grep 指标名。
            ensure_concurrency_metrics_registered()
            body = default_registry().render().encode("utf-8")
        except Exception as exc:
            self._send_json(500, {"error": runtime_error_report(exc, context="gateway.metrics.render")})
            return
        self._send_payload(200, "text/plain; version=0.0.4; charset=utf-8", body)

    def _handle_result(self) -> None:
        handle_result(self, _server_instance)

    # LLM: Thin clients poll the durable ingress receipt separately from task results so an active
    # input consumed by the current turn can close without inventing a second response job.
    # 函数用途: 转发普通消息投递状态查询。
    def _handle_input_status(self) -> None:
        handle_input_status(self, _server_instance)

    # LLM: Control operation polling is separate from task results and active input receipts.
    # 函数用途: 转发持久控制操作状态查询。
    def _handle_control_status(self) -> None:
        handle_control_status(self, _server_instance)

    def _handle_progress(self) -> None:
        handle_progress(self, _server_instance)

    def _handle_ask(self) -> None:
        handle_ask(self, _server_instance, _generate_request_id)

    def _handle_turn_input(self) -> None:
        handle_ask(self, _server_instance, _generate_request_id, turn_input=True)

    def _handle_control(self) -> None:
        handle_control(self, _server_instance)

    # LLM: HTTP handler only forwards authenticated JSON to the Gateway client service; it never reads memory files itself.
    # 函数用途: 处理薄客户端的记忆查询和显式保存请求。
    def _handle_client_memory(self) -> None:
        handle_client_memory(self, _server_instance)

    # LLM: HTTP handler returns owner-scoped paired history and cannot expose raw transcript paths.
    # 函数用途: 处理薄客户端的会话历史恢复请求。
    def _handle_client_history(self) -> None:
        handle_client_history(self, _server_instance)

    def _handle_client_notices(self) -> None:
        handle_client_notices(self, _server_instance)

    # LLM: HTTP routing delegates exact descendant reads or authorized task-panel
    # roster projections (mode='panel') to the shared owner-scoped control service
    # without adding a new route.
    # 函数用途: 处理 TUI/Web/卡片查看单个子代理详情或任务面板花名册的请求。
    def _handle_client_agent_view(self) -> None:
        handle_client_agent_view(self, _server_instance)

    # LLM: Guidance routing carries a stable client message id and cannot fall
    # back to /ask or create a new main-agent turn.
    # 函数用途: 处理用户给当前子代理插入补充要求的请求。
    def _handle_client_agent_guidance(self) -> None:
        handle_client_agent_guidance(self, _server_instance)

    # LLM: Approval routing accepts an exact child-published request plus one
    # typed decision; it cannot fall back to guidance text or main-turn input.
    # 函数用途: 处理用户对当前任务树内子代理工具调用的批准或拒绝。
    def _handle_client_agent_permission(self) -> None:
        handle_client_agent_permission(self, _server_instance)

    # LLM: Stop routing calls only the canonical child cancellation service;
    # it never maps to process names or UI row positions.
    # 函数用途: 处理用户按 Esc 停止当前子代理的请求。
    def _handle_client_agent_stop(self) -> None:
        handle_client_agent_stop(self, _server_instance)

    def _handle_stop(self) -> None:
        handle_stop(self, _server_instance)

    def _handle_session_channels(self) -> None:
        handle_session_channels(self, _server_instance)

    def _handle_session_bind(self) -> None:
        handle_session_bind(self, _server_instance)

    def _handle_admin_summary(self) -> None:
        handle_admin_summary(self, _server_instance)


# LLM: 独立监听只服务浏览器授权回调这一条 GET；其它方法与路径一律 404，不经宿主凭据门，也不暴露任何 Gateway API。
# 类用途: feishu_oauth_callback_listen 监听器的请求处理器，复用原回调处理器与有界连接管理。
class FeishuOAuthCallbackOnlyHandler(GatewayHTTPHandler):
    def _dispatch_gateway_route(self, method: str) -> None:
        from ..user_space.feishu_oauth import OAUTH_CALLBACK_PATH

        if method == "GET" and self.path.split("?", 1)[0] == OAUTH_CALLBACK_PATH:
            # 与主端口路由表同一惰性模块加载，回调处理器不进入本模块的静态导入环。
            _route_module(".feishu_oauth_service").handle_feishu_oauth_callback(self, getattr(self.server, "gateway", None))
            return
        self._send_json(404, {"error": "not found"})

    def _not_found(self) -> None:
        self._dispatch_route(self.command)

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_found


# 类用途: IPv6 字面量监听地址的有界 HTTP 服务器（其余行为同父类）。
class _IPv6BoundedHTTPServer(GatewayBoundedHTTPServer):
    address_family = socket.AF_INET6


# LLM: 受管宿主凭据不可用时拒绝启动的结构化错误；reason_code 是机器合同（G1 原因码，含 LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT），
#   消息不含路径、内容或凭据，调用方（gateway_process 启动链）据此给出可诊断的失败。
# 类用途: 表示本机凭据不可用，让宿主在恢复任务、绑定端口前拒绝启动。
class GatewayLocalCredentialRequired(RuntimeError):
    # LLM: 只接受内部生成的原因码；不包装底层异常，避免路径或内容进入错误链。
    # 函数用途: 构造只含原因码的启动拒绝错误。
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(f"网关拒绝启动: 本机客户端凭据不可用（{reason_code}）")


# LLM: CLI 启动预检与 GatewayHTTPServer.start() 必须用同一份"服务端准备凭据"逻辑：缺失时生成、坏文件不改写、
#   推不出数据根或合同不符时抛结构化原因码。预检先用它，才能既在副作用之前拒绝，又不把"缺了就生成"误判成失败。
#   不看 gateway_auth_token（那是部署 token，不是本机凭据）；ensure 幂等，预检与 start() 各调一次没问题。
# 函数用途: 按真实 Agent 的 home 合同准备本机凭据，返回凭据内容或抛出结构化原因码。
def prepare_local_client_credential(agent: object) -> str:
    root = local_credential_data_root(agent)
    if root is None:
        raise LocalClientCredentialError("LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT")
    return ensure_local_client_credential(root)


# LLM: Agent.home_paths 是 SimpleAgent 必有合同；其 owner_home_dir 经插件沙箱同一 helper 推根，并校验 root 投影一致。
#   agent=None 表示没有 canonical home 权威，不能从队列位置推测写入目标。
# 函数用途: 从可信 Agent 的真实 home 路径解析凭据数据根，合同错误抛原因码，缺少 Agent 根时返回 None。
def local_credential_data_root(agent: object) -> Path | None:
    if agent is None:
        return None
    try:
        home_paths = agent.home_paths
        owner_home = Path(home_paths.owner_home_dir)
        declared_root = Path(home_paths.root).expanduser().resolve()
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        raise LocalClientCredentialError("agent_contract") from None
    data_root = agent_home_root_for_owner(owner_home)
    if data_root is None:
        return None
    if declared_root != data_root:
        raise LocalClientCredentialError("agent_contract")
    return data_root


# 函数用途: 按监听工厂签名过滤可选车道参数，不吞掉工厂内部的 TypeError。
def _listener_options(options: dict[str, Any]) -> dict[str, Any]:
    try:
        parameters = inspect.signature(GatewayBoundedHTTPServer).parameters
    except (TypeError, ValueError):
        return options
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return options
    return {
        name: value for name, value in options.items()
        if name in parameters and parameters[name].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
        )
    }


# LLM: This wrapper owns the lifecycle of exactly one concurrent HTTP listener. Changes must keep
# exposure checks before bind, preserve the module-global handler context, and stop cleanly without
# changing request/owner serialization inside Gateway services.
# 类用途: 启动、记录故障并关闭 Gateway 的唯一 HTTP 监听器。
# 类用途: 管理同一个Gateway监听器与其原资源引用，不作为owner或业务执行权限。
class GatewayHTTPServer:

    # LLM: Construction stores dependencies only; it must not bind a socket or mutate the global
    # server pointer before start() passes the network exposure guard.
    # 函数用途: 保存监听依赖及插件宿主服务，等待显式 start 监听。
    def __init__(
        self,
        port: int,
        paths: GatewayPaths,
        *,
        params: GatewayHTTPServerParams | None = None,
        cross_channel: CrossChannelSession | None = None,
        admin_query: AdminCrossChannelQuery | None = None,
        auth_middleware: AuthMiddleware | None = None,
    ):
        server_params = params or GatewayHTTPServerParams(cross_channel, admin_query, auth_middleware)
        from .business_api_v13_gap158_w1 import install_actions

        install_actions()
        self.port = port
        self.paths = paths
        self.cross_channel = server_params.cross_channel
        self.admin_query = server_params.admin_query
        self.auth_middleware = server_params.auth_middleware
        self.bind_host = server_params.bind_host
        self.agent = server_params.agent
        self.server: GatewayBoundedHTTPServer | None = None
        self.status_publisher = None
        self.admin_binding_publication = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.last_error_report: dict[str, Any] | None = None
        # 受管鉴权服务凭据不可用时拒绝启动；显式无鉴权监听器仅供单机，不提供 owner 隔离。
        self.local_credential_status = "unavailable:not_prepared"
        self._local_client_credential = ""
        # 插件展示服务与共用插件通道池都由首个面板请求惰性创建（见 plugin_panels_http），停止时一并关闭
        self.plugin_display = None
        self.business_stream_pool = None
        from .request_event_hub import bind_hub, hub_from_config

        self.request_event_hub = hub_from_config(getattr(self.agent, "config", None))
        if self.request_event_hub is not None:
            bind_hub(paths, self.request_event_hub)
        self.plugin_channel_pool = None
        self.oauth_callback_server: GatewayBoundedHTTPServer | None = None
        self._oauth_callback_thread: threading.Thread | None = None
        from ..plugin_host.http_transport import HostTransport
        from ..plugin_host.gateway_composition import build_gateway_host_composition

        self.plugin_host = HostTransport(build_gateway_host_composition(self, paths))

    # LLM: 唯一监听启动点，原认证配置/依赖、暴露及G1检查先于bind/全局指针；漏middleware自动保护，不安全部署拒绝，
    #   拒绝发生在设置全局指针与 bind 之前；停机不删凭据。
    def start(self) -> None:
        self._prepare_authentication()
        validate_gateway_auth_listener(self.bind_host, auth_enabled=self.auth_middleware is not None)
        oauth_callback_address = self._oauth_callback_address()
        self._prepare_local_credential()
        global _server_instance
        _server_instance = self
        self.last_error_report = None

        config = getattr(self.agent, "config", None)
        options = _listener_options({
            "control_lane_workers": int(getattr(config, "gateway_http_control_lane_workers", 0) or 0),
            "pending_connection_limit": int(getattr(config, "gateway_global_inflight_limit", 0) or 0),
        })
        self.server = GatewayBoundedHTTPServer((self.bind_host, self.port), GatewayHTTPHandler, **options)
        self.server.server_version = "MyAgentGateway/1.0"
        self.server.handler_class = GatewayHTTPHandler
        if getattr(getattr(self.plugin_host, "streams", None), "_closed", False):
            from ..plugin_host.gateway_composition import build_gateway_host_composition
            from ..plugin_host.http_transport import HostTransport

            self.plugin_host = HostTransport(build_gateway_host_composition(self, self.paths))
        if (stream_max := int(getattr(config, "gateway_native_stream_max", 0) or 0)) > 0:
            from .business_stream_pool import BusinessStreamPool

            self.business_stream_pool = BusinessStreamPool(
                max_streams=stream_max,
                per_owner_max=max(1, int(getattr(config, "gateway_user_inflight_limit", 1) or 1)),
                write_timeout_seconds=float(self.server.request_socket_timeout),
            )
            self.business_stream_pool.start()
        from ..user_space.admin_binding_publication import AdminBindingPublication
        from .status_publication import GatewayStatusPublisher

        self.status_publisher = GatewayStatusPublisher(
            lambda: collect_gateway_status(self, watch_counts=self.status_publisher.watch_refresh),
            _STATUS_COUNTS_REFRESH_SECONDS,
        )
        self.plugin_host.start()
        home_root = getattr(getattr(self.agent, "home_paths", None), "root", None)
        if home_root is not None:
            self.admin_binding_publication = AdminBindingPublication(home_root)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        # 插件宿主只读 API 只在本服务运行时可用，地址固定为回环
        from ..plugin_host_api import set_host_api_base

        bound_port = self.server.server_address[1]
        set_host_api_base(f"http://127.0.0.1:{bound_port}")
        # G4（Gateway 本机信任第 (1) 层）：登记实际绑定端口，模型命令沙箱据此按端口拒绝回环连接。
        # 用实际绑定端口而非配置值，覆盖 --port 覆写和测试随机端口。
        from ..attempt.sandbox import register_gateway_bound_port

        register_gateway_bound_port(bound_port)
        try:
            if oauth_callback_address is not None:
                self._start_oauth_callback_listener(oauth_callback_address)
            self.status_publisher.start()
        except Exception:
            # 若回调监听或状态采集线程未能启动，原 stop 负责关闭已绑定的监听器和其他宿主资源。
            self.stop()
            raise

    # LLM: 只读共享部署配置；格式不对、与登记回调的端口/路径不一致或与 Gateway 同端口时，在任何 bind 之前拒绝启动。
    #   部署配置本身读不到时不开放这个对外监听（失败关闭），记一条警告；其余功能照旧由各自入口失败关闭。
    # 函数用途: 取得 feishu_oauth_callback_listen 的监听地址，未配置返回 None。
    def _oauth_callback_address(self) -> tuple[str, int] | None:
        home = getattr(self.agent, "home_paths", None)
        if home is None:
            return None
        from ..user_space import feishu_oauth

        # 与授权卡生成回调地址读同一份部署配置，监听与登记的回调不会各读各的。
        try:
            config = feishu_oauth.deployment_capability_config(home)
        except (OSError, ValueError, TypeError) as exc:
            _LOGGER.warning("部署能力配置不可读，未启动本人授权回调监听 error_type=%s", type(exc).__name__)
            return None
        address = feishu_oauth.oauth_callback_listener(config)
        if address is not None and address[1] == self.port:
            raise feishu_oauth.FeishuOAuthError(
                f"feishu_oauth_callback_listen 的端口 {address[1]} 与 Gateway 端口相同；请为授权回调另选一个空闲端口，"
                "并同步修改 feishu_oauth_redirect_uri 与飞书开发者后台登记的回调。",
                phase="authorize", reason_code="OAUTH_CALLBACK_LISTENER_INVALID",
            )
        return address

    # 函数用途: 绑定仅回调监听并登记端口，使模型命令沙箱同样不能经回环访问它。
    def _start_oauth_callback_listener(self, address: tuple[str, int]) -> None:
        server_class = _IPv6BoundedHTTPServer if ":" in address[0] else GatewayBoundedHTTPServer
        listener = server_class(address, FeishuOAuthCallbackOnlyHandler)
        listener.server_version = "MyAgentOAuthCallback/1.0"
        listener.gateway = self
        thread = threading.Thread(target=listener.serve_forever, daemon=True, name="feishu-oauth-callback")
        try:
            thread.start()
        except BaseException:
            # serve_forever 没跑起来时 shutdown() 会永久等待，只能直接关闭套接字。
            listener.server_close()
            raise
        self.oauth_callback_server, self._oauth_callback_thread = listener, thread
        from ..attempt.sandbox import register_gateway_bound_port

        register_gateway_bound_port(listener.server_address[1])

    # 函数用途: 停止仅回调监听并注销端口；未启动时无操作。
    def _stop_oauth_callback_listener(self, timeout: float) -> None:
        listener, self.oauth_callback_server = getattr(self, "oauth_callback_server", None), None
        thread, self._oauth_callback_thread = getattr(self, "_oauth_callback_thread", None), None
        if listener is None:
            return
        from ..attempt.sandbox import unregister_gateway_bound_port

        unregister_gateway_bound_port(listener.server_address[1])
        listener.shutdown()
        listener.server_close()
        if thread is not None:
            thread.join(timeout=timeout)

    # 函数用途: 在原监听/凭据准备前保护受管认证，避免authTrue但调用者漏传middleware时静默开放。
    def _prepare_authentication(self) -> None:
        if self.agent is None:
            return
        config = getattr(self.agent, "config", None)
        validate_gateway_auth_configuration(config, self.auth_middleware)
        if self.auth_middleware is None:
            self.auth_middleware = build_gateway_auth_middleware(config)

    #   受管服务准备失败即拒绝；仅无 Agent 且无认证的独立单机监听器记录 unavailable。凭据不进入状态或 env。
    # 函数用途: 准备持久本机客户端凭据，保护任务恢复前的启动边界。
    def _prepare_local_credential(self) -> None:
        try:
            credential = prepare_local_client_credential(self.agent)
        except LocalClientCredentialError as exc:
            self._degrade_or_refuse(exc.reason_code)
            return
        self._apply_local_credential(credential, "ok")

    # 函数用途: 保存安全原因码并拒绝受管启动，仅独立无鉴权监听器保留不可用状态。
    def _degrade_or_refuse(self, reason_code: str) -> None:
        self._apply_local_credential("", f"unavailable:{reason_code}")
        if self.agent is not None or self.auth_middleware is not None:
            raise GatewayLocalCredentialRequired(reason_code)

    # LLM: 凭据值、公开状态与中间件绑定必须同步更新；失败时清空绑定，避免上一轮或坏文件残留可用凭据的错觉。
    # 函数用途: 写入凭据与状态，并同步给鉴权中间件。
    def _apply_local_credential(self, credential: str, status: str) -> None:
        self._local_client_credential = credential
        self.local_credential_status = status
        if self.auth_middleware is not None:
            self.auth_middleware.set_local_client_credential(credential)

    def _serve(self) -> None:
        if self.server is None:
            return
        try:
            self.server.serve_forever()
        except Exception as exc:
            self._record_serve_error(exc)

    def _record_serve_error(self, exc: BaseException) -> None:
        report = runtime_error_report(exc, context="gateway.http_server.serve")
        self.last_error_report = report

        def update_state(current: dict) -> dict:
            from .gateway_state_bounds import fit_or_refuse

            updated = dict(current)
            updated["status"] = "http_server_error"
            updated["server_error"] = report
            updated["updated_at"] = time.time()
            # GW-18/C1：错误报告并入本代 state 后仍按写预算核对；超限抛出由下方 except 记入 state_persist_error。
            return fit_or_refuse(updated)

        try:
            update_json_file_atomic(self.paths.state, update_state)
        except Exception as persist_exc:
            self.last_error_report = {
                **report,
                "state_persist_error": runtime_error_report(
                    persist_exc,
                    context="gateway.http_server.state.write",
                ),
            }

    # LLM: 旧构造或未建流池时视为无资源；已有流池仍摘引用并关闭一次，不妨碍插件通道终态封闭。
    # 函数用途: 停止原服务，使已有HTTP后继写入与插件宿主调用失效。
    def stop(self, timeout: float = 5.0) -> None:
        global _server_instance
        from ..plugin_host_api import set_host_api_base
        from .plugin_panels_http import close_plugin_channel

        from .request_event_hub import unbind_hub
        self._stop_oauth_callback_listener(timeout)
        bindings = getattr(self, "admin_binding_publication", None)
        if bindings is not None:
            bindings.close()
        hub = getattr(self, "request_event_hub", None)
        if hub is not None:
            unbind_hub(self.paths, hub)
            hub.close()

        if getattr(self, "plugin_host", None) is not None:
            self.plugin_host.close()
        pool, self.business_stream_pool = getattr(self, "business_stream_pool", None), None
        if pool is not None:
            pool.close()
        set_host_api_base(None)
        # G4：停机时注销本服务登记的 Gateway 端口（在 server_close 前取端口）。
        if self.server:
            from ..attempt.sandbox import unregister_gateway_bound_port

            unregister_gateway_bound_port(self.server.server_address[1])
        publisher = getattr(self, "status_publisher", None)
        if publisher is not None:
            publisher.stop()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None
        # server_close() 不等还在跑的工作线程：停机后晚到的面板请求或事件中心取池会重新建一个
        # 没人关的池。close_plugin_channel 在 _SERVICE_LOCK 内先置"已关闭"标记再摘引用，
        # 之后的取池/取服务一律被拒。
        close_plugin_channel(self)
        if publisher is not None:
            publisher.join(timeout)
        _server_instance = None


def start_http_server(
    port: int,
    paths: GatewayPaths,
    *,
    params: GatewayHTTPServerParams | None = None,
    cross_channel: CrossChannelSession | None = None,
    admin_query: AdminCrossChannelQuery | None = None,
    auth_middleware: AuthMiddleware | None = None,
) -> GatewayHTTPServer:
    server = GatewayHTTPServer(
        port,
        paths,
        params=params or GatewayHTTPServerParams(cross_channel, admin_query, auth_middleware),
    )
    server.start()
    return server
