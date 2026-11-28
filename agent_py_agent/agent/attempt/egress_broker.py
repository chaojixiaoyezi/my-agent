# LLM: Layer 3 宿主侧出站代理，只用标准库。运行模型命令的进程按需懒启动一个代理；每个“owner × 策略 × 宿主私网授权”
#   一条路由、一个监听：macOS 为 127.0.0.1 临时端口加每路由随机令牌（Seatbelt 只放行该端口），Linux 为私有目录中的
#   Unix socket（bind 进 bwrap --unshare-net 沙箱，由沙箱内转发器接到命名空间回环）。每个连接只解析一次 DNS，用
#   network_safety.egress_decision 裁决整组地址，只连固定 IP；支持 HTTP CONNECT 与绝对形式 HTTP/1.1，可串联宿主上游
#   HTTP 代理（向上游也只发固定 IP）。每条隧道一条结构化审计日志；全局与单路由并发都有上限；监听线程退出后由下一次
#   取路由重建（监督）；close() 关闭全部监听与在途隧道。拒绝一律返回带原因码、目标、模式与下一步的 403，不静默断开。
#   路由一经创建只按快照策略裁决：策略变化产生新路由，下一次启动的进程立即生效；已运行进程沿用启动时策略（与 L1 一致）。
#   路由按租约存活（RouteLease：规划持有、或经 bind_process 锚定到进程句柄）：最后一个租约释放且无在途隧道后，由该路由
#   监听线程的空闲周期（或 reap_idle_routes）退役，路由上限只数存活路由；route_for 取得的路由被钉住、永不自动退役。
#   改动须同步 test_egress_broker.py、test_egress_sandbox_e2e.py 与 docs/design/GATEWAY_LOCAL_TRUST.md。
# 模块用途: 为受 owner 出站策略约束的沙箱进程提供唯一出网通道，并为沙箱规划、/status 与工具结果提供出站事实。
from __future__ import annotations

import atexit
import base64
import binascii
import collections
import hashlib
import hmac
import importlib.util
import json
import logging
import os
import platform
import secrets
import selectors
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..contracts.gates.network_safety import EgressDecision, NetworkEgressPolicy, egress_decision

_LOGGER = logging.getLogger("agent_py_agent.egress")

# 全进程同时存活的出站隧道数上限；超过时新连接立即收到 503（不排队），防止单个进程耗尽线程。
_EGRESS_BROKER_MAX_TUNNELS_COUNT = 256
# 单条路由（一个 owner 的一份策略）同时存活的隧道数上限；保证一个 owner 不能占满全部隧道。
_EGRESS_ROUTE_MAX_TUNNELS_COUNT = 64
# 进程内最多同时维护的路由数；超过时新路由失败关闭（命令断网并报 egress=unavailable）。
_EGRESS_BROKER_MAX_ROUTES_COUNT = 1024
# 读取客户端代理请求头的字节上限；超过按畸形请求返回 400，避免超大头部占住隧道线程。
_EGRESS_REQUEST_HEADER_MAX_BYTES = 65536
# 等待客户端发完代理请求头的期限（秒）。
_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS = 30.0
# 代理连接目标或上游代理的 TCP 建连期限（秒）。
_EGRESS_CONNECT_TIMEOUT_SECONDS = 30.0
# 监听线程等待新连接时检查关闭标志的间隔（秒）。
_EGRESS_ACCEPT_POLL_SECONDS = 0.5
# 双向转发单次读取的字节数。
_EGRESS_SPLICE_CHUNK_BYTES = 65536
# 拒绝/繁忙等短响应的发送与延迟关闭期限（秒），对端不读或不关闭时都不能卡住监听线程。
_EGRESS_REPLY_TIMEOUT_SECONDS = 2.0

_EGRESS_FORWARDER = Path(importlib.util.find_spec("agent_py_agent.agent.attempt.egress_forwarder").origin)
_HOP_BY_HOP = frozenset({"proxy-authorization", "proxy-connection", "connection", "keep-alive"})
_TOKEN_USER = "egress"
# bind_process 在进程句柄上挂租约强引用所用的属性名（句柄存活即租约存活）。
_LEASE_ATTRIBUTE = "_my_agent_egress_lease"
# RFC 9110 token 字符集：请求头名只能由这些字符组成。
_HEADER_TOKEN_CHARS = frozenset("!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


class EgressUnavailable(RuntimeError):
    """出站强制无法建立（代理关闭、监听失败、平台不支持等）；reason 是稳定原因码，调用方据此关网并上报。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# LLM: 路由是可传给沙箱构造的不可变事实；令牌只在 macOS TCP 路由存在，repr 不显示。
# 类用途: 描述一条出站路由的监听地址（端口或 socket 路径）、所属 owner 与策略模式。
@dataclass(frozen=True)
class EgressRoute:
    kind: str
    key: str
    owner_id: str
    mode: str
    port: int = 0
    socket_path: str = ""
    token: str = field(default="", repr=False)

    # 函数用途: 返回带令牌的本机代理 URL（macOS 注入 HTTP(S)_PROXY）。
    def proxy_url(self) -> str:
        return f"http://{_TOKEN_USER}:{self.token}@127.0.0.1:{self.port}"


# LLM: 规划结果三选一：无 owner 出站层（route=None, fact=""，argv 逐字节不变）、经代理（route 非空）、或无法强制
#   （network_access=False, fact=unavailable:<原因>，命令断网运行并如实上报）。经代理时 lease 让路由保活：持有规划
#   （或其租约）即保活，全部引用丢弃即释放；lease 不参与相等比较与 repr，规划相等语义不变。
# 类用途: 一次沙箱启动的出站规划结论。
@dataclass(frozen=True)
class SandboxEgressPlan:
    network_access: bool
    route: EgressRoute | None = None
    fact: str = ""
    lease: RouteLease | None = field(default=None, compare=False, repr=False)

    # 函数用途: 返回 egress=<事实> 文本；没有 owner 出站层时为空串。
    @property
    def fact_text(self) -> str:
        return f"egress={self.fact}" if self.fact else ""

    # 函数用途: 释放本次规划持有的路由租约；没有租约时不做任何事。
    def release(self) -> None:
        if self.lease is not None:
            self.lease.release()

    # 函数用途: 把路由租约锚定到进程句柄（进程结束或句柄被回收即释放）；没有租约时不做任何事。
    def bind_process(self, process: object) -> None:
        if self.lease is not None:
            self.lease.bind_process(process)


# LLM: 代理侧的租约账目，不引用租约对象本身（否则租约永远不会被回收）；绑定进程只存弱引用，句柄回收不受阻。
# 类用途: 记录一个租约所属的监听与可选的绑定进程。
class _LeaseRecord:
    __slots__ = ("listener", "process")

    # 函数用途: 建立未绑定进程的租约账目。
    def __init__(self, listener: _Listener) -> None:
        self.listener = listener
        self.process: weakref.ref | None = None


# LLM: 租约三种释放途径：显式 release()、租约对象被回收（weakref.finalize）、绑定进程 returncode 非空或句柄被回收。
#   release 与 finalizer 都只往无锁队列追加（GC 可能在本线程已持代理锁时触发，取锁会自锁），由取路由、快照、
#   reap_idle_routes 与监听线程空闲周期在锁内排空；重复释放只会重复入队，排空时幂等。
# 类用途: 一次沙箱启动对一条出站路由的持有凭据。
class RouteLease:
    # 函数用途: 由 EgressBroker.acquire_route 创建；登记回收时的释放回调。
    def __init__(self, route: EgressRoute, record: _LeaseRecord, released: collections.deque) -> None:
        self.route = route
        self._record = record
        self._finalizer = weakref.finalize(self, released.append, record)

    # 函数用途: 释放租约（幂等，不取代理锁）。
    def release(self) -> None:
        self._finalizer()

    # LLM: 句柄上挂租约强引用（句柄存活即租约存活），代理侧只弱引用句柄；returncode 非空或句柄被回收即视为释放。
    #   句柄不接受属性或弱引用时尽力而为，退化为由调用方引用决定寿命，不抛错（不能因此让已启动的进程报失败）。
    # 函数用途: 把租约锚定到一个进程句柄（如 subprocess.Popen）。
    def bind_process(self, process: object) -> None:
        if not self._finalizer.alive:
            return
        try:
            setattr(process, _LEASE_ATTRIBUTE, self)
        except (AttributeError, TypeError):
            pass
        try:
            self._record.process = weakref.ref(process)
        except TypeError:
            pass


# 类用途: 宿主上游 HTTP 代理（host、port 与可选的 Proxy-Authorization 头值）。
@dataclass(frozen=True)
class UpstreamProxy:
    host: str
    port: int
    authorization: str = field(default="", repr=False)


# 类用途: 代理协议层的结构化拒绝（状态码、原因码、说明）。
class _ProxyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


# 类用途: 一次已解析的代理请求。
@dataclass
class _ProxyRequest:
    method: str
    target: str
    version: str
    headers: list[tuple[str, str]]
    leftover: bytes
    host: str = ""
    port: int = 0
    origin: str = ""

    # 函数用途: 按名字（不区分大小写）取第一个头的值。
    def header(self, name: str) -> str:
        lowered = name.lower()
        return next((value for key, value in self.headers if key.lower() == lowered), "")


# LLM: leases/pinned/tunnels 只在代理锁内读写；退役条件 = 未钉住、无存活租约、无在途隧道。
# 类用途: 一条路由的运行时状态（监听 socket、监听线程、策略快照、宿主私网授权、路由级并发槽、租约与在途隧道）。
@dataclass
class _Listener:
    route: EgressRoute
    policy: NetworkEgressPolicy
    grants: tuple[str, ...]
    sock: socket.socket
    slots: threading.BoundedSemaphore
    thread: threading.Thread | None = None
    alive: bool = True
    closing: bool = False
    leases: set[_LeaseRecord] = field(default_factory=set)
    pinned: bool = False
    tunnels: int = 0


# LLM: 上游只认 http:// 代理（SOCKS 等不串联，直接连接）；NO_PROXY 命中的目标直连，与宿主其它 HTTP 客户端一致。
# 函数用途: 从宿主进程环境读取 HTTPS/HTTP 上游代理，没有或不支持时返回 None。
def upstream_proxy_from_environment(environ: Mapping[str, str] | None = None) -> UpstreamProxy | None:
    source = os.environ if environ is None else environ
    raw = ""
    for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        raw = str(source.get(name) or "").strip()
        if raw:
            break
    if not raw:
        return None
    parsed = urllib.parse.urlsplit(raw if "://" in raw else f"http://{raw}")
    try:
        port = parsed.port or 80
    except ValueError:
        return None
    if parsed.scheme.lower() != "http" or not parsed.hostname:
        return None
    authorization = ""
    if parsed.username is not None:
        user = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        authorization = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return UpstreamProxy(parsed.hostname, port, authorization)


# 函数用途: 默认解析器：一次 getaddrinfo，返回全部地址文本。
def _default_resolver(host: str) -> tuple[str, ...]:
    answers = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    return tuple(str(sockaddr[0]) for *_prefix, sockaddr in answers)


# LLM: 端口来自 G4 进程内登记表（与模型命令沙箱同一来源）；登记表为空时 8420 仍由判定函数永久保护。
# 函数用途: 默认 Gateway 端口来源。
def _default_gateway_endpoint() -> tuple[tuple[int, ...], str]:
    from .sandbox import gateway_bound_ports

    ports = gateway_bound_ports()
    return ports, "known" if ports else "not_applicable"


# 函数用途: 默认本机地址探测，复用宿主网络闸同一实现（首次需要时才导入）。
def _default_local_address_probe(value: str) -> bool | None:
    from ..tooling.web import _probe_local_address

    return _probe_local_address(value)


# LLM: 只选 Linux 上普通进程可写、且 bwrap 新 /dev 或空根上可重建的位置；/tmp 会被沙箱换成任务临时区，不能用。
# 函数用途: 为 Unix socket 路由创建 0700 私有目录，找不到合适位置时抛 EgressUnavailable。
def _default_socket_root() -> Path:
    candidates = [Path("/dev/shm")]
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_dir:
        candidates.append(Path(runtime_dir))
    for base in candidates:
        if base.is_dir() and os.access(base, os.W_OK | os.X_OK):
            try:
                root = Path(tempfile.mkdtemp(prefix="my-agent-egress-", dir=base))
                root.chmod(0o700)
                return root
            except OSError:
                continue
    raise EgressUnavailable("EGRESS_SOCKET_DIR_UNAVAILABLE")


# LLM: 解释器取当前 Gateway 解释器的真实文件，只公开基础安装前缀（不含 my-agent 包）与单个转发器脚本；
#   解释器不在基础前缀内（如复制式 venv）时多公开其安装根。任何一项缺失都按无法强制处理。
# 函数用途: 返回 Linux 沙箱内运行转发器所需的 (解释器, 脚本, 需只读挂入的根)。
def egress_forwarder_runtime() -> tuple[str, str, tuple[Path, ...]]:
    try:
        python = Path(os.path.realpath(sys.executable))
        base = Path(sys.base_prefix).resolve(strict=True)
        script = _EGRESS_FORWARDER.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise EgressUnavailable("EGRESS_FORWARDER_UNAVAILABLE") from exc
    if not python.is_file() or not script.is_file() or not base.is_dir():
        raise EgressUnavailable("EGRESS_FORWARDER_UNAVAILABLE")
    roots = (base,) if python.is_relative_to(base) else (base, python.parent.parent)
    return str(python), str(script), (*roots, script)


# LLM: 出站代理本体；所有依赖可注入（解析器、Gateway 端口、本机探测、上游代理、socket 目录），测试与生产走同一实现。
# 类用途: 管理路由监听、并发上限、隧道转发、审计与关闭。
class EgressBroker:
    def __init__(
        self,
        *,
        resolver: Callable[[str], Iterable[object]] | None = None,
        gateway_endpoint: Callable[[], tuple[tuple[int, ...], str]] | None = None,
        local_address_probe: Callable[[str], bool | None] | None = None,
        upstream: UpstreamProxy | None = None,
        socket_root: Path | None = None,
        max_tunnels: int = _EGRESS_BROKER_MAX_TUNNELS_COUNT,
        route_max_tunnels: int = _EGRESS_ROUTE_MAX_TUNNELS_COUNT,
        connect_timeout: float = _EGRESS_CONNECT_TIMEOUT_SECONDS,
    ):
        self._resolver = resolver or _default_resolver
        self._gateway_endpoint = gateway_endpoint or _default_gateway_endpoint
        self._probe = local_address_probe or _default_local_address_probe
        self._upstream = upstream
        self._socket_root = socket_root
        self._owns_socket_root = False
        self._route_max_tunnels = max(1, int(route_max_tunnels))
        self._connect_timeout = float(connect_timeout)
        self._slots = threading.BoundedSemaphore(max(1, int(max_tunnels)))
        self._lock = threading.Lock()
        self._routes: dict[str, _Listener] = {}
        self._active: set[socket.socket] = set()
        # 租约释放队列：只追加（无锁），由持锁方排空。
        self._released: collections.deque[_LeaseRecord] = collections.deque()
        self._closed = False
        self._counters = {"tunnels_total": 0, "allowed_total": 0, "denied_total": 0, "errors_total": 0,
                          "busy_total": 0, "listener_restarts_total": 0, "routes_retired_total": 0}

    # LLM: 规划入口用的取路由：与 route_for 同一套复用/监督重建/发布逻辑，但不钉住，而是登记一个租约；租约全部释放且
    #   无在途隧道后路由自动退役。租约在同一次持锁内登记，取到的路由不会在交给调用方之前被退役。
    # 函数用途: 取得（必要时创建）一条正在服务的路由并返回其租约。
    def acquire_route(self, policy: NetworkEgressPolicy, *, owner_id: str = "", kind: str = "tcp",
                      grants: Iterable[str] = ()) -> RouteLease:
        with self._lock:
            listener = self._ready_listener_locked(policy, owner_id, kind, grants)
            record = _LeaseRecord(listener)
            listener.leases.add(record)
            return RouteLease(listener.route, record, self._released)

    # LLM: 兼容入口：同一 owner×策略×授权复用同一监听；监听线程已死或 socket 文件被删时重建（监督重启）；超出路由上限
    #   失败关闭。返回的路由被钉住、永不自动退役（旧语义），只随 close() 或监督重建结束。
    # 函数用途: 返回（必要时创建）一条可用且被钉住的路由。
    def route_for(self, policy: NetworkEgressPolicy, *, owner_id: str = "", kind: str = "tcp",
                  grants: Iterable[str] = ()) -> EgressRoute:
        with self._lock:
            listener = self._ready_listener_locked(policy, owner_id, kind, grants)
            listener.pinned = True
            return listener.route

    # LLM: 查找、监督重建、上限前先回收、建监听、起监听线程、发布都在同一次持锁内完成：线程起不来时关闭 socket、删私有
    #   目录、不发布并抛 EGRESS_BROKER_THREAD_UNAVAILABLE，同 key 的并发调用方只会拿到已在服务的路由，下一次取路由可重新
    #   成功。锁内启动线程不会死锁：Thread.start 只等新线程完成自举，监听线程要到首个空闲周期才取本锁。
    # 函数用途: 返回（必要时创建并发布）一条正在服务的路由监听；调用方须持锁。
    def _ready_listener_locked(self, policy: NetworkEgressPolicy, owner_id: str, kind: str,
                               grants: Iterable[str]) -> _Listener:
        if kind not in ("tcp", "uds"):
            raise EgressUnavailable("EGRESS_ROUTE_KIND_INVALID")
        grant_tuple = tuple(dict.fromkeys(item for item in grants if isinstance(item, str) and item))
        digest = hashlib.sha256(json.dumps([owner_id, list(grant_tuple)]).encode()).hexdigest()[:12]
        key = f"{kind}-{digest}-{policy.fingerprint()}"
        if self._closed:
            raise EgressUnavailable("EGRESS_BROKER_CLOSED")
        self._drain_released_locked()
        listener = self._routes.get(key)
        if listener is not None and listener.alive and (kind == "tcp" or os.path.exists(listener.route.socket_path)):
            return listener
        pinned = False
        if listener is not None:
            # 旧监听的端口/目录已不可用，持旧租约的进程也连不到新监听，租约不迁移；钉住属性随 key 保留。
            self._counters["listener_restarts_total"] += 1
            pinned = listener.pinned
            self._close_listener(listener)
            del self._routes[key]
        if len(self._routes) >= _EGRESS_BROKER_MAX_ROUTES_COUNT:
            self._reap_locked()
            if len(self._routes) >= _EGRESS_BROKER_MAX_ROUTES_COUNT:
                raise EgressUnavailable("EGRESS_ROUTE_LIMIT")
        listener = self._open_listener(key, policy, owner_id, kind, grant_tuple)
        listener.pinned = pinned
        thread = threading.Thread(target=self._accept_loop, args=(listener,), daemon=True,
                                  name=f"egress-accept-{key[:20]}")
        listener.thread = thread
        try:
            thread.start()
        except RuntimeError as exc:
            self._close_listener(listener)
            raise EgressUnavailable("EGRESS_BROKER_THREAD_UNAVAILABLE") from exc
        self._routes[key] = listener
        return listener

    # LLM: 确定性回收入口（测试与路由上限前调用）；生产中各路由监听线程每个空闲周期也对自己做同样检查。
    # 函数用途: 排空租约释放队列，退役全部无租约、无在途隧道的未钉住路由（含监听线程已死的），返回退役条数。
    def reap_idle_routes(self) -> int:
        with self._lock:
            return 0 if self._closed else self._reap_locked()

    # 函数用途: reap_idle_routes 的锁内实现；调用方须持锁。
    def _reap_locked(self) -> int:
        self._drain_released_locked()
        retired = 0
        for listener in list(self._routes.values()):
            self._prune_process_leases_locked(listener)
            if self._idle_locked(listener):
                self._retire_locked(listener)
                retired += 1
        return retired

    # 函数用途: 锁内排空租约释放队列（只有持锁方出队，追加方不取锁）。
    def _drain_released_locked(self) -> None:
        while self._released:
            record = self._released.popleft()
            record.listener.leases.discard(record)

    # LLM: 只读句柄的 returncode，不替调用方 poll/wait（回收 PID 归进程属主，如 PTY 组长要留到清退时才回收）。
    # 函数用途: 锁内释放本路由中绑定进程已结束或句柄已被回收的租约。
    def _prune_process_leases_locked(self, listener: _Listener) -> None:
        for record in [item for item in listener.leases if item.process is not None]:
            process = record.process()
            if process is None or getattr(process, "returncode", None) is not None:
                listener.leases.discard(record)

    # 函数用途: 判断路由是否可退役（未钉住、无存活租约、无在途隧道）；调用方须持锁。
    @staticmethod
    def _idle_locked(listener: _Listener) -> bool:
        return not listener.pinned and not listener.leases and listener.tunnels == 0

    # LLM: 锁内关闭：UDS 私有目录由 key 决定，锁外删除可能误删同 key 新建路由的目录。
    # 函数用途: 退役一条路由（移出路由表、关闭监听并删除私有目录）；调用方须持锁。
    def _retire_locked(self, listener: _Listener) -> None:
        if self._routes.get(listener.route.key) is listener:
            del self._routes[listener.route.key]
        self._close_listener(listener)
        self._counters["routes_retired_total"] += 1

    # LLM: 监听线程空闲周期调用；顺带排空全局释放队列，使释放无需额外监控线程即可在约一个轮询周期内生效。
    # 函数用途: 本路由空闲（或代理已关闭）时退役并返回 True，监听线程随即退出。
    def _retire_if_idle(self, listener: _Listener) -> bool:
        with self._lock:
            if self._closed or listener.closing:
                return True
            self._drain_released_locked()
            self._prune_process_leases_locked(listener)
            if not self._idle_locked(listener):
                return False
            self._retire_locked(listener)
            return True

    # 函数用途: 返回代理是否仍在服务。
    @property
    def closed(self) -> bool:
        return self._closed

    # 函数用途: 结构化运行事实（/status 与诊断用），不含令牌或 socket 路径。
    def snapshot(self) -> dict[str, object]:
        with self._lock:
            self._drain_released_locked()
            alive = sum(1 for item in self._routes.values() if item.alive)
            leases = sum(len(item.leases) for item in self._routes.values())
            return {"state": "closed" if self._closed else "running", "routes": len(self._routes),
                    "routes_alive": alive, "route_leases": leases, "active_sockets": len(self._active),
                    **self._counters}

    # LLM: 先置关闭标志再关监听与在途 socket；已在转发的线程会因 socket 关闭而结束，不等待它们。
    # 函数用途: 关闭全部路由与隧道，删除本代理创建的 socket 目录；可重复调用。
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            listeners = list(self._routes.values())
            self._routes.clear()
            active = list(self._active)
            self._active.clear()
        for listener in listeners:
            self._close_listener(listener)
        for sock in active:
            _shutdown_close(sock)
        if self._owns_socket_root and self._socket_root is not None:
            shutil.rmtree(self._socket_root, ignore_errors=True)

    # LLM: bind/chmod/listen 任一步失败都先关 socket、删本次建的私有目录再抛，不把 FD 与目录留给 GC 或下一次重建。
    # 函数用途: 创建一条路由的监听 socket（TCP 回环临时端口或私有 Unix socket）。
    def _open_listener(self, key: str, policy: NetworkEgressPolicy, owner_id: str, kind: str,
                       grants: tuple[str, ...]) -> _Listener:
        sock: socket.socket | None = None
        created_dir: Path | None = None
        try:
            if kind == "tcp":
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", 0))
                route = EgressRoute("tcp", key, owner_id, policy.mode, port=sock.getsockname()[1],
                                    token=secrets.token_hex(16))
            else:
                # 每条路由独占一个 0700 子目录：沙箱只 bind 该子目录，看不到其它 owner/策略的路由 socket。
                route_dir = self._socket_directory() / hashlib.sha256(key.encode()).hexdigest()[:20]
                shutil.rmtree(route_dir, ignore_errors=True)
                route_dir.mkdir(mode=0o700)
                created_dir = route_dir
                path = route_dir / "egress.sock"
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.bind(str(path))
                path.chmod(0o600)
                route = EgressRoute("uds", key, owner_id, policy.mode, socket_path=str(path))
            sock.listen(socket.SOMAXCONN)
            sock.settimeout(_EGRESS_ACCEPT_POLL_SECONDS)
        except OSError as exc:
            if sock is not None:
                sock.close()
            if created_dir is not None:
                shutil.rmtree(created_dir, ignore_errors=True)
            raise EgressUnavailable("EGRESS_BROKER_LISTEN_FAILED") from exc
        return _Listener(route, policy, grants, sock, threading.BoundedSemaphore(self._route_max_tunnels))

    # 函数用途: 返回（首次创建）Unix socket 私有目录。
    def _socket_directory(self) -> Path:
        if self._socket_root is None:
            self._socket_root = _default_socket_root()
            self._owns_socket_root = True
        self._socket_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self._socket_root

    # 函数用途: 关闭一条路由的监听并删除其 socket 文件。
    def _close_listener(self, listener: _Listener) -> None:
        listener.closing = True
        listener.alive = False
        _shutdown_close(listener.sock)
        if listener.route.socket_path:
            shutil.rmtree(Path(listener.route.socket_path).parent, ignore_errors=True)

    # LLM: 监听线程只做 accept 与限流；每个空闲轮询周期检查本路由是否可退役（无租约、无在途隧道、未钉住），可退役即
    #   关闭自身监听并退出；异常退出时标记死亡，由下一次取路由重建。
    # 函数用途: 路由监听循环。
    def _accept_loop(self, listener: _Listener) -> None:
        try:
            while not listener.closing and not self._closed:
                try:
                    conn, _address = listener.sock.accept()
                except TimeoutError:
                    if self._retire_if_idle(listener):
                        return
                    continue
                except OSError:
                    if listener.closing or self._closed:
                        return
                    raise
                self._dispatch(listener, conn)
        except Exception:  # noqa: BLE001 - 监督：记录后标记死亡，等待重建
            _LOGGER.exception("egress_listener_failed route=%s", listener.route.key)
        finally:
            listener.alive = False

    # LLM: 全局与路由两级非阻塞取槽；取不到立即回 503，不排队，保证单 owner 不能拖垮其它 owner。
    #   在途隧道计数在启动隧道线程前加一（_serve 的 finally 或启动失败时减一），退役判定因此看得到尚未开始服务的隧道。
    # 函数用途: 为新连接分配并发槽并启动隧道线程。
    def _dispatch(self, listener: _Listener, conn: socket.socket) -> None:
        conn.settimeout(None)
        if not self._slots.acquire(blocking=False):
            self._busy(conn)
            return
        if not listener.slots.acquire(blocking=False):
            self._slots.release()
            self._busy(conn)
            return
        with self._lock:
            listener.tunnels += 1
        try:
            threading.Thread(target=self._serve, args=(listener, conn), daemon=True, name="egress-tunnel").start()
        except RuntimeError:
            with self._lock:
                listener.tunnels -= 1
            listener.slots.release()
            self._slots.release()
            self._busy(conn)

    # 函数用途: 回 503 繁忙并关闭连接。
    def _busy(self, conn: socket.socket) -> None:
        with self._lock:
            self._counters["busy_total"] += 1
        _send_reply(conn, 503, "my-agent egress busy: EGRESS_BROKER_BUSY",
                    "出站代理并发隧道已满 [EGRESS_BROKER_BUSY]；请稍后重试或减少并发连接。")
        _linger_close(conn)

    # LLM: 一条隧道的完整处理：读请求 → 校验令牌 → 判定 → 连接固定 IP（可经上游）→ 回 200 或转发原请求 → 双向转发；
    #   每个分支都落一条审计记录，finally 归还并发槽、在途计数并关闭两端。conn 与 upstream 都在锁内核对关闭标志后才登记：
    #   close() 之后才到的一端不登记、不计入放行，直接由 finally 关闭（close() 已清点过在途集合，晚到的一端它关不到）。
    # 函数用途: 处理一个代理连接。
    def _serve(self, listener: _Listener, conn: socket.socket) -> None:
        started = time.monotonic()
        audit: dict[str, object] = {"event": "egress_tunnel", "route": listener.route.key,
                                    "owner_id": listener.route.owner_id, "mode": listener.policy.mode}
        upstream: socket.socket | None = None
        try:
            with self._lock:
                if self._closed:
                    audit.update(decision="error", code="EGRESS_BROKER_CLOSED")
                    return
                self._active.add(conn)
            conn.settimeout(_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS)
            request = _read_request(conn)
            audit["method"] = request.method
            if listener.route.kind == "tcp" and not _token_matches(request.header("Proxy-Authorization"),
                                                                   listener.route.token):
                raise _ProxyError(407, "EGRESS_PROXY_AUTH_REQUIRED",
                                  "出站代理需要本沙箱注入的代理凭据 [EGRESS_PROXY_AUTH_REQUIRED]；请使用环境变量 "
                                  "HTTP_PROXY/HTTPS_PROXY 中的完整代理地址，不要改写或去掉其中的用户名和令牌。")
            decision = self._decide(listener, request.host, request.port)
            audit.update(decision.evidence())
            if not decision.allowed:
                with self._lock:
                    self._counters["denied_total"] += 1
                audit["decision"] = "deny"
                _send_reply(conn, 403, decision.reason_phrase(), decision.message(),
                            extra=(("X-My-Agent-Egress", decision.code),))
                _linger_close(conn)
                return
            upstream = self._connect(decision)
            with self._lock:
                if self._closed:
                    audit.update(decision="error", code="EGRESS_BROKER_CLOSED")
                    return
                self._active.add(upstream)
                self._counters["allowed_total"] += 1
            audit["decision"] = "allow"
            if request.method == "CONNECT":
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if request.leftover:
                    upstream.sendall(request.leftover)
            else:
                upstream.sendall(_origin_form_head(request) + request.leftover)
            conn.settimeout(None)
            upstream.settimeout(None)
            sent, received = _splice(conn, upstream)
            audit.update(bytes_up=sent + len(request.leftover), bytes_down=received)
        except _ProxyError as exc:
            with self._lock:
                self._counters["errors_total" if exc.status != 403 else "denied_total"] += 1
            audit.update(decision="error", code=exc.code)
            _send_reply(conn, exc.status, f"my-agent egress error: {exc.code}", exc.message,
                        extra=(("X-My-Agent-Egress", exc.code),)
                        + ((("Proxy-Authenticate", 'Basic realm="my-agent-egress"'),) if exc.status == 407 else ()))
            _linger_close(conn)
        except (OSError, ValueError) as exc:
            with self._lock:
                self._counters["errors_total"] += 1
            audit.update(decision=audit.get("decision") or "error", code=audit.get("code") or "EGRESS_TUNNEL_IO_ERROR",
                         error=type(exc).__name__)
        finally:
            with self._lock:
                self._counters["tunnels_total"] += 1
                self._active.discard(conn)
                if upstream is not None:
                    self._active.discard(upstream)
                listener.tunnels -= 1
            if upstream is not None:
                _shutdown_close(upstream)
            _shutdown_close(conn)
            listener.slots.release()
            self._slots.release()
            audit["duration_ms"] = int((time.monotonic() - started) * 1000)
            _LOGGER.info("egress_tunnel %s", json.dumps(audit, ensure_ascii=False, sort_keys=True, default=str))

    # 函数用途: 用路由快照策略、宿主私网授权与当前 Gateway 端口事实做一次出站判定。
    def _decide(self, listener: _Listener, host: str, port: int) -> EgressDecision:
        ports, state = self._gateway_endpoint()
        return egress_decision(host, port, listener.policy, resolver=self._resolver,
                               allowed_private_hosts=listener.grants, gateway_ports=ports,
                               gateway_port_state=state, local_address_probe=self._probe)

    # LLM: 只连判定给出的固定 IP；串联上游时向上游 CONNECT 固定 IP，不把主机名交给上游再解析。
    # 函数用途: 建立到目标（或经上游代理到目标）的 TCP 连接。
    def _connect(self, decision: EgressDecision) -> socket.socket:
        target = (decision.pinned_ip, decision.port)
        upstream = self._upstream
        if upstream is not None and not urllib.request.proxy_bypass_environment(
                decision.host, {"no": os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""}):
            return _upstream_tunnel(upstream, target, self._connect_timeout)
        try:
            return socket.create_connection(target, timeout=self._connect_timeout)
        except OSError as exc:
            raise _ProxyError(502, "EGRESS_UPSTREAM_CONNECT_FAILED",
                              f"出站代理已放行 {decision.destination}，但连接固定地址 {decision.pinned_ip} 失败"
                              f"（{type(exc).__name__}）[EGRESS_UPSTREAM_CONNECT_FAILED]；目标服务可能未启动或不可达。") from exc


# 函数用途: 判断文本是否含控制字符（0x00-0x1F 与 0x7F；allow_tab 时放行 HTAB）。
def _has_control_char(text: str, *, allow_tab: bool) -> bool:
    return any((ord(char) < 0x20 and not (allow_tab and char == "\t")) or ord(char) == 0x7F for char in text)


# LLM: 请求头有总字节与时限上界；只接受 CONNECT authority 形式与 http 绝对形式，其余返回 400 并说明原因。
#   按 CRLF 切行后，请求行与头行里不得再有裸 CR/LF 或其它控制字符（头值只容许 HTAB），头名必须是 RFC 9110 token：
#   目标服务器可能把裸 LF 当行尾，把一个头值拆成新的头（转发后的请求走私）。
# 函数用途: 读取并解析一个代理请求。
def _read_request(conn: socket.socket) -> _ProxyRequest:
    buffer = bytearray()
    while b"\r\n\r\n" not in buffer:
        if len(buffer) > _EGRESS_REQUEST_HEADER_MAX_BYTES:
            raise _ProxyError(400, "EGRESS_REQUEST_TOO_LARGE", "代理请求头过大 [EGRESS_REQUEST_TOO_LARGE]。")
        chunk = conn.recv(4096)
        if not chunk:
            raise _ProxyError(400, "EGRESS_REQUEST_INCOMPLETE", "代理请求不完整 [EGRESS_REQUEST_INCOMPLETE]。")
        buffer += chunk
    head, _separator, leftover = bytes(buffer).partition(b"\r\n\r\n")
    try:
        lines = head.decode("latin-1").split("\r\n")
        if _has_control_char(lines[0], allow_tab=False):
            raise ValueError("control character in request line")
        method, target, version = lines[0].split(" ")
    except ValueError as exc:
        raise _ProxyError(400, "EGRESS_REQUEST_INVALID", "代理请求行不合法 [EGRESS_REQUEST_INVALID]。") from exc
    if not method.isalpha() or not method.isupper() or version not in ("HTTP/1.0", "HTTP/1.1"):
        raise _ProxyError(400, "EGRESS_REQUEST_INVALID", "代理请求行不合法 [EGRESS_REQUEST_INVALID]。")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if (not separator or not name or not _HEADER_TOKEN_CHARS.issuperset(name)
                or _has_control_char(value, allow_tab=True)):
            raise _ProxyError(400, "EGRESS_REQUEST_INVALID", "代理请求头不合法 [EGRESS_REQUEST_INVALID]。")
        headers.append((name, value.strip()))
    request = _ProxyRequest(method, target, version, headers, leftover)
    if method == "CONNECT":
        request.host, request.port = _authority(target)
    else:
        request.host, request.port, request.origin = _absolute_target(target)
    return request


# LLM: authority 形式（RFC 9112 §3.2.3）只有 host:port；"?"/"#" 会被 urlsplit 静默切进 query/fragment，必须拒绝。
# 函数用途: 解析 CONNECT 的 host:port / [v6]:port，端口必填。
def _authority(target: str) -> tuple[str, int]:
    parsed = urllib.parse.urlsplit(f"//{target}")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if ("?" in target or "#" in target or not parsed.hostname or port is None or parsed.username is not None
            or parsed.path or not 1 <= port <= 65535):
        raise _ProxyError(400, "EGRESS_REQUEST_INVALID", f"CONNECT 目标 {target!r} 不是 host:port [EGRESS_REQUEST_INVALID]。")
    return parsed.hostname, port


# LLM: 普通 HTTP 只接受 http:// 绝对形式（HTTPS 走 CONNECT）；不接受 URL 内凭据。
# 函数用途: 解析绝对形式请求目标，返回 (主机, 端口, origin 形式路径)。
def _absolute_target(target: str) -> tuple[str, int, str]:
    parsed = urllib.parse.urlsplit(target)
    try:
        port = parsed.port or 80
    except ValueError:
        port = 0
    if parsed.scheme.lower() != "http" or not parsed.hostname or parsed.username is not None or not 1 <= port <= 65535:
        raise _ProxyError(400, "EGRESS_REQUEST_INVALID",
                          f"代理只接受 CONNECT host:port 或 http:// 绝对 URL，收到 {target[:200]!r} [EGRESS_REQUEST_INVALID]。")
    origin = parsed.path or "/"
    if parsed.query:
        origin += "?" + parsed.query
    return parsed.hostname, port, origin


# LLM: 改写为 origin 形式并去掉逐跳头，固定 Connection: close，使每个连接只服务一个请求（下一请求可能换目标，必须重新判定）。
#   RFC 9112 §3.2.2：代理收到绝对形式请求必须忽略客户端 Host 头，改用目标 authority；丢弃全部客户端 Host，只发一个。
# 函数用途: 生成转发给目标服务器的请求头字节。
def _origin_form_head(request: _ProxyRequest) -> bytes:
    host = f"[{request.host}]" if ":" in request.host else request.host
    lines = [f"{request.method} {request.origin} {request.version}",
             f"Host: {host}" if request.port == 80 else f"Host: {host}:{request.port}"]
    for name, value in request.headers:
        lowered = name.lower()
        if lowered in _HOP_BY_HOP or lowered == "host":
            continue
        lines.append(f"{name}: {value}")
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


# 函数用途: 校验 Proxy-Authorization 的 Basic 凭据密码是否等于路由令牌（常量时间比较）。
def _token_matches(header: str, token: str) -> bool:
    scheme, _separator, value = header.partition(" ")
    if scheme.lower() != "basic" or not token:
        return False
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    _user, separator, password = decoded.partition(":")
    return bool(separator) and hmac.compare_digest(password.encode(), token.encode())


# LLM: 向上游代理 CONNECT 固定 IP；上游拒绝或响应异常都按 502 报告，不回退直连。
# 函数用途: 经上游 HTTP 代理建立到固定目标的隧道。
def _upstream_tunnel(upstream: UpstreamProxy, target: tuple[str, int], timeout: float) -> socket.socket:
    host, port = target
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    try:
        sock = socket.create_connection((upstream.host, upstream.port), timeout=timeout)
    except OSError as exc:
        raise _ProxyError(502, "EGRESS_UPSTREAM_PROXY_UNAVAILABLE",
                          f"宿主上游代理 {upstream.host}:{upstream.port} 无法连接 [EGRESS_UPSTREAM_PROXY_UNAVAILABLE]。") from exc
    try:
        auth = f"Proxy-Authorization: {upstream.authorization}\r\n" if upstream.authorization else ""
        sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n{auth}\r\n".encode("latin-1"))
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk or len(response) > _EGRESS_REQUEST_HEADER_MAX_BYTES:
                raise OSError("upstream proxy closed")
            response += chunk
        status_line = bytes(response).split(b"\r\n", 1)[0].decode("latin-1")
        if status_line.split(" ")[1:2] != ["200"]:
            raise _ProxyError(502, "EGRESS_UPSTREAM_PROXY_REFUSED",
                              f"宿主上游代理拒绝连接 {authority}：{status_line[:120]} [EGRESS_UPSTREAM_PROXY_REFUSED]。")
        return sock
    except _ProxyError:
        _shutdown_close(sock)
        raise
    except OSError as exc:
        _shutdown_close(sock)
        raise _ProxyError(502, "EGRESS_UPSTREAM_PROXY_UNAVAILABLE",
                          f"宿主上游代理 {upstream.host}:{upstream.port} 隧道失败 [EGRESS_UPSTREAM_PROXY_UNAVAILABLE]。") from exc


# LLM: 按方向半关闭；任一端异常即结束整条隧道。返回 (客户端→目标字节, 目标→客户端字节)。
# 函数用途: 在客户端与目标之间双向转发字节直到两端都结束。
def _splice(client: socket.socket, target: socket.socket) -> tuple[int, int]:
    counts = {client: 0, target: 0}
    selector = selectors.DefaultSelector()
    selector.register(client, selectors.EVENT_READ, target)
    selector.register(target, selectors.EVENT_READ, client)
    open_reads = 2
    try:
        while open_reads:
            for key, _events in selector.select():
                source, sink = key.fileobj, key.data
                data = source.recv(_EGRESS_SPLICE_CHUNK_BYTES)
                if not data:
                    selector.unregister(source)
                    open_reads -= 1
                    try:
                        sink.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                sink.sendall(data)
                counts[source] += len(data)
    except OSError:
        pass
    finally:
        selector.close()
    return counts[client], counts[target]


# LLM: 状态行原因只用 ASCII（客户端会把它显示进错误），正文是完整中文说明；发送有短时限，失败忽略。
# 函数用途: 发送一个带说明正文的简短 HTTP 响应。
def _send_reply(conn: socket.socket, status: int, reason: str, body_text: str,
                extra: tuple[tuple[str, str], ...] = ()) -> None:
    body = (body_text + "\n").encode("utf-8")
    safe_reason = "".join(char for char in reason if 32 <= ord(char) < 127)[:200]
    headers = [f"HTTP/1.1 {status} {safe_reason}", "Content-Type: text/plain; charset=utf-8",
               f"Content-Length: {len(body)}", "Connection: close", *(f"{name}: {value}" for name, value in extra)]
    try:
        conn.settimeout(_EGRESS_REPLY_TIMEOUT_SECONDS)
        conn.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("latin-1") + body)
    except OSError:
        pass


# LLM: 短响应后的延迟关闭：先 SHUT_WR 发 FIN，再在回复期限内读掉对端已发出的字节（总量以请求头上限为界）后关闭。
#   直接关闭仍有未读数据的 socket 会发 RST，客户端可能先收到 RST 而丢掉已到达的 403/503（3.14t 实测 ECONNRESET）；
#   总时限与字节上限保证慢客户端拖不住监听线程。
# 函数用途: 发送拒绝/繁忙等短响应后尽量无 RST 地关闭客户端连接。
def _linger_close(sock: socket.socket) -> None:
    deadline = time.monotonic() + _EGRESS_REPLY_TIMEOUT_SECONDS
    drained = 0
    try:
        sock.shutdown(socket.SHUT_WR)
        while drained <= _EGRESS_REQUEST_HEADER_MAX_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            chunk = sock.recv(_EGRESS_SPLICE_CHUNK_BYTES)
            if not chunk:
                break
            drained += len(chunk)
    except OSError:
        pass
    _shutdown_close(sock)


# 函数用途: 尽力关闭一个 socket（先 shutdown 唤醒对端读）。
def _shutdown_close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


_DEFAULT_BROKER: EgressBroker | None = None
_DEFAULT_LOCK = threading.Lock()
_LAST_UNAVAILABLE = {"reason": "", "at": 0.0}


# LLM: 进程级单例按需创建；已关闭的实例不复用（重新创建即监督重启）；上游代理取宿主进程环境。
# 函数用途: 返回本进程的出站代理。
def default_egress_broker() -> EgressBroker:
    global _DEFAULT_BROKER
    with _DEFAULT_LOCK:
        if _DEFAULT_BROKER is None or _DEFAULT_BROKER.closed:
            _DEFAULT_BROKER = EgressBroker(upstream=upstream_proxy_from_environment())
        return _DEFAULT_BROKER


# 函数用途: 关闭本进程出站代理（进程退出时调用；之后再取会新建）。
def shutdown_default_egress_broker() -> None:
    global _DEFAULT_BROKER
    with _DEFAULT_LOCK:
        broker, _DEFAULT_BROKER = _DEFAULT_BROKER, None
    if broker is not None:
        broker.close()


atexit.register(shutdown_default_egress_broker)


# 函数用途: 记录最近一次无法强制的原因，供 /status 展示。
def _record_unavailable(reason: str) -> None:
    _LAST_UNAVAILABLE.update(reason=reason, at=time.time())


# LLM: /status 只给状态、计数与最近一次 unavailable 原因，不给令牌、socket 路径或 owner 列表。
# 函数用途: 返回本进程出站代理的结构化状态。
def egress_status() -> dict[str, object]:
    broker = _DEFAULT_BROKER
    payload: dict[str, object] = {"broker": "not_started"} if broker is None else {"broker": "running", **broker.snapshot()}
    if broker is not None and broker.closed:
        payload["broker"] = "closed"
    reason = _LAST_UNAVAILABLE["reason"]
    payload["last_unavailable"] = f"unavailable:{reason}" if reason else ""
    return payload


# LLM: 单一规划入口：网络已关、无记录或策略不收窄时原样返回（argv 逐字节不变）；记录损坏、平台不支持、转发器缺失或
#   代理不可用时 network_access=False 并给 unavailable:<原因>；只有拿到路由才经代理开网。经代理时规划携带路由租约：
#   调用方须在进程存活期间持有规划，或用 plan.bind_process(进程句柄) 把租约交给进程；全部引用丢弃即释放，路由随后退役。
# 函数用途: 根据宿主下发的 owner 出站记录为一次沙箱启动做出站规划。
def plan_sandbox_egress(record: object, *, network_access: bool, platform_name: str | None = None,
                        broker: EgressBroker | None = None) -> SandboxEgressPlan:
    if not network_access or record is None:
        return SandboxEgressPlan(network_access)
    policy = NetworkEgressPolicy.from_record(record)
    if policy is None:
        _record_unavailable("EGRESS_POLICY_INVALID")
        return SandboxEgressPlan(False, None, "unavailable:EGRESS_POLICY_INVALID")
    if not policy.restricts:
        return SandboxEgressPlan(True)
    system = platform_name or platform.system()
    kind = {"Darwin": "tcp", "Linux": "uds"}.get(system)
    try:
        if kind is None:
            raise EgressUnavailable("EGRESS_PLATFORM_UNSUPPORTED")
        if kind == "uds":
            egress_forwarder_runtime()
        record_map = record if isinstance(record, Mapping) else {}
        grants = record_map.get("private_grants") if isinstance(record_map.get("private_grants"), (list, tuple)) else ()
        lease = (broker or default_egress_broker()).acquire_route(
            policy, owner_id=str(record_map.get("owner_id") or ""), kind=kind, grants=grants)
    except EgressUnavailable as exc:
        _record_unavailable(exc.reason)
        return SandboxEgressPlan(False, None, f"unavailable:{exc.reason}")
    return SandboxEgressPlan(True, lease.route, policy.mode, lease=lease)


__all__ = [
    "EgressBroker",
    "EgressRoute",
    "EgressUnavailable",
    "RouteLease",
    "SandboxEgressPlan",
    "UpstreamProxy",
    "default_egress_broker",
    "egress_forwarder_runtime",
    "egress_status",
    "plan_sandbox_egress",
    "shutdown_default_egress_broker",
    "upstream_proxy_from_environment",
]
