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
import errno
import hashlib
import hmac
import importlib.util
import json
import logging
import os
import platform
import re
import secrets
import selectors
import shutil
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import weakref
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .netns_egress import NetnsEgressHandle, NetnsEgressManager, NetnsEgressPlan

from ..common.cancellation import (
    bind_cancellation_token,
    raise_if_cancelled,
    register_cancellation_callback,
)
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.heartbeat import process_start_time
from ..common.nofollow_fs import open_verified_nofollow_directory
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..contracts.gates.network_safety import (
    EgressDecision,
    NetworkEgressPolicy,
    cap_network_egress,
    egress_decision,
)
from ..runtime_db.operations import holder_is_alive

_LOGGER = logging.getLogger("agent_py_agent.egress")

# 全进程同时存活的出站隧道数上限；超过时新连接立即收到 503（不排队），防止单个进程耗尽线程。
_EGRESS_BROKER_MAX_TUNNELS_COUNT = 256
# 单条路由（一个 owner 的一份策略）同时存活的隧道数上限；保证一个 owner 不能占满全部隧道。
_EGRESS_ROUTE_MAX_TUNNELS_COUNT = 64
# 主机名称解析与出站路由使用同一并发量级。解析调用到期后仍占用工位，直到原解析返回。
_NETNS_RESOLVER_POOL = DurableDaemonThreadPoolExecutor(
    max_workers=_EGRESS_ROUTE_MAX_TUNNELS_COUNT, thread_name_prefix="netns-resolve",
)
_NETNS_RESOLVER_SLOTS = threading.BoundedSemaphore(_EGRESS_ROUTE_MAX_TUNNELS_COUNT)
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
# 逐跳头不跨连接，消息分帧头由代理根据解析结果重建。
_HOP_BY_HOP = frozenset({"proxy-authorization", "proxy-authenticate", "proxy-connection", "connection",
                         "keep-alive", "te", "trailer", "transfer-encoding", "upgrade"})
# 区分未指定代理（按请求环境选择）与显式直连。
FROM_ENVIRONMENT: object = object()
# 客户端连接中止和可重试的系统错误不改变监听代次。
_TRANSIENT_ACCEPT_ERRORS = frozenset(
    number for name in ("ECONNABORTED", "EINTR", "EAGAIN", "EWOULDBLOCK", "ENOBUFS", "EPROTO")
    if (number := getattr(errno, name, None)) is not None
)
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
    max_tunnels: int = 0
    protocols: tuple[str, ...] = ("http",)

    # 函数用途: 返回带令牌的本机代理 URL（macOS 注入 HTTP(S)_PROXY）。
    def proxy_url(self) -> str:
        return f"http://{_TOKEN_USER}:{self.token}@127.0.0.1:{self.port}"

    # 函数用途: 返回 SOCKS5 代理 URL（启用远端域名解析 socks5h://，供 ALL_PROXY 使用）。
    def socks5_proxy_url(self) -> str:
        if self.token:
            return f"socks5h://{_TOKEN_USER}:{self.token}@127.0.0.1:{self.port}"
        return f"socks5h://127.0.0.1:{self.port}"


def _teardown_netns_box(box: list[NetnsEgressHandle | None]) -> None:
    handle = box[0]
    if handle is None:
        return
    report = handle.teardown()
    if report.ok:
        box[0] = None


# LLM: 规划结果三选一：无 owner 出站层（route=None, fact=""，argv 逐字节不变）、经代理（route 非空）、经 L2 netns（netns_plan 非空）、
#   或无法强制（network_access=False, fact=unavailable:<原因>，命令断网运行并如实上报）。经代理或 L2 netns 时规划持有租约/句柄。
# 类用途: 一次沙箱启动的出站规划结论。
@dataclass(frozen=True)
class SandboxEgressPlan:
    network_access: bool
    route: EgressRoute | None = None
    fact: str = ""
    lease: RouteLease | None = field(default=None, compare=False, repr=False)
    netns_plan: NetnsEgressPlan | None = field(default=None, compare=False, repr=False)
    netns_manager: NetnsEgressManager | None = field(default=None, compare=False, repr=False)
    _netns_handle_box: list[NetnsEgressHandle | None] = field(
        default_factory=lambda: [None], init=False, compare=False, repr=False,
    )

    @property
    def netns_handle(self) -> NetnsEgressHandle | None:
        return self._netns_handle_box[0]

    def effective_netns_plan(self) -> NetnsEgressPlan | None:
        handle = self._netns_handle_box[0]
        return handle.plan if handle is not None else self.netns_plan

    def provision_netns(self) -> NetnsEgressHandle | None:
        if self.netns_plan is None or not self.netns_plan.network_access:
            return None
        if self._netns_handle_box[0] is not None:
            return self._netns_handle_box[0]
        from .netns_egress import default_netns_manager

        mgr = self.netns_manager or default_netns_manager()
        handle = mgr.provision(self.netns_plan)
        self._netns_handle_box[0] = handle
        return handle

    # 函数用途: 释放本次规划持有的 L1 路由租约与 L2 netns 句柄；没有租约时不做任何事。
    def release(self) -> None:
        if self.lease is not None:
            self.lease.release()
        _teardown_netns_box(self._netns_handle_box)

    def handoff_netns_cleanup(self) -> bool:
        """物理代次退出后，由共享服务接手续写审计和清退资源。"""
        handle = self._netns_handle_box[0]
        if handle is not None and not handle.request_cleanup():
            return False
        self._netns_handle_box[0] = None
        return True

    # 函数用途: 把 L1 路由租约交给进程句柄；L2 由创建方按物理退出证明显式交接。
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


class EgressConnectError(OSError):
    """固定地址连接失败。调用方可使用既有的 HTTP 状态与出站原因码。"""

    def __init__(self, status: int, error_code: str, message: str):
        super().__init__(message)
        self.status = status
        self.error_code = error_code


# 类用途: 代理协议层的结构化拒绝（状态码、原因码、说明）。
class _ProxyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


class _Socks5:
    """RFC 1928 / RFC 1929 SOCKS5 协议字节常量。"""

    VERSION = 0x05
    AUTH_NONE = 0x00
    AUTH_USERPASS = 0x02
    AUTH_NO_ACCEPTABLE = 0xFF
    USERPASS_VERSION = 0x01
    USERPASS_SUCCESS = 0x00
    USERPASS_FAILURE = 0x01
    CMD_CONNECT = 0x01
    ATYP_IPV4 = 0x01
    ATYP_DOMAIN = 0x03
    ATYP_IPV6 = 0x04
    REP_SUCCEEDED = 0x00
    REP_GENERAL_FAILURE = 0x01
    REP_NOT_ALLOWED = 0x02
    REP_NETWORK_UNREACHABLE = 0x03
    REP_HOST_UNREACHABLE = 0x04
    REP_CONNECTION_REFUSED = 0x05
    REP_TTL_EXPIRED = 0x06
    REP_COMMAND_NOT_SUPPORTED = 0x07
    REP_ADDRESS_NOT_SUPPORTED = 0x08


class _Socks5Error(Exception):
    def __init__(self, rep: int, code: str, *, is_denial: bool = False):
        super().__init__(code)
        self.rep = rep
        self.code = code
        self.is_denial = is_denial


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
    host_root: Path | None = None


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


_SOCKET_ROOT_PREFIX = "my-agent-egress-"


def _abandoned_socket_tree(fd: int, path: Path, uid: int, cutoff: float | None, *, route: bool = False) -> bool:
    """只认代理的两层目录。旧版没有持主，须核对每个子项的时间和监听。"""
    before = os.fstat(fd)
    if before.st_uid != uid:
        return False
    children = []
    with os.scandir(fd) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if info.st_uid != uid or stat.S_ISLNK(info.st_mode):
                return False
            if not route and entry.name.startswith(".holder-"):
                owner = re.fullmatch(r"\.holder-([1-9][0-9]{0,9})-([0-9]+(?:\.[0-9]+)?)?", entry.name)
                if (not owner or not stat.S_ISREG(info.st_mode) or int(owner[1]) > 0x7fffffff
                        or holder_is_alive(int(owner[1]), owner[2] or "")):
                    return False
                cutoff = None
            else:
                children.append((entry.name, info))
                if len(children) > _EGRESS_BROKER_MAX_ROUTES_COUNT:
                    return False
    if cutoff is not None and before.st_mtime > cutoff:
        return False
    for name, info in children:
        if cutoff is not None and info.st_mtime > cutoff:
            return False
        if not route and stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                if not _abandoned_socket_tree(child, path / name, uid, cutoff, route=True):
                    return False
            finally:
                os.close(child)
        elif stat.S_ISSOCK(info.st_mode):
            if cutoff is not None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.setblocking(False)
                    if probe.connect_ex(str(path / name)) != errno.ECONNREFUSED:
                        return False
        else:
            return False
    return before.st_ctime_ns == os.fstat(fd).st_ctime_ns


def _reap_socket_roots(base: Path, new: Path) -> None:
    uid, cutoff = os.geteuid(), time.time() - DAY_SECONDS
    parent = open_verified_nofollow_directory(base)
    try:
        with os.scandir(parent) as siblings:
            for entry in siblings:
                if not entry.name.startswith(_SOCKET_ROOT_PREFIX) or entry.name == new.name:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if info.st_uid != uid or not stat.S_ISDIR(info.st_mode):
                        continue
                    fd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    try:
                        if not _abandoned_socket_tree(fd, base / entry.name, uid, cutoff):
                            continue
                        current = os.stat(entry.name, dir_fd=parent, follow_symlinks=False)
                        if os.path.samestat(os.fstat(fd), current) and info.st_ctime_ns == current.st_ctime_ns:
                            shutil.rmtree(entry.name, dir_fd=parent)
                            _LOGGER.info("EGRESS_SOCKET_ROOT_RECLAIMED root=%s", entry.name)
                    finally:
                        os.close(fd)
                except FileNotFoundError:  # absent: 另一个代理已收走目录或刚关闭这条路由
                    continue
                except OSError as exc:  # keep: EGRESS_SOCKET_ROOT_KEPT 无法核实的目录留给下一次启动
                    _LOGGER.warning("EGRESS_SOCKET_ROOT_KEPT root=%s error=%s", entry.name, exc)
    finally:
        os.close(parent)


# LLM: 只选 Linux 上普通进程可写、且 bwrap 新 /dev 或空根上可重建的位置；/tmp 会被沙箱换成任务临时区，不能用。
# 函数用途: 为 Unix socket 路由创建 0700 私有目录，找不到合适位置时抛 EgressUnavailable。
def _default_socket_root() -> Path:
    candidates = [Path("/dev/shm")]
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_dir:
        candidates.append(Path(runtime_dir))
    for base in candidates:
        if base.is_dir(follow_symlinks=False) and os.access(base, os.W_OK | os.X_OK):
            try:
                root = Path(tempfile.mkdtemp(prefix=_SOCKET_ROOT_PREFIX, dir=base))
                root.chmod(0o700)
                # 文件名一次发表，既不延长 socket 地址，也不把持主文件挂进沙箱。
                pid = os.getpid()
                birth = process_start_time(pid)
                if birth is None:
                    _LOGGER.warning("EGRESS_SOCKET_START_UNAVAILABLE pid=%d 仅在进程退出后回收", pid)
                (root / f".holder-{pid}-{birth or ''}").touch(mode=0o600, exist_ok=False)
            except OSError as exc:  # keep: EGRESS_SOCKET_DIR_UNAVAILABLE 继续检查既有候选位置
                _LOGGER.warning("EGRESS_SOCKET_DIR_UNAVAILABLE base=%s error=%s", base, exc)
                continue
            try:
                _reap_socket_roots(base, root)
            except OSError as exc:  # keep: EGRESS_SOCKET_ROOT_KEPT 扫描不可用不影响新监听
                _LOGGER.warning("EGRESS_SOCKET_ROOT_KEPT base=%s error=%s", base, exc)
            return root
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
                          "busy_total": 0, "listener_restarts_total": 0, "routes_retired_total": 0,
                          "audit_write_failures_total": 0, "socks5_tunnels_total": 0}

    # LLM: 规划入口用的取路由：与 route_for 同一套复用/监督重建/发布逻辑，但不钉住，而是登记一个租约；租约全部释放且
    #   无在途隧道后路由自动退役。租约在同一次持锁内登记，取到的路由不会在交给调用方之前被退役。
    # 函数用途: 取得（必要时创建）一条正在服务的路由并返回其租约。
    def acquire_route(self, policy: NetworkEgressPolicy, *, owner_id: str = "", kind: str = "tcp",
                      grants: Iterable[str] = (), host_root: Path | None = None) -> RouteLease:
        with self._lock:
            listener = self._ready_listener_locked(policy, owner_id, kind, grants, host_root=host_root)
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
                               grants: Iterable[str], *, host_root: Path | None = None) -> _Listener:
        if kind not in ("tcp", "uds"):
            raise EgressUnavailable("EGRESS_ROUTE_KIND_INVALID")
        grant_tuple = tuple(dict.fromkeys(item for item in grants if isinstance(item, str) and item))
        scope = [owner_id, list(grant_tuple)]
        if host_root is not None:
            scope.append(str(host_root))
        digest = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:12]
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
        listener.host_root = host_root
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

    # LLM: 关监听并唤醒在途线程；连接描述符由持有它的线程关闭。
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
            # 跨线程 close 会先撤销选择器登记，等待线程可能收不到 shutdown 的就绪事件。
            _shutdown_socket(sock)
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
                                    token=secrets.token_hex(16), max_tunnels=self._route_max_tunnels,
                                    protocols=("http", "socks5"))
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
                route = EgressRoute("uds", key, owner_id, policy.mode, socket_path=str(path),
                                    max_tunnels=self._route_max_tunnels, protocols=("http", "socks5"))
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
                except OSError as exc:
                    if listener.closing or self._closed:
                        return
                    if exc.errno in _TRANSIENT_ACCEPT_ERRORS:
                        continue
                    if exc.errno in (errno.EBADF, errno.ENOTSOCK) or (
                            exc.errno == errno.EINVAL and listener.sock.fileno() < 0):
                        raise
                    # 资源紧张或系统返回未分类的错误时退避，保留已发给进程的路由。
                    if exc.errno not in (errno.EMFILE, errno.ENFILE):
                        _LOGGER.warning("egress_accept_retry route=%s errno=%s", listener.route.key, exc.errno)
                    time.sleep(_EGRESS_ACCEPT_POLL_SECONDS)
                    if self._retire_if_idle(listener):
                        return
                    continue
                self._dispatch(listener, conn)
        except Exception:  # noqa: BLE001 - 监督：记录后标记死亡，等待重建
            _LOGGER.exception("egress_listener_failed route=%s", listener.route.key)
        finally:
            listener.alive = False

    # LLM: 全局与路由两级非阻塞取槽；取不到立即回 503，不排队，保证单 owner 不能拖垮其它 owner。
    #   在途隧道计数在启动隧道线程前加一（_serve 的 finally 或启动失败时减一），退役判定因此看得到尚未开始服务的隧道。
    # 函数用途: 为新连接分配并发槽并启动隧道线程。
    def _dispatch(self, listener: _Listener, conn: socket.socket) -> None:
        try:
            conn.settimeout(None)
        except OSError as exc:
            _shutdown_close(conn)
            _LOGGER.warning("egress_connection_setup_failed route=%s errno=%s", listener.route.key, exc.errno)
            return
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
        except (RuntimeError, OSError) as exc:
            with self._lock:
                listener.tunnels -= 1
            listener.slots.release()
            self._slots.release()
            _LOGGER.warning("egress_worker_start_failed route=%s error=%s", listener.route.key, type(exc).__name__)
            self._busy(conn)

    # 函数用途: 回 503 繁忙并关闭连接。
    def _busy(self, conn: socket.socket) -> None:
        with self._lock:
            self._counters["busy_total"] += 1
        _send_reply(conn, 503, "my-agent egress busy: EGRESS_BROKER_BUSY",
                    "出站代理并发隧道已满 [EGRESS_BROKER_BUSY]；请稍后重试或减少并发连接。")
        _linger_close(conn)

    def _serve(self, listener: _Listener, conn: socket.socket) -> None:
        try:
            with self._lock:
                if self._closed:
                    return
                self._active.add(conn)
            reader = _MessageReader(conn)
            idle_keepalive = False
            while self._serve_request(listener, conn, reader, idle_keepalive=idle_keepalive):
                idle_keepalive = True
        finally:
            with self._lock:
                self._counters["tunnels_total"] += 1
                self._active.discard(conn)
                listener.tunnels -= 1
            _shutdown_close(conn)
            listener.slots.release()
            self._slots.release()

    def _serve_request(self, listener: _Listener, conn: socket.socket, reader: _MessageReader,
                       *, idle_keepalive: bool) -> bool:
        """完成一条消息或隧道，只有响应边界已确认时才允许客户端继续。"""
        started = time.monotonic()
        audit: dict[str, object] = {"event": "egress_tunnel", "route": listener.route.key,
                                    "owner_id": listener.route.owner_id, "mode": listener.policy.mode}
        upstream: socket.socket | None = None
        try:
            conn.settimeout(_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS)
            try:
                if not reader.ready():
                    return False
            except TimeoutError:
                if idle_keepalive:
                    return False
                raise
            if not idle_keepalive and reader.buffer[0] == _Socks5.VERSION:
                upstream = self._serve_socks5(listener, conn, reader, audit)
                return False
            request = _read_request(reader)
            audit["method"] = request.method
            if listener.route.kind == "tcp" and not _token_matches(request.header("Proxy-Authorization"),
                                                                   listener.route.token):
                raise _ProxyError(407, "EGRESS_PROXY_AUTH_REQUIRED",
                                  "出站代理需要本沙箱注入的代理凭据 [EGRESS_PROXY_AUTH_REQUIRED]；请使用环境变量 "
                                  "HTTP_PROXY/HTTPS_PROXY 中的完整代理地址，不要改写或去掉其中的用户名和令牌。")
            decision = self._decide(listener, request.host, request.port)
            self._persist_decision(listener, decision)
            audit.update(decision.evidence())
            if not decision.allowed:
                with self._lock:
                    self._counters["denied_total"] += 1
                audit["decision"] = "deny"
                _send_reply(conn, 403, decision.reason_phrase(), decision.message(),
                            extra=(("X-My-Agent-Egress", decision.code),))
                _linger_close(conn)
                return False
            framing = None if request.method == "CONNECT" else _request_framing(request)
            upstream = self._connect(decision)
            with self._lock:
                if self._closed:
                    audit.update(decision="error", code="EGRESS_BROKER_CLOSED")
                    return False
                self._active.add(upstream)
                self._counters["allowed_total"] += 1
            audit["decision"] = "allow"
            if framing is not None:
                # 已通过首部和建连阶段，正文传输不沿用其超时。
                conn.settimeout(None)
                upstream.settimeout(None)
                sent, received, keep_client = _forward_http(request, reader, upstream, framing)
                audit.update(bytes_up=sent, bytes_down=received)
                return keep_client
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            buffered = reader.take_buffered()
            if buffered:
                upstream.sendall(buffered)
            conn.settimeout(None)
            upstream.settimeout(None)
            sent, received = _splice(conn, upstream)
            audit.update(bytes_up=sent + len(buffered), bytes_down=received)
        except _ProxyError as exc:
            with self._lock:
                if self._closed:
                    # 主动关闭也会让上游读到 EOF，沿已有的关闭状态记账。
                    audit.update(decision="error", code="EGRESS_BROKER_CLOSED")
                    return False
                self._counters["errors_total" if exc.status != 403 else "denied_total"] += 1
            audit.update(decision="error", code=exc.code)
            _send_reply(conn, exc.status, f"my-agent egress error: {exc.code}", exc.message,
                        extra=(("X-My-Agent-Egress", exc.code),)
                        + ((("Proxy-Authenticate", 'Basic realm="my-agent-egress"'),) if exc.status == 407 else ()))
            _linger_close(conn)
        except (OSError, ValueError) as exc:
            with self._lock:
                self._counters["errors_total"] += 1
            audit.update(decision=audit.get("decision") or "error", code="EGRESS_TUNNEL_IO_ERROR",
                         error=type(exc).__name__)
        finally:
            if upstream is not None:
                with self._lock:
                    self._active.discard(upstream)
                _shutdown_close(upstream)
            if "code" in audit or "method" in audit:
                audit["duration_ms"] = int((time.monotonic() - started) * 1000)
                _LOGGER.info("egress_tunnel %s", json.dumps(audit, ensure_ascii=False, sort_keys=True, default=str))
        return False

    def _serve_socks5(self, listener: _Listener, conn: socket.socket, reader: _MessageReader,
                      audit: dict[str, object]) -> socket.socket | None:
        """处理 RFC 1928 / RFC 1929 SOCKS5 出站握手、鉴权、策略裁决与双向转发。"""
        audit["method"] = "SOCKS5"
        audit["protocol"] = "socks5"
        upstream: socket.socket | None = None
        try:
            with self._lock:
                self._counters["socks5_tunnels_total"] += 1
            self._socks5_handshake(listener, conn, reader)
            host, port = self._socks5_read_request(reader)
            decision = self._decide(listener, host, port, block_loopback=True)
            self._persist_decision(listener, decision, protocol="socks5")
            audit.update(decision.evidence())
            if not decision.allowed:
                with self._lock:
                    self._counters["denied_total"] += 1
                audit["decision"] = "deny"
                rep = _Socks5.REP_HOST_UNREACHABLE if decision.code == "EGRESS_DNS_FAILED" else _Socks5.REP_NOT_ALLOWED
                _send_socks5_reply(conn, rep)
                _linger_close(conn)
                return None
            try:
                upstream = self._connect(decision)
            except _ProxyError as exc:
                with self._lock:
                    self._counters["errors_total"] += 1
                audit.update(decision="error", code=exc.error_code if hasattr(exc, "error_code") else exc.code)
                _send_socks5_reply(conn, _socks5_connect_rep(exc))
                _linger_close(conn)
                return None
            with self._lock:
                if self._closed:
                    audit.update(decision="error", code="EGRESS_BROKER_CLOSED")
                    return upstream
                self._active.add(upstream)
                self._counters["allowed_total"] += 1
            audit["decision"] = "allow"
            conn.settimeout(_EGRESS_REPLY_TIMEOUT_SECONDS)
            conn.sendall(_socks5_reply_packet(_Socks5.REP_SUCCEEDED, upstream))
            buffered = reader.take_buffered()
            if buffered:
                upstream.sendall(buffered)
            conn.settimeout(None)
            upstream.settimeout(None)
            sent, received = _splice(conn, upstream)
            audit.update(bytes_up=sent + len(buffered), bytes_down=received)
            return upstream
        except _Socks5Error as exc:
            with self._lock:
                self._counters["denied_total" if exc.is_denial else "errors_total"] += 1
            audit.update(decision="deny" if exc.is_denial else "error", code=exc.code)
            if exc.rep is not None:
                _send_socks5_reply(conn, exc.rep)
            _linger_close(conn)
            return upstream
        except _ProxyError as exc:
            with self._lock:
                self._counters["errors_total"] += 1
            audit.update(decision="error", code=exc.code)
            _send_socks5_reply(conn, _Socks5.REP_GENERAL_FAILURE)
            _linger_close(conn)
            return upstream
        except (OSError, ValueError) as exc:
            with self._lock:
                self._counters["errors_total"] += 1
            audit.update(decision=audit.get("decision") or "error", code="EGRESS_TUNNEL_IO_ERROR",
                         error=type(exc).__name__)
            return upstream

    def _socks5_handshake(self, listener: _Listener, conn: socket.socket, reader: _MessageReader) -> None:
        header = reader.read_exact(2)
        ver, nmethods = header[0], header[1]
        if ver != _Socks5.VERSION or nmethods < 1:
            _send_socks5_bytes(conn, bytes((_Socks5.VERSION, _Socks5.AUTH_NO_ACCEPTABLE)))
            raise _Socks5Error(None, "EGRESS_REQUEST_INVALID")
        methods = reader.read_exact(nmethods)
        require_auth = bool(listener.route.token) or listener.route.kind == "tcp"
        if require_auth:
            if _Socks5.AUTH_USERPASS not in methods:
                _send_socks5_bytes(conn, bytes((_Socks5.VERSION, _Socks5.AUTH_NO_ACCEPTABLE)))
                raise _Socks5Error(None, "EGRESS_PROXY_AUTH_REQUIRED")
            conn.settimeout(_EGRESS_REPLY_TIMEOUT_SECONDS)
            conn.sendall(bytes((_Socks5.VERSION, _Socks5.AUTH_USERPASS)))
            conn.settimeout(_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS)
            auth_head = reader.read_exact(2)
            auth_ver, ulen = auth_head[0], auth_head[1]
            if auth_ver != _Socks5.USERPASS_VERSION:
                _send_socks5_bytes(conn, bytes((_Socks5.USERPASS_VERSION, _Socks5.USERPASS_FAILURE)))
                raise _Socks5Error(None, "EGRESS_PROXY_AUTH_REQUIRED")
            _uname = reader.read_exact(ulen)
            plen = reader.read_exact(1)[0]
            passwd = reader.read_exact(plen)
            if not listener.route.token or not hmac.compare_digest(passwd, listener.route.token.encode("utf-8")):
                _send_socks5_bytes(conn, bytes((_Socks5.USERPASS_VERSION, _Socks5.USERPASS_FAILURE)))
                raise _Socks5Error(None, "EGRESS_PROXY_AUTH_REQUIRED")
            conn.settimeout(_EGRESS_REPLY_TIMEOUT_SECONDS)
            conn.sendall(bytes((_Socks5.USERPASS_VERSION, _Socks5.USERPASS_SUCCESS)))
            conn.settimeout(_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS)
            return
        if _Socks5.AUTH_NONE not in methods:
            _send_socks5_bytes(conn, bytes((_Socks5.VERSION, _Socks5.AUTH_NO_ACCEPTABLE)))
            raise _Socks5Error(None, "EGRESS_PROXY_AUTH_REQUIRED")
        conn.settimeout(_EGRESS_REPLY_TIMEOUT_SECONDS)
        conn.sendall(bytes((_Socks5.VERSION, _Socks5.AUTH_NONE)))
        conn.settimeout(_EGRESS_REQUEST_HEADER_TIMEOUT_SECONDS)

    def _socks5_read_request(self, reader: _MessageReader) -> tuple[str, int]:
        ver, cmd, rsv, atyp = reader.read_exact(4)
        if ver != _Socks5.VERSION or rsv != 0x00:
            raise _Socks5Error(_Socks5.REP_GENERAL_FAILURE, "EGRESS_REQUEST_INVALID")
        if atyp == _Socks5.ATYP_IPV4:
            host = socket.inet_ntop(socket.AF_INET, reader.read_exact(4))
        elif atyp == _Socks5.ATYP_IPV6:
            host = socket.inet_ntop(socket.AF_INET6, reader.read_exact(16))
        elif atyp == _Socks5.ATYP_DOMAIN:
            dlen = reader.read_exact(1)[0]
            if dlen < 1:
                raise _Socks5Error(_Socks5.REP_GENERAL_FAILURE, "EGRESS_DESTINATION_INVALID")
            raw_host = reader.read_exact(dlen)
            try:
                host = raw_host.decode("ascii")
            except UnicodeDecodeError as exc:
                raise _Socks5Error(_Socks5.REP_ADDRESS_NOT_SUPPORTED, "EGRESS_DESTINATION_INVALID") from exc
        else:
            raise _Socks5Error(_Socks5.REP_ADDRESS_NOT_SUPPORTED, "EGRESS_REQUEST_INVALID")
        port = int.from_bytes(reader.read_exact(2), "big")
        if cmd != _Socks5.CMD_CONNECT:
            raise _Socks5Error(_Socks5.REP_COMMAND_NOT_SUPPORTED, "EGRESS_REQUEST_INVALID")
        if not 1 <= port <= 65535:
            raise _Socks5Error(_Socks5.REP_NOT_ALLOWED, "EGRESS_DESTINATION_INVALID", is_denial=True)
        return host, port

    def _persist_decision(self, listener: _Listener, decision: EgressDecision, *, protocol: str = "") -> None:
        if listener.host_root is None:
            return
        from .egress_audit import EgressAuditStore, EgressAuditUnavailable

        try:
            EgressAuditStore(listener.host_root).append_broker_decision(
                owner_id=listener.route.owner_id, decision="allow" if decision.allowed else "deny",
                code=decision.code, policy_mode=decision.mode, host=decision.host, port=decision.port,
                protocol=protocol,
            )
        except (EgressAuditUnavailable, ValueError) as exc:
            with self._lock:
                self._counters["audit_write_failures_total"] += 1
                failures = self._counters["audit_write_failures_total"]
            # 缺口累计在状态里，按倍数报诊断，避免故障期间每个连接都反复写日志。
            if failures & (failures - 1) == 0:
                _LOGGER.warning("egress_audit_gap error_code=EGRESS_AUDIT_UNAVAILABLE error_type=%s failures_total=%d",
                                type(exc.__cause__ or exc).__name__, failures)

    # 函数用途: 每次裁决重读原 owner 当前网络，以启动时策略为上界。
    def _decide(self, listener: _Listener, host: str, port: int, *, block_loopback: bool = False) -> EgressDecision:
        policy = listener.policy
        loopback_grants: tuple[str, ...] | None = None
        if listener.host_root is not None:
            from ..user_space.owner_policy import read_owner_network_authority

            live, code = read_owner_network_authority(listener.host_root, listener.route.owner_id)
            if live is None:
                return EgressDecision(False, code, host, port, policy.mode)
            policy = cap_network_egress(live, policy)
            # 纯 open 也走永久基线。按启动时策略决定，后续重读不能放宽本代边界。回环与 public_only 同一口径：宿主
            #   allowed_private_hosts 显式授权的才放行；调用方已要求一律拒绝回环（SOCKS5 通道）时不带授权。
            if listener.route.owner_id != "local/main" and listener.policy.mode == "open":
                loopback_grants = None if block_loopback else listener.grants
                block_loopback = True
        ports, state = self._gateway_endpoint()
        return egress_decision(host, port, policy, resolver=self._resolver,
                               allowed_private_hosts=listener.grants, gateway_ports=ports,
                               gateway_port_state=state, local_address_probe=self._probe,
                               block_loopback=block_loopback, loopback_grants=loopback_grants)

    # LLM: 只连判定给出的固定 IP；串联上游时向上游 CONNECT 固定 IP，不把主机名交给上游再解析。
    # 函数用途: 建立到目标（或经上游代理到目标）的 TCP 连接。
    def _connect(self, decision: EgressDecision) -> socket.socket:
        try:
            # 路由由租约管理，不能沿用创建监听线程时恰好绑定的工具取消令牌。
            with bind_cancellation_token(None):
                return connect_pinned(decision.host, decision.pinned_ip, decision.port,
                                      timeout=self._connect_timeout, upstream=self._upstream)
        except EgressConnectError as exc:
            raise _ProxyError(exc.status, exc.error_code, str(exc)) from exc


def connect_pinned(host: str, pinned_ip: str, port: int, *, timeout: float,
                   upstream: UpstreamProxy | None | object = FROM_ENVIRONMENT,
                   environ: Mapping[str, str] | None = None) -> socket.socket:
    """连接本次裁决的地址，只将原始主机名用于 NO_PROXY，成功后由调用方关闭 socket。"""
    source = os.environ if environ is None else environ
    try:
        if upstream is FROM_ENVIRONMENT:
            upstream = upstream_proxy_from_environment(source)
        if upstream is not None and not isinstance(upstream, UpstreamProxy):
            raise ValueError("invalid upstream proxy")
    except ValueError as exc:
        raise EgressConnectError(502, "EGRESS_UPSTREAM_PROXY_UNAVAILABLE",
                                 "宿主上游 HTTP 代理配置无效 [EGRESS_UPSTREAM_PROXY_UNAVAILABLE]；"
                                 "请核对代理地址和端口。") from exc
    target = (pinned_ip, port)
    if upstream is not None and not urllib.request.proxy_bypass_environment(
            host, {"no": source.get("no_proxy") or source.get("NO_PROXY") or ""}):
        return _upstream_tunnel(upstream, target, timeout)
    try:
        return socket.create_connection(target, timeout=timeout)
    except OSError as exc:
        destination = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        raise EgressConnectError(502, "EGRESS_UPSTREAM_CONNECT_FAILED",
                                 f"出站代理已放行 {destination}，但连接固定地址 {pinned_ip} 失败"
                                 f"（{type(exc).__name__}）[EGRESS_UPSTREAM_CONNECT_FAILED]；"
                                 "请核对目标服务是否已启动且可达。") from exc


# 函数用途: 判断文本是否含控制字符（0x00-0x1F 与 0x7F；allow_tab 时放行 HTAB）。
def _has_control_char(text: str, *, allow_tab: bool) -> bool:
    return any((ord(char) < 0x20 and not (allow_tab and char == "\t")) or ord(char) == 0x7F for char in text)


class _MessageReader:
    """仅保留有限预读，下一条消息和 CONNECT 的原始字节由连接所有者取用。"""

    def __init__(self, sock: socket.socket, *, receive: Callable[[int], bytes] | None = None,
                 buffer: bytearray | None = None):
        self.sock = sock
        self._receive = sock.recv if receive is None else receive
        self.buffer = bytearray() if buffer is None else buffer

    def ready(self) -> bool:
        if not self.buffer:
            self.buffer.extend(self._receive(4096))
        return bool(self.buffer)

    def take_buffered(self) -> bytes:
        buffered = bytes(self.buffer)
        self.buffer.clear()
        return buffered

    def read(self, limit: int) -> bytes:
        if not self.buffer:
            return self._receive(limit)
        data = bytes(self.buffer[:limit])
        del self.buffer[:limit]
        return data

    def read_exact(self, count: int) -> bytes:
        while len(self.buffer) < count:
            chunk = self._receive(max(4096, count - len(self.buffer)))
            if not chunk:
                raise _ProxyError(400, "EGRESS_REQUEST_INCOMPLETE",
                                  "代理消息未收完整 [EGRESS_REQUEST_INCOMPLETE]；请检查长度并完整发送。")
            self.buffer.extend(chunk)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def until(self, delimiter: bytes, limit: int) -> bytes:
        start = 0
        while True:
            end = self.buffer.find(delimiter, start)
            if end >= 0 and end + len(delimiter) <= limit:
                data = bytes(self.buffer[:end])
                del self.buffer[:end + len(delimiter)]
                return data
            if len(self.buffer) >= limit:
                raise _ProxyError(400, "EGRESS_REQUEST_TOO_LARGE",
                                  "代理消息头或分块元数据过大 [EGRESS_REQUEST_TOO_LARGE]；请缩短后重发。")
            start = max(0, len(self.buffer) - len(delimiter) + 1)
            data = self._receive(4096)
            if not data:
                raise _ProxyError(400, "EGRESS_REQUEST_INCOMPLETE",
                                  "代理消息未收完整 [EGRESS_REQUEST_INCOMPLETE]；请检查长度并完整发送。")
            self.buffer.extend(data)


def _parse_headers(lines: list[str]) -> list[tuple[str, str]]:
    headers = []
    for line in lines:
        name, separator, value = line.partition(":")
        if (not separator or not name or not _HEADER_TOKEN_CHARS.issuperset(name)
                or _has_control_char(value, allow_tab=True)):
            raise _ProxyError(400, "EGRESS_REQUEST_INVALID",
                              "代理消息头不合法 [EGRESS_REQUEST_INVALID]；请使用标准 HTTP 字段。")
        headers.append((name, value.strip(" \t")))
    return headers


def _read_request(conn: socket.socket | _MessageReader) -> _ProxyRequest:
    reader = conn if isinstance(conn, _MessageReader) else _MessageReader(conn)
    head = reader.until(b"\r\n\r\n", _EGRESS_REQUEST_HEADER_MAX_BYTES)
    lines = head.decode("latin-1").split("\r\n")
    try:
        if _has_control_char(lines[0], allow_tab=False):
            raise ValueError("control character in request line")
        method, target, version = lines[0].split(" ")
    except ValueError as exc:
        raise _ProxyError(400, "EGRESS_REQUEST_INVALID", "代理请求行不合法 [EGRESS_REQUEST_INVALID]。") from exc
    if not method.isascii() or not method.isalpha() or not method.isupper() or version not in ("HTTP/1.0", "HTTP/1.1"):
        raise _ProxyError(400, "EGRESS_REQUEST_INVALID", "代理请求行不合法 [EGRESS_REQUEST_INVALID]。")
    leftover = reader.take_buffered() if reader is not conn else b""
    request = _ProxyRequest(method, target, version, _parse_headers(lines[1:]), leftover)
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


def _connection_options(headers: list[tuple[str, str]]) -> set[str]:
    return {item.strip(" \t").lower() for name, value in headers if name.lower() == "connection"
            for item in value.split(",") if item.strip(" \t")}


@dataclass(frozen=True)
class _MessageFraming:
    length: int | None = None
    chunked: bool = False

    def fields(self) -> list[str]:
        if self.chunked:
            return ["Transfer-Encoding: chunked"]
        return [] if self.length is None else [f"Content-Length: {self.length}"]


def _invalid_framing(detail: str) -> _ProxyError:
    return _ProxyError(400, "EGRESS_REQUEST_INVALID",
                       f"{detail} [EGRESS_REQUEST_INVALID]；请使用一种合法的 HTTP 消息分帧方式。")


def _message_framing(headers: list[tuple[str, str]], version: str) -> _MessageFraming:
    lengths = [value for name, value in headers if name.lower() == "content-length"]
    encodings = [value for name, value in headers if name.lower() == "transfer-encoding"]
    if encodings:
        if lengths or [value.lower() for value in encodings] != ["chunked"] or version != "HTTP/1.1":
            raise _invalid_framing("Transfer-Encoding 与 Content-Length 冲突，或传输编码不受支持")
        return _MessageFraming(chunked=True)
    if lengths:
        value = lengths[0]
        if len(lengths) != 1 or len(value) > 19 or not value.isascii() or not value.isdecimal():
            raise _invalid_framing("Content-Length 重复或无效")
        return _MessageFraming(length=int(value))
    return _MessageFraming()


def _request_framing(request: _ProxyRequest) -> _MessageFraming:
    framing = _message_framing(request.headers, request.version)
    expects = [value.lower() for name, value in request.headers if name.lower() == "expect"]
    if expects and (expects != ["100-continue"] or request.version != "HTTP/1.1"):
        raise _invalid_framing("Expect 请求头不受支持")
    return framing


def _end_to_end_fields(headers: list[tuple[str, str]], *, exclude: set[str]) -> list[str]:
    removed = _HOP_BY_HOP | _connection_options(headers) | exclude
    return [f"{name}: {value}" for name, value in headers if name.lower() not in removed]


def _encode_head(lines: list[str]) -> bytes:
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _origin_form_head(request: _ProxyRequest, *, framing: _MessageFraming | None = None) -> bytes:
    # 绝对形式请求的 Host 由已裁决的目标 authority 生成。
    host = f"[{request.host}]" if ":" in request.host else request.host
    lines = [f"{request.method} {request.origin} {request.version}",
             f"Host: {host}" if request.port == 80 else f"Host: {host}:{request.port}"]
    lines.extend(_end_to_end_fields(request.headers, exclude={"host", "content-length"}))
    lines.extend((framing if framing is not None else _request_framing(request)).fields())
    lines.append("Connection: close")
    return _encode_head(lines)


def _copy_length(reader: _MessageReader, send: Callable[[bytes], None], length: int) -> int:
    remaining = length
    while remaining:
        data = reader.read(min(_EGRESS_SPLICE_CHUNK_BYTES, remaining))
        if not data:
            raise _invalid_framing("消息正文短于声明的长度")
        send(data)
        remaining -= len(data)
    return length


def _copy_chunked(reader: _MessageReader, send: Callable[[bytes], None], headers: list[tuple[str, str]]) -> int:
    sent = 0
    while True:
        line = reader.until(b"\r\n", _EGRESS_REQUEST_HEADER_MAX_BYTES)
        size_text = line.partition(b";")[0]
        if (not size_text or len(size_text) > 16
                or any(char not in b"0123456789abcdefABCDEF" for char in size_text)):
            raise _invalid_framing("分块长度无效")
        size = int(size_text, 16)
        if size == 0:
            break
        prefix = f"{size:x}\r\n".encode("ascii")
        send(prefix)
        sent += len(prefix) + _copy_length(reader, send, size)
        if reader.until(b"\r\n", 2):
            raise _invalid_framing("分块正文缺少结束标记")
        send(b"\r\n")
        sent += 2

    trailers = []
    remaining = _EGRESS_REQUEST_HEADER_MAX_BYTES
    while True:
        line = reader.until(b"\r\n", remaining)
        if not line:
            break
        remaining -= len(line) + 2
        trailers.append(line.decode("latin-1"))
    removed = {"host", "content-length", "expect", "authorization", "cookie", "set-cookie",
               "content-type", "content-encoding", "content-range"} | _connection_options(headers)
    ending = _encode_head(["0", *_end_to_end_fields(_parse_headers(trailers), exclude=removed)])
    send(ending)
    return sent + len(ending)


def _copy_body(reader: _MessageReader, send: Callable[[bytes], None], framing: _MessageFraming,
               headers: list[tuple[str, str]]) -> int:
    if framing.chunked:
        return _copy_chunked(reader, send, headers)
    return _copy_length(reader, send, framing.length or 0)


@dataclass(frozen=True)
class _ResponseHead:
    status_line: str
    version: str
    status: int
    headers: list[tuple[str, str]]
    framing: _MessageFraming


def _read_response_head(reader: _MessageReader) -> _ResponseHead:
    try:
        raw = reader.until(b"\r\n\r\n", _EGRESS_REQUEST_HEADER_MAX_BYTES)
        status_line, *fields = raw.decode("latin-1").split("\r\n")
        version, _, status_text = status_line.partition(" ")
        code = status_text.split(" ", 1)[0]
        if (version not in ("HTTP/1.0", "HTTP/1.1") or _has_control_char(status_text, allow_tab=False)
                or len(code) != 3 or not code.isascii() or not code.isdecimal()):
            raise _invalid_framing("目标响应状态行无效")
        status = int(code)
        if status == 101 or status < 100:
            raise _invalid_framing("目标响应要求切换协议或状态码无效")
        headers = _parse_headers(fields)
        return _ResponseHead(status_line, version, status, headers, _message_framing(headers, version))
    except (_ProxyError, OSError) as exc:
        raise _ProxyError(502, "EGRESS_UPSTREAM_CONNECT_FAILED",
                          "目标未返回有效 HTTP 响应头 [EGRESS_UPSTREAM_CONNECT_FAILED]；请核对目标 HTTP 服务。") from exc


def _forward_informational(response: _ResponseHead, client: socket.socket) -> None:
    fields = _end_to_end_fields(response.headers, exclude={"content-length"})
    client.sendall(_encode_head([response.status_line, *fields]))


class _EarlyResponse(Exception):
    def __init__(self, response: _ResponseHead):
        super().__init__(response.status)
        self.response = response


class _HttpUpload:
    """在等待上传正文或写槽时同时监听源站响应，不为单条连接增加线程。"""

    def __init__(self, selector: selectors.BaseSelector, client: socket.socket, response_reader: _MessageReader):
        self.selector = selector
        self.client = client
        self.response_reader = response_reader
        self.upstream = response_reader.sock
        self.bytes_up = 0
        selector.register(self.upstream, selectors.EVENT_READ)

    def _wait(self, destination: socket.socket, event: int) -> None:
        while True:
            events = [] if self.response_reader.buffer else self.selector.select(self.client.gettimeout())
            upstream_events = next((mask for key, mask in events if key.fileobj is self.upstream), 0)
            if self.response_reader.buffer or upstream_events & selectors.EVENT_READ:
                response = _read_response_head(self.response_reader)
                if response.status >= 200:
                    raise _EarlyResponse(response)
                _forward_informational(response, self.client)
                continue
            if not events:
                raise TimeoutError("HTTP upload made no progress")
            if any(key.fileobj is destination and mask & event for key, mask in events):
                return

    def receive(self, limit: int) -> bytes:
        self.selector.register(self.client, selectors.EVENT_READ)
        try:
            self._wait(self.client, selectors.EVENT_READ)
            return self.client.recv(limit)
        finally:
            self.selector.unregister(self.client)

    def send(self, data: bytes) -> None:
        pending = memoryview(data)
        self.selector.modify(self.upstream, selectors.EVENT_READ | selectors.EVENT_WRITE)
        try:
            while pending:
                self._wait(self.upstream, selectors.EVENT_WRITE)
                written = self.upstream.send(pending)
                if not written:
                    raise OSError("upstream closed while receiving HTTP upload")
                self.bytes_up += written
                pending = pending[written:]
        finally:
            self.selector.modify(self.upstream, selectors.EVENT_READ)


def _forward_http(request: _ProxyRequest, reader: _MessageReader, upstream: socket.socket,
                  framing: _MessageFraming) -> tuple[int, int, bool]:
    upstream.sendall(_origin_form_head(request, framing=framing))
    response_reader = _MessageReader(upstream)
    early = None
    sent = 0
    if framing.chunked or framing.length:
        with selectors.DefaultSelector() as selector:
            upload = _HttpUpload(selector, reader.sock, response_reader)
            upload_reader = _MessageReader(reader.sock, receive=upload.receive, buffer=reader.buffer)
            try:
                _copy_body(upload_reader, upload.send, framing, request.headers)
            except _EarlyResponse as exc:
                early = exc.response
            sent = upload.bytes_up
    received, keep_client = _forward_http_response(request, response_reader, reader.sock, early=early)
    if early is not None:
        # 请求正文尚未消费完，结束客户端连接并短暂排空，避免丢掉已发出的最终响应。
        _linger_close(reader.sock)
    return sent, received, keep_client


def _forward_http_response(request: _ProxyRequest, reader: _MessageReader, client: socket.socket,
                           *, early: _ResponseHead | None = None) -> tuple[int, bool]:
    response = early
    while response is None:
        head = _read_response_head(reader)
        if head.status >= 200:
            response = head
        else:
            _forward_informational(head, client)
    status_line, version, status = response.status_line, response.version, response.status
    headers, framing = response.headers, response.framing
    no_body = request.method == "HEAD" or status in (204, 304)
    close_delimited = not no_body and framing.length is None and not framing.chunked
    keep_client = (early is None and request.version == "HTTP/1.1" and version == "HTTP/1.1" and not close_delimited
                   and "close" not in _connection_options(request.headers))
    lines = [status_line, *_end_to_end_fields(headers, exclude={"content-length"})]
    if status != 204:
        lines.extend(framing.fields())
    if not keep_client:
        lines.append("Connection: close")
    head = _encode_head(lines)
    client.sendall(head)
    received = len(head)
    if close_delimited:
        while data := reader.read(_EGRESS_SPLICE_CHUNK_BYTES):
            client.sendall(data)
            received += len(data)
    elif not no_body:
        try:
            received += _copy_body(reader, client.sendall, framing, headers)
        except _ProxyError as exc:
            # 最终响应头已发出，不能在正文后附加另一个响应。
            raise OSError("upstream HTTP body incomplete or invalid") from exc
    return received, keep_client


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
    deadline = time.monotonic() + timeout

    def remaining_time() -> float:
        raise_if_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("upstream CONNECT deadline reached")
        return remaining

    try:
        sock = socket.create_connection((upstream.host, upstream.port), timeout=remaining_time())
    except OSError as exc:
        raise_if_cancelled()
        raise EgressConnectError(502, "EGRESS_UPSTREAM_PROXY_UNAVAILABLE",
                                 f"宿主上游代理 {upstream.host}:{upstream.port} 无法连接 "
                                 "[EGRESS_UPSTREAM_PROXY_UNAVAILABLE]。") from exc

    ownership = threading.Lock()
    handed_off = False

    def abort() -> None:
        with ownership:
            if not handed_off:
                # 唤醒正在读写的线程，关闭描述符由该线程自己执行。
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    try:
        with register_cancellation_callback(abort):
            auth = f"Proxy-Authorization: {upstream.authorization}\r\n" if upstream.authorization else ""
            sock.settimeout(remaining_time())
            sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n{auth}\r\n".encode("latin-1"))
            response = bytearray()
            delimiter = b"\r\n\r\n"
            while True:
                remaining = _EGRESS_REQUEST_HEADER_MAX_BYTES - len(response)
                if not remaining:
                    raise OSError("upstream proxy response header too large")
                # CONNECT 响应之后可能已有隧道字节，窥读后只取响应头。
                sock.settimeout(remaining_time())
                peeked = sock.recv(min(4096, remaining), socket.MSG_PEEK)
                if not peeked:
                    raise OSError("upstream proxy closed")
                overlap = bytes(response[-3:])
                end = (overlap + peeked).find(delimiter)
                take = len(peeked) if end < 0 else end + len(delimiter) - len(overlap)
                sock.settimeout(remaining_time())
                response.extend(sock.recv(take))
                if response.endswith(delimiter):
                    break
            remaining_time()
            status_line = bytes(response).split(b"\r\n", 1)[0].decode("latin-1")
            if status_line.split(" ")[1:2] != ["200"]:
                raise EgressConnectError(502, "EGRESS_UPSTREAM_PROXY_REFUSED",
                                         f"宿主上游代理拒绝连接 {authority}：{status_line[:120]} "
                                         "[EGRESS_UPSTREAM_PROXY_REFUSED]。")
        # 已取到回调副本的取消线程也不能再关闭已交付的 socket。
        with ownership:
            remaining_time()
            sock.settimeout(timeout)
            handed_off = True
        return sock
    except EgressConnectError:
        raise_if_cancelled()
        raise
    except OSError as exc:
        raise_if_cancelled()
        raise EgressConnectError(502, "EGRESS_UPSTREAM_PROXY_UNAVAILABLE",
                                 f"宿主上游代理 {upstream.host}:{upstream.port} 隧道失败 "
                                 f"（{type(exc).__name__}）[EGRESS_UPSTREAM_PROXY_UNAVAILABLE]。") from exc
    finally:
        if not handed_off:
            _shutdown_close(sock)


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


def _send_socks5_bytes(conn: socket.socket, payload: bytes) -> None:
    try:
        conn.settimeout(_EGRESS_REPLY_TIMEOUT_SECONDS)
        conn.sendall(payload)
    except OSError:
        pass


def _send_socks5_reply(conn: socket.socket, rep: int) -> None:
    _send_socks5_bytes(conn, _socks5_reply_packet(rep))


def _socks5_reply_packet(rep: int, bound_sock: socket.socket | None = None) -> bytes:
    header = bytes((_Socks5.VERSION, rep & 0xFF, 0x00))
    if bound_sock is not None and rep == _Socks5.REP_SUCCEEDED:
        try:
            sockname = bound_sock.getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                raw_addr, port = str(sockname[0]).split("%", 1)[0], int(sockname[1])
                if 0 <= port <= 65535:
                    if bound_sock.family == socket.AF_INET:
                        return header + bytes((_Socks5.ATYP_IPV4,)) + socket.inet_pton(
                            socket.AF_INET, raw_addr) + struct.pack("!H", port)
                    if bound_sock.family == socket.AF_INET6:
                        return header + bytes((_Socks5.ATYP_IPV6,)) + socket.inet_pton(
                            socket.AF_INET6, raw_addr) + struct.pack("!H", port)
        except OSError:
            pass
    return header + bytes((_Socks5.ATYP_IPV4, 0, 0, 0, 0, 0, 0))


def _socks5_connect_rep(exc: BaseException) -> int:
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, ConnectionRefusedError):
            return _Socks5.REP_CONNECTION_REFUSED
        if isinstance(current, TimeoutError):
            return _Socks5.REP_TTL_EXPIRED
        if isinstance(current, OSError) and current.errno is not None:
            if current.errno == errno.ENETUNREACH:
                return _Socks5.REP_NETWORK_UNREACHABLE
            if current.errno == errno.EHOSTUNREACH:
                return _Socks5.REP_HOST_UNREACHABLE
            if current.errno == errno.ECONNREFUSED:
                return _Socks5.REP_CONNECTION_REFUSED
            if current.errno == errno.ETIMEDOUT:
                return _Socks5.REP_TTL_EXPIRED
        current = current.__cause__
    return _Socks5.REP_GENERAL_FAILURE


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


def _shutdown_socket(sock: socket.socket) -> None:
    """唤醒两端的阻塞 I/O，描述符仍由连接所有者持有。"""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


# 函数用途: 尽力关闭一个 socket（先 shutdown 唤醒对端读）。
def _shutdown_close(sock: socket.socket) -> None:
    _shutdown_socket(sock)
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
def egress_status(*, agent_config: object | None = None) -> dict[str, object]:
    from .netns_egress import netns_status

    broker = _DEFAULT_BROKER
    payload: dict[str, object] = {"broker": "not_started"} if broker is None else {"broker": "running", **broker.snapshot()}
    if broker is not None and broker.closed:
        payload["broker"] = "closed"
    reason = _LAST_UNAVAILABLE["reason"]
    payload["last_unavailable"] = f"unavailable:{reason}" if reason else ""
    payload["netns"] = netns_status(agent_config=agent_config)
    return payload


# LLM: 单一规划入口：网络已关、无记录或策略不收窄时原样返回（argv 逐字节不变）；记录损坏、平台不支持、转发器缺失或
#   代理不可用时 network_access=False 并给 unavailable:<原因>；只有拿到路由或 L2 netns 规划才开网。
# 函数用途: 根据宿主下发的 owner 出站记录为一次沙箱启动做出站规划。
def plan_sandbox_egress(record: object, *, network_access: bool, platform_name: str | None = None,
                        broker: EgressBroker | None = None) -> SandboxEgressPlan:
    if not network_access or record is None:
        return SandboxEgressPlan(network_access)
    policy = NetworkEgressPolicy.from_record(record)
    if policy is None:
        _record_unavailable("EGRESS_POLICY_INVALID")
        return SandboxEgressPlan(False, None, "unavailable:EGRESS_POLICY_INVALID")
    record_map = record if isinstance(record, Mapping) else {}
    layer_requested = (
        record_map.get("egress_enforcement") == "netns"
        or os.environ.get("MY_AGENT_EGRESS_LAYER", "").strip().lower() == "netns"
    )
    owner_id = record_map.get("owner_id")
    ordinary_owner = isinstance(owner_id, str) and bool(owner_id) and owner_id != "local/main"
    if not (policy.restricts or ordinary_owner or record_map.get("egress_enforcement") == "netns"):
        return SandboxEgressPlan(True)
    system = platform_name or platform.system()
    if layer_requested:
        return _plan_l2_netns_sandbox_egress(policy, record_map, system=system, broker=broker)
    kind = {"Darwin": "tcp", "Linux": "uds"}.get(system)
    try:
        if kind is None:
            raise EgressUnavailable("EGRESS_PLATFORM_UNSUPPORTED")
        if kind == "uds":
            egress_forwarder_runtime()
        grants = record_map.get("private_grants") if isinstance(record_map.get("private_grants"), (list, tuple)) else ()
        root = record_map.get("host_root")
        kwargs = {}
        if root is not None:
            if not isinstance(root, str) or not Path(root).is_absolute():
                raise EgressUnavailable("EGRESS_POLICY_INVALID")
            kwargs["host_root"] = Path(root)
        lease = (broker or default_egress_broker()).acquire_route(
            policy, owner_id=str(record_map.get("owner_id") or ""), kind=kind, grants=grants, **kwargs)
    except EgressUnavailable as exc:
        _record_unavailable(exc.reason)
        return SandboxEgressPlan(False, None, f"unavailable:{exc.reason}")
    return SandboxEgressPlan(True, lease.route, policy.mode, lease=lease)


def _bounded_netns_resolver(resolve, timeout_seconds: float):
    deadline = time.monotonic() + timeout_seconds

    def lookup(host):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not _NETNS_RESOLVER_SLOTS.acquire(blocking=False):
            return ()
        try:
            future = _NETNS_RESOLVER_POOL.submit(lambda: tuple(resolve(host)))
        except BaseException:
            _NETNS_RESOLVER_SLOTS.release()
            raise
        future.add_done_callback(lambda done: _NETNS_RESOLVER_SLOTS.release())
        try:
            return future.result(timeout=remaining)
        except FutureTimeoutError:
            future.cancel()
            return ()

    return lookup


def _plan_l2_netns_sandbox_egress(
    policy: NetworkEgressPolicy,
    record_map: Mapping[str, object],
    *,
    system: str,
    broker: EgressBroker | None,
) -> SandboxEgressPlan:
    from .netns_egress import (
        NetnsEgressConfig,
        default_netns_manager,
        plan_netns_egress,
        plan_owner_netns_egress,
        probe_netns_egress_readiness,
    )

    root = record_map.get("host_root")
    if root is not None and (not isinstance(root, str) or not Path(root).is_absolute()):
        _record_unavailable("EGRESS_POLICY_INVALID")
        return SandboxEgressPlan(False, None, "unavailable:EGRESS_POLICY_INVALID")
    try:
        cfg = NetnsEgressConfig.from_environment(configured=record_map.get("netns_config"))
    except ValueError:
        _record_unavailable("NETNS_CONFIG_INVALID")
        return SandboxEgressPlan(False, None, "unavailable:NETNS_CONFIG_INVALID")
    readiness = probe_netns_egress_readiness(platform_name=system, config=cfg)
    if not readiness.ready:
        _record_unavailable(readiness.code)
        return SandboxEgressPlan(False, None, f"unavailable:{readiness.code}")

    owner_id = str(record_map.get("owner_id") or "")
    attempt_id = str(record_map.get("attempt_id") or "")
    raw_ips = record_map.get("resolved_ips_by_host")
    resolved_map = raw_ips if isinstance(raw_ips, Mapping) else None
    active_broker = broker or default_egress_broker()
    ports, _state = active_broker._gateway_endpoint()
    resolver = _bounded_netns_resolver(active_broker._resolver, cfg.command_timeout_seconds)
    grants = record_map.get("private_grants")
    private_grants = tuple(grants) if isinstance(grants, (list, tuple)) else ()
    if root and owner_id:
        netns_plan = plan_owner_netns_egress(
            Path(root),
            owner_id,
            ceiling=policy,
            resolved_ips_by_host=resolved_map,
            resolver=resolver,
            private_grants=private_grants,
            gateway_ports=ports,
            config=cfg,
            attempt_id=attempt_id,
        )
    else:
        netns_plan = plan_netns_egress(
            policy,
            network_enabled=True,
            owner_id=owner_id,
            resolved_ips_by_host=resolved_map,
            resolver=resolver,
            private_grants=private_grants,
            gateway_ports=ports,
            config=cfg,
            host_root=root or "",
            attempt_id=attempt_id,
        )
    if not netns_plan.network_access:
        _record_unavailable(netns_plan.code)
        return SandboxEgressPlan(False, None, f"unavailable:{netns_plan.code}")
    return SandboxEgressPlan(
        True,
        None,
        f"netns:{netns_plan.mode}",
        netns_plan=netns_plan,
        netns_manager=default_netns_manager(),
    )


__all__ = [
    "EgressBroker",
    "EgressConnectError",
    "EgressRoute",
    "EgressUnavailable",
    "FROM_ENVIRONMENT",
    "RouteLease",
    "SandboxEgressPlan",
    "UpstreamProxy",
    "connect_pinned",
    "default_egress_broker",
    "egress_forwarder_runtime",
    "egress_status",
    "plan_sandbox_egress",
    "shutdown_default_egress_broker",
    "upstream_proxy_from_environment",
]
