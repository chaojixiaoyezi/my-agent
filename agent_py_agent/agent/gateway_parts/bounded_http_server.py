# LLM: This module is the only transport-level concurrency implementation for
# Gateway HTTP requests. Keep it globally bounded and independent from
# authenticated owner/task/run policy; handlers own identity-scoped admission.
# 模块用途: 为单 Gateway 提供可复用、有容量上限的 HTTP 工作线程，避免多 TUI 轮询拖垮进程。
"""Bounded, reusable HTTP request workers for the single local Gateway.

The stdlib ``ThreadingHTTPServer`` creates one operating-system thread per
request.  Several long-lived TUIs poll the same Gateway, so that design keeps
creating short-lived threads and repeatedly allocates large activity snapshots.
This module keeps the stdlib HTTP surface while replacing thread-per-request
with a fixed daemon pool and a hard outstanding-request bound.
"""

from __future__ import annotations

import socket
import ssl
import sys
import sysconfig
import threading
import time
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from ..common import hot_json
from ..common.capacity_profile import capacity_floor
from ..common.http_listener import BoundAddressMixin
from ..concurrency import DurableDaemonThreadPoolExecutor
from ..concurrency.daemon_executor import gateway_worker_idle_timeout
from ..concurrency.lifo_work_queue import CancellableWorkQueue
from ..observability import health_metrics
from ..settings.config import AgentConfig
from .http_body_readiness import HTTP_READY_PREFIX_BYTES, PrefetchedSocket
from .http_lanes import (
    HTTP_STOP_LANE_ROUTES,
    HTTPAdmission,
    HTTPLaneRouter,
    _DeferredHTTPResponses,
    http_admission,
    http_enqueued_at,
    lane_queue_ms,
    record_lane_dequeue,
)


@dataclass(repr=False)
class _DeferredHTTPResponse:
    connection: socket.socket
    client_address: tuple[str, int]
    prefix: bytearray
    owner_id: str
    scope_key: tuple
    watch: object
    deadline: float
    ready: bool = False
    # 本 Gateway 根绑定的事件中心（可为空）：只供停泊 reactor 订阅 owner 唤醒提示，不参与恢复时的认证。
    hub: object = None
    private_binding_delivery: bool = False
    lane: str = 'general'


# 只在原处理器运行期间接受连接移交，退出后不传播请求 Context。
_deferred_handoff: ContextVar[list | None] = ContextVar('gateway_http_deferred_handoff', default=None)
_deferred_replay = threading.local()


def current_deferred_watch() -> object | None:
    """观察对象只在本机恢复原连接的处理线程可见，复制请求 Context 也不会携出。"""
    return getattr(_deferred_replay, 'watch', None)


def verified_delivery_binding(watch, publication, expected_version):
    """只在已重验本次请求且持有原 socket 的发送工位上核验绑定。"""
    if watch is None or current_deferred_watch() is not watch or publication is None:
        return None
    if not publication.supports_hot_reads:
        return None
    snapshot = publication.current()
    return snapshot if snapshot is not None and snapshot.version == expected_version else None


def schedule_deferred_binding_delivery(handler, watch, publication, expected_version, deliver):
    """在原请求重验后预约一次送前核验。只接受本 socket 的独立绑定工位。"""
    response = getattr(_deferred_replay, "response", None)
    if (response is None or response.watch is not watch or not response.private_binding_delivery
            or getattr(watch, "binding_publication", None) is not publication
            or getattr(handler, "_binding_commit", None) is not None):
        return False
    deadline = response.deadline + handler.server.request_queue_timeout

    def commit():
        snapshot = None
        if not handler.server._closing.is_set() and time.monotonic() < deadline:
            snapshot = publication.delivery_check(expected_version)
        if handler.server._closing.is_set() or time.monotonic() >= deadline:
            snapshot = None
        deliver(snapshot)

    handler.close_connection = True
    handler._binding_commit = commit
    return True


# 所有预制回包只包含运输层事实，从不推测 owner 或业务身份。
def _busy_response_bytes(reason_code: str, message: str, *, not_started: bool = False) -> bytes:
    result = {"ok": False, "error_code": "GATEWAY_HTTP_BUSY", "reason_code": reason_code, "message": message}
    if not_started:
        result["effect_outcome"] = "not_started"
    payload = hot_json.dumps(result, ensure_ascii=False).encode("utf-8")
    return (
        f"HTTP/1.1 {HTTPStatus.SERVICE_UNAVAILABLE.value} "
        f"{HTTPStatus.SERVICE_UNAVAILABLE.phrase}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Retry-After: 1\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + payload


_PRE_HANDLER_REJECTIONS = {
    "HTTP_LISTENER_CLOSING": "Gateway 正在关闭，本次请求未进入处理器。请在监听恢复后重试。",
    "HTTP_READINESS_CAPACITY": "HTTP 预读连接额度已满，本次请求未进入处理器。请稍后重试。",
    "HTTP_READINESS_UNAVAILABLE": "HTTP 预读队列已停止接收连接，本次请求未进入处理器。请稍后重试。",
    "HTTP_REQUEST_CAPACITY": "HTTP 处理及排队额度已满，本次请求未进入处理器。请稍后重试。",
    "HTTP_QUEUE_EXPIRED": "HTTP 请求超过处理器前排队时限，本次请求未进入处理器。请稍后重试。",
    "HTTP_WORKER_UNAVAILABLE": "HTTP 工位未受理且执行票已撤销，本次请求未进入处理器。请稍后重试。",
}
_BUSY_RESPONSES = {
    reason: _busy_response_bytes(reason, message, not_started=True)
    for reason, message in _PRE_HANDLER_REJECTIONS.items()
}
_BUSY_RESPONSES["HTTP_ACCEPTANCE_UNCONFIRMED"] = _busy_response_bytes(
    "HTTP_ACCEPTANCE_UNCONFIRMED",
    "Gateway 暂时无法确认 HTTP 请求是否进入处理。请先查询原请求的回执再决定是否重发。",
)
_BUSY_RESPONSES["HTTP_RESUME_UNAVAILABLE"] = _busy_response_bytes(
    "HTTP_RESUME_UNAVAILABLE",
    "已接收的 HTTP 等候响应无法恢复。请查询原请求的回执，不要按未执行重发。",
)


# LLM: 仅原正式handler读取已有唯一宿主指针；容量配置不是认证或HTTP工作来源，独立server/子类不借其它宿主配置。
# 函数用途: 在不改监听装配链的情况下取得本次Gateway的宿主 Agent 配置，不创建Agent或写状态。
def _gateway_http_config(handler):
    from .http_service import GatewayHTTPHandler, _server_instance

    if handler is not GatewayHTTPHandler or _server_instance is None:
        return None
    return getattr(getattr(_server_instance, "agent", None), "config", None)


# LLM: This is the sole HTTP concurrency owner for the single Gateway. Keep the
# accept backlog, reusable worker pool, and outstanding-request admission bound
# together; never infer owner identity from an unauthenticated socket/header.
# Handlers retain all authorization and durable per-owner operation semantics; 原work仅绑定本设施寿命，不扩大任何owner业务权限。
# 类用途: 用固定工作线程和有界排队承接多个 TUI，避免每次轮询都新建系统线程。
class GatewayBoundedHTTPServer(BoundAddressMixin, HTTPServer):
    # S5-A：三项的字段默认已是 auto（构造配置时归一）；类级回退取各键的现值（auto 的下限）。
    request_queue_size = capacity_floor("gateway_http_listen_backlog")
    max_request_workers = capacity_floor("gateway_http_max_request_workers")
    max_outstanding_requests = capacity_floor("gateway_http_max_outstanding_requests")
    request_socket_timeout = getattr(AgentConfig, "gateway_http_socket_timeout_seconds", 5.0)
    request_queue_timeout = getattr(AgentConfig, "gateway_http_queue_timeout_seconds", 2.0)
    _lanes = None

    # LLM: Construction must establish admission before serve_forever can
    # accept work. The daemon executor preserves the previous restart behavior:
    # an abandoned client must not keep the Gateway process alive.
    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        bind_and_activate: bool = True,
        *,
        config: Any = None,
        control_lane_workers: int = 0,
        pending_connection_limit: int = 0,
    ) -> None:
        config = _gateway_http_config(request_handler_class) if config is None else config
        self.request_queue_size = max(1, int(getattr(config, "gateway_http_listen_backlog", self.request_queue_size)))
        self.configured_max_request_workers = int(getattr(config, "gateway_http_max_request_workers", self.max_request_workers))
        self.max_request_workers = max(1, self.configured_max_request_workers)
        self.max_outstanding_requests = max(self.max_request_workers, int(getattr(
            config, "gateway_http_max_outstanding_requests", self.max_outstanding_requests)))
        # 缺字段时原样继承子类超时；配置约束由权威加载器校验，不新增兼容路径的最小时限。
        self.request_socket_timeout = float(getattr(
            config, "gateway_http_socket_timeout_seconds", self.request_socket_timeout))
        self.request_queue_timeout = float(getattr(
            config, "gateway_http_queue_timeout_seconds", self.request_queue_timeout))
        workers = max(1, int(self.max_request_workers))
        capacity = max(workers, int(self.max_outstanding_requests))
        self._request_slots = threading.BoundedSemaphore(capacity)
        # 已拒绝的连接不占工作线程。只保留有限数量的只读尾端，超额仍立即释放。
        self._reject_drain_capacity = min(workers, 32)
        self._reject_lock = threading.Lock()
        self._reject_drains: dict[socket.socket, tuple[float, int]] = {}
        worker_idle_timeout = gateway_worker_idle_timeout(config)
        self._request_executor = DurableDaemonThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="gateway-http",
            account_worker_start=True,
            idle_timeout_seconds=worker_idle_timeout,
            resident_core=True,
        )
        self._closing = threading.Event()
        self._deferred = _DeferredHTTPResponses(self)
        # 逐 socket 最终绑定核验与回写使用独立于普通池的有界并发恢复工位，避免单个慢客户端拖垮其他 owner。
        self._binding_delivery_executor = DurableDaemonThreadPoolExecutor(
            max_workers=self._deferred.resume_capacity,
            thread_name_prefix="gateway-http-binding",
            account_worker_start=True,
            idle_timeout_seconds=worker_idle_timeout,
        )
        self._binding_delivery_executor._work_queue = CancellableWorkQueue()
        super().__init__(server_address, request_handler_class, bind_and_activate=bind_and_activate)
        independent_workers = max(0, int(control_lane_workers))
        if independent_workers:
            try:
                self._lanes = HTTPLaneRouter(
                    self, control_workers=independent_workers,
                    pending_limit=int(pending_connection_limit) if int(pending_connection_limit) > 0 else capacity,
                    header_timeout_seconds=self.request_socket_timeout,
                    queue_timeout_seconds=self.request_queue_timeout,
                    control_capacity=capacity, max_workers=workers, worker_idle_timeout=worker_idle_timeout,
                )
            except BaseException:
                self.server_close()
                raise
        else:
            # 无选择器时沿用相同的最近空闲优先队列，避免小流量轮流把大池全部保温。
            self._request_executor._work_queue = CancellableWorkQueue()

    def effective_capacity(self) -> dict:
        lanes = self._lanes
        control_pool = lanes._control_executor if lanes is not None else None
        control_workers = control_pool._max_workers if control_pool is not None else 0
        stop_pool = lanes._stop_executor if lanes is not None else None
        parked, resuming = self._deferred.counts()
        return {
            "parked_http_responses": parked,
            "resuming_http_responses": resuming,
            "binding_delivery_workers": self._binding_delivery_executor._max_workers,
            "max_request_workers": self._request_executor._max_workers,
            "configured_max_request_workers": self.configured_max_request_workers,
            "max_outstanding_requests": self.max_outstanding_requests,
            "control_lane_workers": control_workers,
            "stop_lane_workers": stop_pool._max_workers if stop_pool is not None else 0,
            "readiness_shards": len(lanes.shards) if lanes is not None else 0,
            "stop_lane_routes": sorted(f"{method} {route}" for method, route in HTTP_STOP_LANE_ROUTES)
            if control_workers else [],
            "queue_timeout_seconds": self.request_queue_timeout,
            "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)(),
            "free_threaded_build": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
        }

    # LLM: 在途数包含运行和排队；从提交时计排队时限，socket 超时只约束传输，不中止已接收的持久任务。
    # LLM: S5-5：普通池席位已满的拒绝计入 general:rejected（TLS 与无选择器路径；明文分片路径在车道路由里计）。
    # 函数用途: 接收有界连接，提交失败不丢原Thread责任或把中断误当繁忙重试。
    def process_request(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
    ) -> None:
        lanes = self._lanes
        if lanes is not None and not isinstance(request, ssl.SSLSocket):
            lanes.admit(request, client_address)
            return
        if self._closing.is_set():
            self._reject_overloaded_request(request, reason="HTTP_LISTENER_CLOSING")
            return
        if not self._request_slots.acquire(blocking=False):
            health_metrics.HTTP_LANE_EVENTS.add('general:rejected')
            self._reject_overloaded_request(request, reason="HTTP_REQUEST_CAPACITY")
            return
        try:
            request.settimeout(self.request_socket_timeout)
            future = self._request_executor.submit(
                self._process_request_worker, request, client_address, time.monotonic(),
            )
        except (RuntimeError, OSError):
            self._release_request_slot()
            self._reject_overloaded_request(request)
            return
        except BaseException as error:
            self._release_request_slot()
            try:
                self.shutdown_request(request)
            finally:
                raise error
        future.add_done_callback(
            lambda completed, selected=request: self._request_finished(
                completed,
                selected,
            )
        )

    # LLM: S5-5：出队（开工或过期）记入 general 车道的等待窗口，与明文分片路径同一口径。
    # 函数用途: 处理未过期的连接；没有移交给等待队列时，退出即关闭 socket。
    def _process_request_worker(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
        enqueued_at: float,
    ) -> None:
        # 与明文selector使用同一绝对截止，后备worker也不能放行恰到期的连接。
        start = time.monotonic()
        if start >= enqueued_at + self.request_queue_timeout:
            record_lane_dequeue('general', start - enqueued_at, expired=True)
            self._reject_overloaded_request(request, reason="HTTP_QUEUE_EXPIRED")
            return
        record_lane_dequeue('general', start - enqueued_at)
        token = lane_queue_ms.set(int((start - enqueued_at) * 1000))
        enqueue_token = http_enqueued_at.set(enqueued_at)
        admission_token = http_admission.set(HTTPAdmission(enqueued_at, 'general'))
        handed_off = False
        try:
            handed_off = self._finish_http_request(request, client_address)
        finally:
            http_admission.reset(admission_token)
            http_enqueued_at.reset(enqueue_token)
            lane_queue_ms.reset(token)
            if not handed_off:
                self.shutdown_request(request)

    def _finish_http_request(self, request, client_address) -> bool:
        handoff = [request, None]
        token = _deferred_handoff.set(handoff)
        success = False
        handed_off = False
        try:
            self.finish_request(request, client_address)
            success = True
        except (TimeoutError, ConnectionError):
            pass
        except Exception:
            self.handle_error(request, client_address)
        finally:
            _deferred_handoff.reset(token)
            if handoff[1] is not None:
                handed_off = self._deferred.handoff(handoff[1], valid=success)
        return handed_off

    # LLM: hub 只是唤醒提示来源，可为空；恢复仍回放原请求并重新认证，停泊期间不持有 handler 或身份。
    # 函数用途: 在原已认证 handler 完成后移交连接，交给停泊 reactor 等待变化、提示或截止。
    def defer_http_response(self, handler, body, *, owner_id, scope_key, watch, seconds, hub=None,
                            start_at: float | None = None):
        """在原已认证 handler 完成后移交连接。恢复时原路由重新认证，票据不持有 handler。"""
        handoff = _deferred_handoff.get()
        if handoff is None or handoff[0] is not handler.connection or handoff[1] is not None:
            return False
        # 回放已解析的一条有界请求。保留原始身份头的顺序及重复字段，沿原认证规则重新判定。
        if (int(handler.headers.get('Content-Length', '0')) > HTTP_READY_PREFIX_BYTES
                or handler.headers.get('Transfer-Encoding') is not None):
            return False
        payload = hot_json.dumps(body, ensure_ascii=False).encode('utf-8')
        lines = [handler.raw_requestline.rstrip(b'\r\n')]
        retained = len(lines[0]) + len(payload)
        for name, value in handler.headers.raw_items():
            if name.casefold() in {'content-length', 'connection', 'expect'}:
                continue
            if '\r' in value or '\n' in value:
                return False
            line = f'{name}: {value}'.encode('iso-8859-1')
            retained += len(line) + 2
            if retained > HTTP_READY_PREFIX_BYTES:
                return False
            lines.append(line)
        lines.extend((f'Content-Length: {len(payload)}'.encode('ascii'), b'Connection: close', b'', payload))
        prefix = bytearray(b'\r\n'.join(lines))
        if len(prefix) > HTTP_READY_PREFIX_BYTES:
            return False
        now = time.monotonic()
        deadline = (now if start_at is None else start_at) + seconds
        if start_at is not None and now >= deadline:
            return False
        admission = http_admission.get()
        response = _DeferredHTTPResponse(handler.connection, handler.client_address, prefix,
            owner_id, scope_key, watch, deadline, hub=hub, lane=admission.lane if admission else 'general')
        try:
            reserved = self._deferred.reserve(response)
        except (RuntimeError, OSError, ValueError) as error:
            handler._send_json(503, {"ok": False, "error_code": "GATEWAY_HTTP_PARK_UNAVAILABLE",
                "message": f"HTTP 等候调度器无法启动（{type(error).__name__}），请用 wait=0 重读。",
                "effect": "not_started"})
            return True
        if not reserved:
            handler._send_json(503, {"ok": False, "error_code": "GATEWAY_HTTP_PARK_LIMIT",
                "message": "HTTP 等候连接容量已满，请稍后重连，或用 wait=0 读取当前页。",
                "effect": "not_started"})
            return True
        handler.close_connection = True
        handoff[1] = response
        return True

    def _resume_deferred_http(self, response):
        if getattr(response, "private_binding_delivery", False):
            if self._closing.is_set():
                self._reject_deferred_http(response)
                return
            try:
                future = self._binding_delivery_executor.submit(self._run_binding_delivery, response)
            except (RuntimeError, OSError, ValueError):
                self._reject_deferred_http(response)
                return
            except BaseException:
                self._deferred_http_done(response)
                raise
            try:
                self._deferred.track_binding_future(future)
            finally:
                future.add_done_callback(lambda completed: self._deferred_http_done(response))
            return
        lanes = self._lanes
        if lanes is None:
            executor, slots = self._request_executor, self._request_slots
            release = slots.release
        else:
            executor, slots = lanes.lane_resources(response.lane)
            release = partial(lanes.release_lane, response.lane, slots)
        if self._closing.is_set() or not slots.acquire(blocking=False):
            self._reject_deferred_http(response)
            return
        try:
            future = executor.submit(self._run_deferred_http, response)
        except (RuntimeError, OSError, ValueError):
            release()
            self._reject_deferred_http(response)
            return
        except BaseException:
            self._deferred_http_done(response, release)
            raise
        future.add_done_callback(lambda completed: self._deferred_http_done(response, release))

    def _reject_deferred_http(self, response):
        try:
            response.prefix.clear()
            self._reject_without_wait(response.connection, reason="HTTP_RESUME_UNAVAILABLE")
        finally:
            self._deferred.finished(response)

    def _run_deferred_http(self, response):
        self._serve_parked_connection(response)

    def _run_binding_delivery(self, response):
        self._serve_parked_connection(response)

    def _serve_parked_connection(self, response):
        if self._closing.is_set():
            return
        if time.monotonic() >= response.deadline + self.request_queue_timeout:
            try:
                response.connection.settimeout(0.2)
                response.connection.sendall(_BUSY_RESPONSES["HTTP_RESUME_UNAVAILABLE"])
            except OSError:
                pass
            return
        prefix, response.prefix = response.prefix, bytearray()
        connection = PrefetchedSocket(response.connection, prefix)
        connection.settimeout(self.request_socket_timeout)
        previous = current_deferred_watch()
        previous_response = getattr(_deferred_replay, "response", None)
        _deferred_replay.watch = response.watch
        _deferred_replay.response = response
        try:
            self._finish_http_request(connection, response.client_address)
        finally:
            _deferred_replay.watch = previous
            _deferred_replay.response = previous_response

    def _deferred_http_done(self, response, release=None):
        try:
            response.prefix.clear()
            self.shutdown_request(response.connection)
        finally:
            try:
                if release is not None:
                    release()
            finally:
                self._deferred.finished(response)

    # LLM: A queued request cancelled during shutdown never reaches the worker,
    # so its socket must be closed here. Slot release happens exactly once for
    # every successful submit, regardless of completion outcome.
    # 函数用途: 回收请求槽位，并关闭停机时尚未开始处理的连接。
    def _request_finished(
        self,
        future: Future[Any],
        request: socket.socket,
    ) -> None:
        if future.cancelled():
            self.shutdown_request(request)
        self._release_request_slot()

    def _release_request_slot(self):
        lanes = self._lanes
        if lanes is None:
            self._request_slots.release()
        else:
            lanes.release_lane('general', self._request_slots)

    # LLM: Overload is transport state, not task failure. Return a typed,
    # credential-free 503 with Retry-After and never enter a product handler.
    # 函数用途: 在 HTTP 层明确告知客户端网关繁忙，让现有退避逻辑稍后重连。
    def _reject_overloaded_request(self, request: socket.socket, *, reason="HTTP_ACCEPTANCE_UNCONFIRMED") -> None:
        self._send_busy_and_retire(request, reason=reason, nonblocking=False)

    def _reject_without_wait(self, request: socket.socket, *, reason="HTTP_ACCEPTANCE_UNCONFIRMED") -> None:
        self._send_busy_and_retire(request, reason=reason, nonblocking=True)

    def _send_busy_and_retire(self, request: socket.socket, *, reason: str, nonblocking: bool) -> None:
        payload = _BUSY_RESPONSES[reason]
        # HTTP/1.1 §9.6：有请求字节在途时，立即完全关闭可能让 TCP RST 抹掉已经发送的 503。
        try:
            if nonblocking:
                request.setblocking(False)
                if request.send(payload) != len(payload):
                    return
            else:
                request.settimeout(0.2)
                request.sendall(payload)
            if isinstance(request, ssl.SSLSocket):
                return
            with self._reject_lock:
                if not self._closing.is_set() and len(self._reject_drains) < self._reject_drain_capacity:
                    # 原票据必须立即且恰好关闭一次；副本只保 TCP 接收端，不持回放前缀、票据或执行权。
                    tail = request.dup()
                    try:
                        tail.setblocking(False)
                        self._reject_drains[tail] = (
                            time.monotonic() + min(self.request_queue_timeout, 1.0), HTTP_READY_PREFIX_BYTES)
                    except BaseException:
                        tail.close()
                        raise
        except OSError:
            pass
        finally:
            # 标准 shutdown_request 先 SHUT_WR 再关闭原句柄；接收端若仍有预算，由 service_actions 退役。
            self.shutdown_request(request)

    def service_actions(self) -> None:
        # 沿原 serve_forever 的周期收尾，不开线程、不等待客户端。每个拒绝连接只丢弃有限字节。
        with self._reject_lock:
            if not self._reject_drains:
                return
            pending = tuple(self._reject_drains.items())
        now = time.monotonic()
        for request, (deadline, remaining) in pending:
            consumed = 0
            if now < deadline:
                try:
                    consumed = len(request.recv(remaining))
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    pass
            with self._reject_lock:
                if request not in self._reject_drains:
                    continue
                if 0 < consumed < remaining:
                    self._reject_drains[request] = (deadline, remaining - consumed)
                    continue
                del self._reject_drains[request]
            request.close()

    # LLM: Stop admission before cancelling queued work. Running daemon workers
    # may finish their current durable handler, matching the former daemon-thread
    # shutdown boundary without an interpreter-wide join.
    # 函数用途: 停止接收新请求，取消尚未执行的排队请求并关闭监听套接字。
    def server_close(self) -> None:
        self._closing.set()
        self._deferred.close()
        if self._lanes is not None:
            self._lanes.close()
        with self._reject_lock:
            retiring = tuple(self._reject_drains)
            self._reject_drains.clear()
        for request in retiring:
            request.close()
        self._binding_delivery_executor.shutdown(wait=False, cancel_futures=True)
        self._request_executor.shutdown(wait=False, cancel_futures=True)
        super().server_close()


__all__ = ["GatewayBoundedHTTPServer"]
