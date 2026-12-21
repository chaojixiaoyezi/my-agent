# 模块用途: 分片预读明文连接，保留原请求执行来源及有界工作容量。
from __future__ import annotations

import selectors
import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from contextvars import Context, ContextVar
from dataclasses import dataclass
from functools import partial
from heapq import heapify, heappop, heappush
from itertools import count
from weakref import ref

from ..common.capacity_profile import derived_at_least
from ..common.owner_fair_share import ContentionFairShare
from ..concurrency import DurableDaemonThreadPoolExecutor
from ..concurrency.lifo_work_queue import CancellableWorkQueue as _CancellableWorkQueue
from ..observability import health_metrics
from .http_body_readiness import HTTP_READY_PREFIX_BYTES, PrefetchedSocket, complete_request_length
from .http_routes import match_gateway_http_route
from .io import gateway_request_deadline_scope
from .request_event_hub import Gap

lane_queue_ms: ContextVar[int | None] = ContextVar('gateway_http_lane_queue_ms', default=None)
http_enqueued_at: ContextVar[float | None] = ContextVar('gateway_http_enqueued_at', default=None)


@dataclass(frozen=True, slots=True)
class HTTPAdmission:
    enqueued_at: float
    lane: str


# 同一原请求的排队起点与实际工位，只在首次处理器内发布。
http_admission: ContextVar[HTTPAdmission | None] = ContextVar('gateway_http_admission', default=None)
# 当前请求所在车道的排队计数探针；只在车道 worker 执行原处理器期间有值。
_lane_backlog: ContextVar[Callable[[], int] | None] = ContextVar('gateway_http_lane_backlog', default=None)

# 就绪分类时最多窥视的请求首行字节数：只用于选择车道，首行更长时按普通车道处理，不影响请求本身。
HTTP_CONTROL_PEEK_BYTES = 8192
# 控制车道只识别原路由模板，不赋予调用者身份或业务权限。
# 门户认证（/portal-auth/*）同走控制执行池，不排在普通请求、模型推理或会话执行之后；门户令牌仍由处理器核验。
HTTP_CONTROL_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ('GET', '/status'), ('GET', '/metrics'), ('GET', '/control-status/*'),
    ('POST', '/control'), ('POST', '/client/agent-stop'), ('POST', '/client/agent-guidance'),
    ('POST', '/client/agent-permission'), ('POST', '/stop'), ('POST', '/client/turn-stop'),
    ('GET', '/portal-auth/status'), ('POST', '/portal-auth/verify-password'), ('POST', '/portal-auth/introspect'),
})
# 公开只读状态在控制类内另走独立执行池，不排在慢 /control 处理器之后。
HTTP_STATUS_LANE_ROUTES: frozenset[tuple[str, str]] = frozenset({('GET', '/status'), ('GET', '/metrics')})
# 路由本身即停止语义的请求走停止执行池；未认证前绝不读正文，POST /control 一律留在原控制池。
HTTP_STOP_LANE_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ('POST', '/stop'), ('POST', '/client/agent-stop'), ('POST', '/client/turn-stop'),
})
# 宿主回调路由（插件与 MCP 子进程经回环回调网关，含 MCP 身份解析）走独立回调执行池：等待回调的外层命令占满普通池时，
#   回调仍有自己的线程与席位，不与等待它的调用者争同一池；/plugin-host/v2/stream 仍走普通路径。
HTTP_CALLBACK_LANE_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ('POST', '/plugin-host/query'), ('POST', '/plugin-host/v2/call'),
})
# 状态与停止执行池的工作线程数下限（两池按容量画像派生，S5-5）：慢 /control（如手动 /compact）占满控制池时它们仍有独立线程。
HTTP_FAST_LANE_WORKERS_COUNT = 2
# 状态车道（/status、/metrics）一次请求从入车道起到开工前取锁的单调截止秒数（L07）。
HTTP_STATUS_LANE_DEADLINE_SECONDS = 2.0
# 普通请求从入车道计时。停止票据保留原有界队列席位，处理器的取锁预算在出队时开始。
HTTP_REQUEST_DEADLINE_SECONDS = 10.0


# LLM: 计数取自本车道执行器的原队列，可能含已过期待清的票；多算只会让等待方更早让出 worker，不授予任何身份。
# 函数用途: 返回当前请求所在车道仍在排队、尚未开工的请求数；不在车道 worker 内时返回 0。
def http_lane_queued_requests() -> int:
    probe = _lane_backlog.get()
    return probe() if probe is not None else 0


# LLM: 停止车道按容量画像的 C/4 派生（总方案 §2.2，与 S5-5 同一公式，S1-11 只提前停止车道）；现值作为下限，
#   画像未初始化（非 Gateway 进程）时沿用现值。取值记进画像的 constants（/status）。
# 函数用途: 返回停止车道的工作线程数。
def http_stop_lane_workers() -> int:
    return derived_at_least("http_stop_lane_workers", HTTP_FAST_LANE_WORKERS_COUNT)


# LLM: S5-5：状态车道与停止车道同一公式 clamp(C/4, 2, 16)，现值 2 为下限；无画像时沿用现值。
# 函数用途: 返回状态车道（/status、/metrics）的工作线程数。
def http_status_lane_workers() -> int:
    return derived_at_least("http_status_lane_workers", HTTP_FAST_LANE_WORKERS_COUNT)


# LLM: S5-5：读就绪分片取 max(冻结合约的现值 min(8, max(1, 普通worker/32)), clamp(C/4, 1, 16))；
#   原 8 片封顶只约束现值那一项，派生项的上界是 §2.2 的 16。无画像时等于现值。
# 函数用途: 返回读就绪选择器分片数。
def http_ready_shard_count(max_workers: int) -> int:
    return derived_at_least("http_ready_shards", min(8, max(1, max_workers // 32)))


# /status 车道观测的固定顺序（S5-5）；general 与 stream 共用普通执行器。
_STATUS_LANES = ('control', 'status', 'stop', 'callback', 'general', 'stream')


# LLM: S5-5：每次出队只调用一次且不在任何锁内；开工与排队过期都算出队，过期另计 <车道>:expired，
#   所以饱和时 p95/max 能看到排满期限的请求，而不是只看到幸运开工的那部分。
# 函数用途: 把一次出队的排队时长记入车道等待窗口；过期时再记一次过期事件。
def record_lane_dequeue(lane: str, waited_seconds: float, *, expired: bool = False) -> None:
    health_metrics.HTTP_LANE_WAIT.observe(waited_seconds, lane)
    if expired:
        health_metrics.HTTP_LANE_EVENTS.add(f'{lane}:expired')


# LLM: S5-5：/status 每次读一遍，成本 O(车道 × 桶)：执行器上限与存活线程数直接读，排队数各取一次队列互斥锁；
#   等待分布取 HTTP_LANE_WAIT 的最近窗口，过期与拒绝取 HTTP_LANE_EVENTS 的累计。队列数可能含已过期待清的票。
#   stream 是正文未收齐、在普通执行器上排队的请求：只给等待与事件，执行器数字看 general 行，不重复计。
# 函数用途: 返回各 HTTP 车道的工作线程上限与存活数、当前排队数、最近窗口排队等待 p50/p95/max 与累计过期/拒绝数。
def http_lane_status(http_server) -> dict:
    router = getattr(http_server, '_lanes', None)
    executors = dict(router._lane_executors) if router is not None else {}
    general = getattr(http_server, '_request_executor', None)
    if general is not None:
        executors['general'] = general
    shown = [lane for lane in _STATUS_LANES
             if lane in executors or (lane == 'stream' and router is not None and router.body_readiness)]
    waits = health_metrics.HTTP_LANE_WAIT.snapshot(labels=shown)
    events = health_metrics.HTTP_LANE_EVENTS.snapshot()
    lanes = {}
    for lane in shown:
        executor = executors.get(lane)
        if executor is None:
            row = {'pool': 'general'}
        else:
            queue = getattr(executor, '_work_queue', None)
            row = {'workers': executor._max_workers, 'threads': len(executor._threads),
                   'queued': queue.qsize() if queue is not None else None}
        row['wait'] = waits[lane]
        row['expired_total'] = events.get(f'{lane}:expired', 0)
        row['rejected_total'] = events.get(f'{lane}:rejected', 0)
        lanes[lane] = row
    return {'window_seconds': health_metrics.HTTP_LANE_WAIT.window_seconds, 'lanes': lanes}


# LLM: 只解析已窥视的首行；不认识或不在控制类的路由返回 None，不授予任何身份。
# 函数用途: 取得控制类请求的 (方法, 路由模板)，供执行池细分。
def _control_route_key(data) -> tuple[str, str] | None:
    parts = bytes(data[:HTTP_CONTROL_PEEK_BYTES]).partition(b'\n')[0].rstrip(b'\r').split(b' ')
    if len(parts) != 3:
        return None
    try:
        method, target = parts[0].decode('ascii'), parts[1].decode('ascii')
    except UnicodeDecodeError:
        return None
    route = match_gateway_http_route(method, target.split('?', 1)[0])
    return (method, route.template) if route is not None else None


# LLM: 只在已归入控制车道后按首行路由细分执行池，classify_peeked_request 的车道语义与路由表保持不变；
#   选择器线程处于认证之前，只看方法与路径，绝不解析正文或据正文授予更快的池。
# 函数用途: 为控制类请求选择 status/stop/control 执行池，使状态读与停止路由不被慢控制命令饿死。
def control_sublane(data) -> str:
    key = _control_route_key(data)
    if key in HTTP_STATUS_LANE_ROUTES:
        return 'status'
    if key in HTTP_STOP_LANE_ROUTES:
        return 'stop'
    return 'control'


# LLM: 只窥视而不消费首行；不完整、未知或无法解析的输入保持普通处理路径。宿主回调路由单独归入回调车道，
#   只按方法与路由模板选择执行池，不授予任何身份（插件令牌仍由原处理器校验）。
# 函数用途: 通过原运行时路由表选择车道，空输入单独表示连接已关闭。
def classify_peeked_request(data: bytes) -> str:
    if not data:
        return 'eof'
    line, newline, _ = data[:HTTP_CONTROL_PEEK_BYTES].partition(b'\n')
    parts = line.rstrip(b'\r').split(b' ')
    if not newline or len(parts) != 3 or not all(parts):
        return 'general'
    try:
        method = parts[0].decode('ascii')
        target = parts[1].decode('ascii')
    except UnicodeDecodeError:
        return 'general'
    route = match_gateway_http_route(method, target.split('?', 1)[0])
    if route is None:
        return 'general'
    if (method, route.template) in HTTP_CONTROL_ROUTES:
        return 'control'
    return 'callback' if (method, route.template) in HTTP_CALLBACK_LANE_ROUTES else 'general'


# LLM: 状态锁只执行CAS；关闭标记先在锁内领取，套接字操作在锁外执行。
# 类用途: 保证worker与过期处理者只有一个能接管连接，且连接只关闭一次。
class _LaneTicket:
    # LLM: 提交前创建，future由提交者设置；所有权从QUEUED开始。
    # 函数用途: 保存一次连接移交及其单调状态。
    def __init__(self, request, client_address, lane):
        self.request = request
        self.client_address = client_address
        self.enqueued_at = 0.0
        self.lane = lane
        self.future = None
        self.executor = None
        self.state = 'QUEUED'
        self._lock = threading.Lock()
        self._closed = False
        self._ready = threading.Event()

    def queue_deadline(self, timeout):
        # 已入队的停止请求不能因前一批仍在落盘而被撤销。关闭和提交失败仍沿原票据回收。
        return None if self.lane == 'stop' else self.enqueued_at + timeout

    # LLM: 只有仍排队的票据可以进入处理器。
    # 函数用途: 原子领取运行权。
    def claim_running(self) -> bool:
        with self._lock:
            if self.state != 'QUEUED':
                return False
            self.state = 'RUNNING'
            return True

    # LLM: 已开始执行或已完成的票据不能再被过期处理者关闭。
    # 函数用途: 原子领取过期处理权。
    def claim_expired(self) -> bool:
        with self._lock:
            if self.state != 'QUEUED':
                return False
            self.state = 'EXPIRED'
            return True

    # LLM: 只读取内存状态，不跨状态锁执行任何I/O。
    # 函数用途: 判断是否仍需排队期限观察。
    def is_queued(self) -> bool:
        with self._lock:
            return self.state == 'QUEUED'

    # LLM: 只允许终态前进，回调与worker重复收口无副作用。
    # 函数用途: 记录连接处理已结束。
    def mark_done(self) -> None:
        with self._lock:
            self.state = 'DONE'

    # LLM: 关闭权必须先领取；实际shutdown在锁外执行。
    # 函数用途: 只让首个关闭者执行连接回收。
    def _claim_close(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            return True

    # LLM: 取消回调与处理器finally共享同一关闭标记。
    # 函数用途: 至多调用一次服务器的连接关闭入口。
    def close_once(self, server) -> None:
        if self._claim_close():
            server.shutdown_request(self.request)

    # LLM: 非阻塞拒绝入口自身会关闭连接，必须共享关闭标记以免再shutdown一次。
    # 函数用途: 至多回一次503并由原拒绝入口回收连接。
    def reject_once(self, server, *, reason) -> None:
        if self._claim_close():
            server._reject_without_wait(self.request, reason=reason)


class _Pending:
    """前缀和时限仅由其选择器线程访问。"""

    def __init__(self, sock, addr, deadline):
        self.sock = sock
        self.addr = addr
        self.deadline = deadline
        self.prefix = bytearray()
        self.lane = None
        self.length = None
        self.registered = False


class _ReadinessShard:
    def __init__(self, router):
        self.router = router
        self._lock = threading.Lock()
        self.incoming = deque()
        self.pending = {}
        self.waiting = {}
        self.queued = {}
        self._deadlines = []
        self._sequence = count()
        self._selector = selectors.DefaultSelector()
        try:
            self.wake_read, self.wake_write = socket.socketpair()
            self.wake_read.setblocking(False)
            self.wake_write.setblocking(False)
            self._selector.register(self.wake_read, selectors.EVENT_READ)
        except BaseException:
            self._close_selector()
            raise

    def _close_selector(self):
        self._selector.close()
        for sock in (getattr(self, 'wake_read', None), getattr(self, 'wake_write', None)):
            if sock is not None:
                sock.close()

    def add(self, pending):
        with self._lock:
            if self.router._closing.is_set():
                return False
            first = not self.incoming
            self.incoming.append(pending)
        if first:
            self.wake()
        return True

    def wake(self):
        try:
            self.wake_write.send(b'\0')
        except OSError:
            pass

    def _register_incoming(self):
        with self._lock:
            incoming, self.incoming = self.incoming, deque()
        for item in incoming:
            key = next(self._sequence)
            self.pending[key] = item
            try:
                item.sock.setblocking(False)
                self._selector.register(item.sock, selectors.EVENT_READ, key)
                item.registered = True
                self._schedule(item.deadline, key, False)
            except (OSError, ValueError):
                self._drop(key, item)

    def _schedule(self, deadline, key, queued):
        heappush(self._deadlines, (deadline, key, queued))
        # 最早项仍有效时，后面的失效项也最多占两倍原准入预算。
        if len(self._deadlines) > 2 * (self.router.pending_limit + self.router.queue_capacity):
            with self._lock:
                self._deadlines = [
                    entry for entry in self._deadlines
                    if entry[1] in (self.queued if entry[2] else self.pending)
                ]
            heapify(self._deadlines)

    def track_ticket(self, ticket):
        key = next(self._sequence)
        with self._lock:
            self.queued[key] = ticket
        deadline = ticket.queue_deadline(self.router.queue_timeout_seconds)
        if deadline is not None:
            self._schedule(deadline, key, True)
        return key

    def retire_ticket(self, key):
        with self._lock:
            self.queued.pop(key, None)

    # LLM: S5-5：排队票据到期时由选择器线程领取过期权，出队等待与过期事件只在领取成功时记一次。
    # 函数用途: 处理到期的预读连接与排队票据，返回距下一个截止的秒数。
    def _expire_due(self, now):
        while self._deadlines:
            deadline, key, queued = self._deadlines[0]
            if queued:
                with self._lock:
                    item = self.queued.get(key)
            else:
                item = self.pending.get(key)
            # 同一序号只代表一次移交，晚到的过期事件无需查找旧的FD。
            if item is not None and deadline > now:
                return max(0.0, deadline - time.monotonic())
            heappop(self._deadlines)
            if item is None:
                continue
            if queued:
                if item.is_queued() and item.claim_expired():
                    record_lane_dequeue(item.lane, now - item.enqueued_at, expired=True)
                    item.reject_once(self.router.server, reason="HTTP_QUEUE_EXPIRED")
                    item.future.cancel()
            else:
                self._drop(key, item)
        return None

    def _unregister(self, item):
        if item.registered:
            self._selector.unregister(item.sock)
            item.registered = False

    def _drop(self, key, item, *, close=True):
        self._unregister(item)
        del self.pending[key]
        if self.waiting.pop(key, None) is not None and not self.waiting:
            self.router.body_wait_ended(self)
        self.router.release_pending()
        if close:
            self.router.server.shutdown_request(item.sock)

    def _handoff(self, key, item, lane):
        self._drop(key, item, close=False)
        try:
            replay = PrefetchedSocket(item.sock, item.prefix)
        except BaseException:
            self.router.server.shutdown_request(item.sock)
            if lane == 'stream':
                self.router.release_lane(lane, self.router.server._request_slots)
            raise
        self.router._submit(lane, replay, item.addr, self)

    def _offer_body(self, key, item):
        if self.router.reserve_body(self):
            self._handoff(key, item, 'stream')
            return True
        self.waiting[key] = item
        return False

    def _read_ready(self, key, item):
        if time.monotonic() >= item.deadline:
            self._drop(key, item)
            return
        prefix = item.prefix
        try:
            data = item.sock.recv(HTTP_READY_PREFIX_BYTES - len(prefix))
        except BlockingIOError:
            return
        except OSError:
            self._drop(key, item)
            return
        if not data:
            self._drop(key, item)
            return
        prefix.extend(data)
        if item.lane is None:
            if b'\n' not in data and len(prefix) < HTTP_CONTROL_PEEK_BYTES:
                return
            item.lane = classify_peeked_request(prefix)
        if item.lane == 'control':
            self._handoff(key, item, control_sublane(prefix))
            return
        if item.lane == 'callback':
            # 回调来自回环子进程、正文很小：与控制类一样在首行后交给独立回调池，不占普通池的正文席位。
            self._handoff(key, item, 'callback')
            return
        # 单 worker 下不留完整请求专用容量，保留原先首行分类后尽早交给处理器的行为。
        if not self.router.body_readiness:
            self._handoff(key, item, 'general')
            return
        if item.length is None:
            item.length = complete_request_length(
                prefix, single_request=self.router.single_request,
                search_from=max(0, len(prefix) - len(data) - 3),
            )
        if item.length and len(prefix) >= item.length:
            self._handoff(key, item, 'general')
        elif item.length is not None or len(prefix) == HTTP_READY_PREFIX_BYTES:
            if not self._offer_body(key, item) and len(prefix) == HTTP_READY_PREFIX_BYTES:
                # 前缀预算已满；下一次只响应容量释放或到期，避免可读FD忙转。
                self._unregister(item)

    def _drain_wake(self):
        try:
            while self.wake_read.recv(HTTP_CONTROL_PEEK_BYTES):
                pass
        except BlockingIOError:
            pass

    def run(self):
        try:
            while not self.router._closing.is_set():
                self._register_incoming()
                timeout = self._expire_due(time.monotonic())
                for key, _mask in self._selector.select(timeout):
                    if self.router._closing.is_set():
                        break
                    if key.data is None:
                        self._drain_wake()
                        while self.waiting:
                            pending_key = next(iter(self.waiting))
                            pending = self.waiting[pending_key]
                            if time.monotonic() >= pending.deadline:
                                self._drop(pending_key, pending)
                            elif not self._offer_body(pending_key, pending):
                                break
                    elif (item := self.pending.get(key.data)) is not None:
                        self._read_ready(key.data, item)
        finally:
            self.router._stop_admission()
            with self._lock:
                incoming, self.incoming = self.incoming, deque()
                tickets = tuple(self.queued.values())
            try:
                for item in incoming:
                    self.router.release_pending()
                    self.router.server.shutdown_request(item.sock)
                for key, item in tuple(self.pending.items()):
                    self._drop(key, item)
                for ticket in tickets:
                    ticket.future.cancel()
            finally:
                self._deadlines.clear()
                self._close_selector()


class HTTPLaneRouter:
    """分片观察明文连接，按原车道提交并独立计算排队期限。"""

    def __init__(self, server, *, control_workers: int, pending_limit: int,
                 header_timeout_seconds: float, queue_timeout_seconds: float, control_capacity: int,
                 max_workers: int, worker_idle_timeout: float):
        self.server = server
        self.pending_limit = pending_limit
        self.header_timeout_seconds = header_timeout_seconds
        self.queue_timeout_seconds = queue_timeout_seconds
        self._closing = threading.Event()
        self._pending_slots = threading.BoundedSemaphore(pending_limit)
        self._body_lock = threading.Lock()
        self._body_waiters = {}
        self._streaming = 0
        self.body_readiness = max_workers > 1
        self._body_limit = max(1, max_workers - 1)
        self.single_request = bool(getattr(server.RequestHandlerClass, 'single_request_connection', False)
                                   or server.RequestHandlerClass.protocol_version == 'HTTP/1.0')
        self._lane_executors = {}
        self._lane_slots = {}
        self.queue_capacity = server.max_outstanding_requests
        server._request_executor._work_queue = _CancellableWorkQueue()
        independent = (('control', control_workers), ('status', http_status_lane_workers()),
                       ('stop', http_stop_lane_workers())) if control_workers else ()
        # 回调车道不随控制车道开关：只要有就绪路由器，回调就有自己的执行池与席位。B1：与普通车道同宽（max_workers，
        #   按需起线程、空闲退休，不新增调参键）——/plugin-host 回调含长动作（compact、workflow debug），按停止车道
        #   2–4 席会在并发长回调时排队过期（HTTP_QUEUE_EXPIRED）；独立执行池仍保证回调不排在等待它的外层命令之后。
        for lane, workers in (*independent, ('callback', max_workers)):
            executor = DurableDaemonThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix=f'gateway-http-{lane}',
                idle_timeout_seconds=0 if lane == 'stop' else worker_idle_timeout,
                account_worker_start=True,
                resident_core=lane != 'stop',
            )
            executor._work_queue = _CancellableWorkQueue()
            self._lane_executors[lane] = executor
            self._lane_slots[lane] = threading.BoundedSemaphore(control_capacity)
            self.queue_capacity += control_capacity
        self._control_executor = self._lane_executors.get('control')
        self._status_executor = self._lane_executors.get('status')
        self._stop_executor = self._lane_executors.get('stop')

        self.shards = []
        try:
            # 冻结合约按每 32 个普通 worker 建一个选择器，最多八片；S5-5 起再与 §2.2 派生的分片数取大。
            for index in range(http_ready_shard_count(max_workers)):
                shard = _ReadinessShard(self)
                self.shards.append(shard)
                shard.thread = threading.Thread(target=shard.run, name=f'gateway-http-readiness-{index}', daemon=True)
                shard.thread.start()
        except BaseException:
            self.close()
            raise

    def admit(self, request, client_address):
        if self._closing.is_set():
            self.server._reject_without_wait(request, reason="HTTP_LISTENER_CLOSING")
            return
        if not self._pending_slots.acquire(blocking=False):
            self.server._reject_without_wait(request, reason="HTTP_READINESS_CAPACITY")
            return
        shard = self.shards[request.fileno() % len(self.shards)]
        if not shard.add(_Pending(request, client_address, time.monotonic() + self.header_timeout_seconds)):
            self.release_pending()
            self.server._reject_without_wait(request, reason="HTTP_READINESS_UNAVAILABLE")

    def release_pending(self):
        self._pending_slots.release()

    def reserve_body(self, shard):
        # 未收完整帧的工作最多占用 N-1 个普通席位，完整帧仍能使用原池中的全部 N 个线程。
        with self._body_lock:
            # 先登记等待者再试容量，避免归还线程看到空表后漏掉此次唤醒。
            self._body_waiters.setdefault(shard, None)
            if (self._streaming < self._body_limit
                    and self.server._request_slots.acquire(blocking=False)):
                self._streaming += 1
                if not shard.waiting:
                    self._body_waiters.pop(shard, None)
                return True
            return False

    def lane_resources(self, lane):
        """返回同一执行车道的执行器和准入席位。"""
        return (self._lane_executors.get(lane, self.server._request_executor),
                self._lane_slots.get(lane, self.server._request_slots))

    def release_lane(self, lane, slots):
        slots.release()
        if slots is self.server._request_slots and (lane == 'stream' or self._body_waiters):
            self._wake_body_waiter(released_stream=lane == 'stream')

    def body_wait_ended(self, shard):
        with self._body_lock:
            self._body_waiters.pop(shard, None)
        # 若被唤醒的最后一条连接已收齐正文或退出，把可用席位的通知交给下一片。
        self._wake_body_waiter()

    def _wake_body_waiter(self, *, released_stream=False):
        with self._body_lock:
            if released_stream:
                self._streaming -= 1
            if self._streaming >= self._body_limit or not self.server._request_slots._value:
                return
            shard = next(iter(self._body_waiters), None)
            if shard is not None:
                del self._body_waiters[shard]
        if shard is not None:
            shard.wake()

    # LLM: S5-5：车道席位已满时未入队即拒绝，计入 <车道>:rejected；其余提交与出生门语义不变。
    # 函数用途: 把已分类的连接作为票据提交到车道执行器，并登记排队期限。
    def _submit(self, lane, sock, addr, shard):
        executor, slots = self.lane_resources(lane)
        if lane != 'stream' and not slots.acquire(blocking=False):
            health_metrics.HTTP_LANE_EVENTS.add(f'{lane}:rejected')
            self.server._reject_without_wait(sock, reason="HTTP_REQUEST_CAPACITY")
            return
        if self._closing.is_set():
            self.release_lane(lane, slots)
            self.server.shutdown_request(sock)
            return
        ticket = _LaneTicket(sock, addr, lane)
        ticket.executor = executor
        try:
            sock.settimeout(self.server.request_socket_timeout)
            ticket.enqueued_at = time.monotonic()
            ticket.future = executor.submit(self._run_ticket, ticket)
        except BaseException as error:
            # 线程出生可在入队之后失败；先撤销票据，再放行已经取到它的 worker。
            ticket.claim_expired()
            try:
                executor._work_queue.discard(ticket)
            finally:
                ticket._ready.set()
                self.release_lane(lane, slots)
                if isinstance(error, (RuntimeError, OSError)):
                    ticket.reject_once(self.server, reason="HTTP_WORKER_UNAVAILABLE")
                else:
                    ticket.close_once(self.server)
            if not isinstance(error, (RuntimeError, OSError)):
                raise
            return
        key = shard.track_ticket(ticket)
        ticket.future.add_done_callback(partial(self._ticket_finished, ticket, slots, shard, key))
        ticket._ready.set()

    # LLM: S5-5：出队即记排队时长（开工或过期各一次，过期另计事件），之后才进入原处理器。
    # 函数用途: 在车道 worker 上领取票据运行权并执行原 HTTP 处理器。
    def _run_ticket(self, ticket):
        # 线程扩容的提交握手晚于出队；先从选择器接过截止判定权，再等票据登记。
        dequeued_at = time.monotonic()
        if not ticket.claim_running():
            return
        ticket._ready.wait()
        # 已取到的作业也可能遇到提交中断；此时提交方回收票据，worker 不会进原处理器。
        if ticket.future is None:
            return
        deadline = ticket.queue_deadline(self.queue_timeout_seconds)
        waited = dequeued_at - ticket.enqueued_at
        if deadline is not None and dequeued_at >= deadline:
            record_lane_dequeue(ticket.lane, waited, expired=True)
            ticket.reject_once(self.server, reason="HTTP_QUEUE_EXPIRED")
            return
        record_lane_dequeue(ticket.lane, waited)
        token = lane_queue_ms.set(int(waited * 1000))
        # stream 共用普通执行器；其初始正文名额随原票据释放，停泊回放不再次预约正文。
        lane = 'general' if ticket.lane == 'stream' else ticket.lane
        admission_token = http_admission.set(HTTPAdmission(ticket.enqueued_at, lane))
        # 本票已出队；探针只数同一执行器里仍在排队的其它票，供处理器内的可选等待让出 worker。
        queue = getattr(ticket.executor, '_work_queue', None)
        backlog = _lane_backlog.set(queue.qsize if queue is not None else None)
        # 排队时长仍如实上报。只有无排队截止的票据从开工算处理预算。
        budget = HTTP_STATUS_LANE_DEADLINE_SECONDS if ticket.lane == 'status' else HTTP_REQUEST_DEADLINE_SECONDS
        budget_start = time.monotonic() if deadline is None else ticket.enqueued_at
        handed_off = False
        try:
            with gateway_request_deadline_scope(budget, http=True, enqueued_at=budget_start):
                handed_off = self.server._finish_http_request(ticket.request, ticket.client_address)
        finally:
            _lane_backlog.reset(backlog)
            http_admission.reset(admission_token)
            lane_queue_ms.reset(token)
            if not handed_off:
                ticket.close_once(self.server)

    @property
    def stop_submission_open(self):
        return not self._closing.is_set()

    def submit_stop_maintenance(self, operation):
        """原 stop 池执行至多一页耐久收尾，共用原限额；请求重放仍由原回执授权。"""
        slots = self._lane_slots['stop']
        if self._closing.is_set() or not slots.acquire(blocking=False):
            return None
        decided = threading.Event()
        accepted = False

        def advance():
            decided.wait()
            if accepted and not self._closing.is_set():
                return operation()
            return None

        try:
            future = self._stop_executor.submit(advance)
            accepted = True
        except BaseException:
            slots.release()
            raise
        finally:
            decided.set()
        future.add_done_callback(lambda finished: slots.release())
        return future

    def _ticket_finished(self, ticket, slots, shard, key, future):
        try:
            if future.cancelled():
                ticket.executor._work_queue.discard(future)
                ticket.close_once(self.server)
            ticket.mark_done()
        finally:
            shard.retire_ticket(key)
            self.release_lane(ticket.lane, slots)

    def _stop_admission(self):
        self._closing.set()
        for shard in self.shards:
            shard.wake()

    def close(self):
        self._stop_admission()
        for shard in self.shards:
            thread = getattr(shard, 'thread', None)
            if thread is None or thread.ident is None:
                shard._close_selector()
            else:
                thread.join()
        for executor in self._lane_executors.values():
            executor.shutdown(wait=False, cancel_futures=True)


# 停泊补查的节拍粒度：没有存活事件中心订阅的来源（中心关闭或订阅失败）每拍补查一次，即原 125 ms 节奏，ring=0 时唤醒延迟不劣化。
PARKED_RECHECK_TICK_SECONDS = 0.125
# 有存活事件中心订阅的来源只为外部写者兜底：每个来源约每 2 秒补查一次，按来源哈希分散到 周期/节拍 个桶。
#   事件中心给了兜底轮询间隔（gateway_event_fallback_poll_seconds > 0）时按它；0 表示保持这个原周期。
PARKED_RECHECK_PERIOD_SECONDS = 2.0
# 每轮 reactor 循环最多按计划补查的来源数；其余留到紧接着的下一轮，不让一次补查拖住断连检测与派发。
PARKED_RECHECK_BATCH_MAX_COUNT = 64
# 两次收集事件中心提示之间的最小间隔秒数：发布风暴时限制订阅扫描频率，安静期的首个提示不等待。
PARKED_HINT_COALESCE_SECONDS = 0.05
# owner 最后一条停泊连接离开后订阅保留的秒数；客户端很快重新停泊时沿用同一订阅，失败订阅也按此间隔重试。
PARKED_HUB_LINGER_SECONDS = 2.0
# close() 等 reactor 与提示桥线程退出的上限秒数；超时后由线程自己的收尾关闭 FD 与订阅。
PARKED_CLOSE_JOIN_SECONDS = 2.0
# select 出错（如内核资源暂时不足）时连续重试的上限次数；再出错就上抛，按原路径关闭停泊表。
PARKED_SELECT_RETRY_MAX_COUNT = 8
# select 出错后第 n 次重试前等 n 倍此秒数（有界退避，全部重试合计不到 2 秒）。
PARKED_SELECT_RETRY_SECONDS = 0.05
# select 后端（原生 Windows）一次 select 最多等 512 个套接字（CPython 的 FD_SETSIZE）；用它时停泊容量封顶于此，
#   留出自唤醒端与余量，超出的新停泊得到同一 503 GATEWAY_HTTP_PARK_LIMIT 前置拒绝。
PARKED_SELECT_BACKEND_MAX_COUNT = 500
# 订阅回执里表示订阅已失效（不会再收到提示）的缺口原因；其余缺口只表示提示丢失，按变化处理。
_PARKED_HUB_DEAD_REASONS = frozenset({"closed", "invalid", "topic_capacity", "subscriber_capacity"})


# 类用途: 一条已登记到 selector 的停泊连接；只由 reactor 线程读写。
class _ParkedSlot:
    __slots__ = ("response", "key", "seq", "hub_key", "notice_source")

    # LLM: 序号用于让截止堆里的旧条目自然失效，不保存 socket 之外的任何身份。
    # 函数用途: 记录停泊连接所属来源、截止堆序号与提示订阅键。
    def __init__(self, response, key, seq):
        self.response = response
        self.key = key
        self.seq = seq
        self.hub_key = None
        self.notice_source = None


# 类用途: 同一来源（owner、线程、watch 来源）下的停泊连接集合与补查计划；只由 reactor 线程读写。
class _ParkedSource:
    __slots__ = ("key", "connections", "hub_key", "due_seq")

    # LLM: 计划堆条目以 due_seq 识别，重排或来源清空后旧条目自然失效。
    # 函数用途: 创建空来源，记录其连接与订阅归属。
    def __init__(self, key):
        self.key = key
        self.connections = {}
        self.hub_key = None
        self.due_seq = -1


# 类用途: 某个 owner 在事件中心上的唯一订阅及其停泊引用计数；只由 reactor 线程读写。
class _ParkedHubOwner:
    __slots__ = ("subscription", "sources", "notice_connections", "refs", "idle_since", "dead", "retry_at", "period")

    # LLM: 订阅只是唤醒提示，失效时退回原节拍补查，不影响停泊连接本身。period 是该事件中心的兜底轮询间隔，0 表示原周期。
    # 函数用途: 保存订阅、来源集合、订阅失效后的重试时刻与有订阅时的补查周期。
    def __init__(self, subscription, now, period=0.0):
        self.subscription = subscription
        self.sources = set()
        self.notice_connections = {}
        self.refs = 0
        self.idle_since = 0.0
        self.dead = subscription is None
        self.retry_at = now + PARKED_HUB_LINGER_SECONDS
        self.period = period


# LLM: T5A-02：停泊补查遵从事件中心的 gateway_event_fallback_poll_seconds；替身或读不到时按 0（保持原周期）。
# 函数用途: 返回事件中心给停泊补查的周期秒数，0 表示用 PARKED_RECHECK_PERIOD_SECONDS。
def _hub_fallback_seconds(hub):
    seconds = getattr(hub, "fallback_poll_seconds", 0)
    return float(seconds) if type(seconds) in (int, float) and seconds > 0 else 0.0


class _DeferredHTTPResponses:
    """暂存已完成解析的连接。只在线程池中恢复原始路由；等待期间不持有请求槽位。

    停泊线程是一个 selectors reactor：连接读就绪表示对端关闭或送来新字节；截止时间放在最小堆；来源补查按哈希分桶；
    事件中心的 owner 提示经共享事件与桥线程敲自唤醒 socketpair。空闲时没有按连接的工作。
    """

    # LLM: 构造不创建 FD；selector 与自唤醒 socketpair 在首次停泊启动 reactor 时一次创建，close() 时关闭。
    # 函数用途: 初始化容量、公平与 reactor 的私有状态。
    def __init__(self, server):
        self.server = server
        self.capacity = server.max_outstanding_requests
        if issubclass(selectors.DefaultSelector, selectors.SelectSelector):
            # T5A-18：select 后端一次能等的套接字有上限；超出时 select 会抛错，宁可预留时就前置拒绝。
            self.capacity = min(self.capacity, PARKED_SELECT_BACKEND_MAX_COUNT)
        self.owner_capacity = max(1, self.capacity * 3 // 4)
        # S5-8：无竞争时 owner 可借到 owner_capacity（75%）；有饥饿 owner 时已达保障份额的 owner 不再新增停泊。
        self._fair = ContentionFairShare(self.capacity)
        self.resume_capacity = max(1, server.max_request_workers // 4)
        self._lock = threading.Lock()
        self._startup_lock = threading.Lock()
        self._closing = False
        self._thread = None
        self._owners = {}
        self._total = 0
        self._waiting = {}
        self._running = 0
        self._binding_running = 0
        self._binding_ready = {}
        self._binding_futures = set()
        # 跨线程部分：移交收件箱与自唤醒（均在 _lock 下）。
        self._inbox = []
        self._read_complete = {}
        self._poked = False
        self._hub_dirty = False
        self._selector = None
        self._wake_r = None
        self._wake_w = None
        self._fds_closed = False
        # 事件中心提示：全部订阅共用一个 Event，桥线程把它转成一次自唤醒。
        self._hub_wake = threading.Event()
        self._bridge = None
        self._bridge_stop = False
        # 以下只由 reactor 线程读写。
        self._slots = {}
        self._sources = {}
        self._hub_owners = {}
        self._hub_idle = deque()
        self._deadlines = []
        self._schedule = []
        self._sequence = count()
        self._recheck = set()
        self._notice_recheck = {}
        self._hint_pending = False
        self._hint_after = 0.0

    # LLM: 原出生门可能等待，绝不在持有票据锁时进入；FD 与线程在启动锁内成对创建，失败时立即关闭已建 FD。
    # 函数用途: 首次停泊时启动 reactor；带事件中心的停泊再启动一次提示桥线程。
    def _ensure_thread(self, *, hub=False):
        if self._thread is None:
            with self._startup_lock:
                if self._thread is None and not self._fds_closed:
                    self._start_reactor_locked()
        if hub and self._bridge is None and self._thread is not None:
            with self._startup_lock:
                if self._bridge is None and not self._fds_closed:
                    self._start_bridge_locked()

    # LLM: kqueue/epoll（DefaultSelector）不受 FD≥1024 限制；自唤醒读端以 data=None 登记，其余登记都带停泊响应。
    # 函数用途: 创建 selector 与自唤醒 socketpair，并按原排空组登记启动 reactor 线程。
    def _start_reactor_locked(self):
        selector = selectors.DefaultSelector()
        try:
            wake_r, wake_w = socket.socketpair()
        except BaseException:
            selector.close()
            raise
        try:
            wake_r.setblocking(False)
            wake_w.setblocking(False)
            selector.register(wake_r, selectors.EVENT_READ, None)
            with self._lock:
                self._selector, self._wake_r, self._wake_w = selector, wake_r, wake_w
            thread = threading.Thread(target=self._run, name='gateway-http-parked', daemon=True)
            Context().run(thread.start)
        except BaseException:
            with self._lock:
                self._selector = self._wake_r = self._wake_w = None
            selector.close()
            wake_r.close()
            wake_w.close()
            raise
        self._thread = thread

    # LLM: 桥线程只把事件中心的 Event.set 转成一次自唤醒；起不来时退回节拍补查，不拒绝本次停泊。
    # 函数用途: 启动等待共享提示事件的桥线程。
    def _start_bridge_locked(self):
        try:
            thread = threading.Thread(target=self._run_bridge, name='gateway-http-parked-hub', daemon=True)
            Context().run(thread.start)
        except (RuntimeError, OSError, ValueError):
            return
        self._bridge = thread

    # LLM: 先清事件再敲门：清之前到达的发布由随后这次敲门覆盖，清之后到达的发布会再次置位事件。
    # 函数用途: 等待事件中心的共享提示事件，每次置位换成一次 reactor 自唤醒。
    def _run_bridge(self):
        event = self._hub_wake
        while True:
            event.wait()
            if self._bridge_stop:
                return
            event.clear()
            self._poke(hub=True)

    # LLM: 发送与关闭写端都在 _lock 内，避免并发关闭后 FD 号被复用时把字节写进别的文件；缓冲满说明已有未读唤醒。
    # 函数用途: 合并多次唤醒，只在没有未处理唤醒时向自唤醒 socket 写一个字节。
    def _poke(self, *, hub=False):
        with self._lock:
            if hub:
                self._hub_dirty = True
            if self._poked or self._wake_w is None:
                return
            self._poked = True
            try:
                self._wake_w.send(b'\0')
            except OSError:
                pass

    # LLM: 只读完自唤醒端的待处理字节，不做其它工作。
    # 函数用途: 清空自唤醒 socket。
    def _drain_wake(self):
        while True:
            try:
                if not self._wake_r.recv(4096):
                    return
            except OSError:
                return

    # LLM: 清 _poked 与取收件箱在同一把锁内：之后的移交一定会再敲一次门。
    # 函数用途: 取走新移交的停泊连接，并把桥线程的提示标记转给 reactor。
    def _take_inbox(self):
        with self._lock:
            self._poked = False
            inbox, self._inbox = self._inbox, []
            if self._hub_dirty:
                self._hub_dirty = False
                self._hint_pending = True
        return inbox

    # LLM: 容量与 owner 上限语义不变；带事件中心的响应额外确保桥线程存在。
    #   S5-8（D-9）：池满拒绝把低于保障份额的 owner 记为饥饿；之后已达保障份额的 owner 在空闲名额不多于其他饥饿 owner
    #   数时新停泊被拒（同一 503 GATEWAY_HTTP_PARK_LIMIT），一个长轮询周期内让出名额。已停泊的连接从不被踢。
    # 函数用途: 为一次停泊预留总量与 owner 名额。
    def reserve(self, response):
        if self.server._closing.is_set():
            return False
        self._ensure_thread(hub=getattr(response, 'hub', None) is not None)
        now = time.monotonic()
        with self._lock:
            count = self._owners.get(response.owner_id, 0)
            if self._closing or count >= self.owner_capacity or self._total >= self.capacity:
                if not self._closing and self._total >= self.capacity:
                    self._fair.note_full(response.owner_id, count, len(self._owners), now)
                return False
            if not self._fair.admit(response.owner_id, count, self._total, len(self._owners), now):
                return False
            self._owners[response.owner_id] = count + 1
            self._total += 1
            return True

    def _release_locked(self, owner_id):
        self._total -= 1
        remaining = self._owners[owner_id] - 1
        if remaining:
            self._owners[owner_id] = remaining
        else:
            del self._owners[owner_id]

    # LLM: 只在锁内入表与入收件箱；selector 登记只由 reactor 线程做，关闭后到达的移交立即归还名额。
    # 函数用途: 接收已预留的停泊连接并唤醒 reactor 登记它。
    def handoff(self, response, *, valid):
        with self._lock:
            if self._closing or not valid:
                self._release_locked(response.owner_id)
                return False
            self._waiting[response.connection] = response
            self._inbox.append(response)
        self._poke()
        return True

    # LLM: 只处理被唤醒或已到期的连接：每个来源每批只读一次 stamp，各连接仍比较自己初读前的基线。
    #   S0-5：按来源计数每次唤醒（变化 / 超时 / 断开）；一批里没有任何连接就绪记为 idle（虚假唤醒）。
    # 函数用途: 评估一批停泊连接，把变化或到期的移入就绪队列，本地已关闭的释放。
    def _source_completed(self, response_ref, _future):
        response = response_ref()
        if response is None:
            return
        with self._lock:
            if self._waiting.get(response.connection) is not response:
                return
            self._read_complete[response.connection] = response
        self._poke()

    def _probe(self, waiting, now, ready):
        stamps = {}
        woke = False
        for response in waiting:
            if response.ready:
                continue
            if response.connection.fileno() < 0:
                woke = True
                health_metrics.PARKED_WAKES.add("disconnect")
                self._release(response)
                continue
            if response.deadline > now:
                watch = response.watch
                key = (response.owner_id, response.scope_key[0], watch.source_key)
                if key not in stamps:
                    stamps[key] = watch.read_stamp()
                if not watch.changed(stamps[key]):
                    self._record_notice_source(response, getattr(watch, "notice_source", None))
                    continue
                health_metrics.PARKED_WAKES.add("change")
            else:
                source_deadline = getattr(response.watch, "source_deadline", None)
                if source_deadline is not None and (deadline := source_deadline(now)) is not None:
                    response.deadline = deadline
                    slot = self._slots[response.connection]
                    heappush(self._deadlines, (deadline, slot.seq, response.connection))
                    continue
                health_metrics.PARKED_WAKES.add("timeout")
            woke = True
            self._mark_ready(response, ready)
        if waiting and not woke:
            health_metrics.PARKED_WAKES.add("idle")

    def _record_notice_source(self, response, notice_source):
        # 只用首次认证读取确认的正本线程给等候连接归组。复查仍沿原水位和认证。
        slot = self._slots.get(response.connection)
        if slot is None or notice_source is None or slot.notice_source == notice_source:
            return
        owner = self._hub_owners.get(slot.hub_key)
        if owner is not None:
            self._remove_notice_connection(owner, slot)
            slot.notice_source = notice_source
            owner.notice_connections.setdefault(notice_source, {})[response.connection] = response

    @staticmethod
    def _remove_notice_connection(owner, slot):
        sockets = owner.notice_connections[slot.notice_source]
        del sockets[slot.response.connection]
        if not sockets:
            del owner.notice_connections[slot.notice_source]

    # 函数用途: 返回当前停泊的连接数（S0-5 健康观测；只取一次锁）。
    def parked_count(self) -> int:
        with self._lock:
            return len(self._waiting)

    # LLM: 阻塞在 selector.select；超时取截止堆、补查计划、就绪队首过期、订阅保留期满与提示合并时刻的最小值，
    #   都没有时无限等待。
    #   每轮先处理读就绪（断开/新字节），再登记新连接，最后只评估被唤醒或到期的连接。异常与停止都经 close() 收尾。
    #   T5A-18：select 偶发出错有界退避重试，一次错误不再永久关闭停泊表；连续出错超过上限才上抛（线程异常照常上报）。
    # 函数用途: 停泊连接的 reactor 主循环。
    def _run(self):
        ready = {}
        failures = 0
        try:
            while not self.server._closing.is_set() and not self._closing:
                try:
                    events = self._selector.select(self._select_timeout(ready, time.monotonic()))
                except (OSError, ValueError):
                    failures += 1
                    if failures > PARKED_SELECT_RETRY_MAX_COUNT:
                        raise
                    self.server._closing.wait(PARKED_SELECT_RETRY_SECONDS * failures)
                    continue
                failures = 0
                now = time.monotonic()
                for key, _mask in events:
                    if key.data is None:
                        self._drain_wake()
                    else:
                        self._readable(key.data, ready)
                for response in self._take_inbox():
                    self._admit(response, now)
                if self.server._closing.is_set() or self._closing:
                    return
                self._collect_hints(now)
                self._expire_hub_owners(now)
                batch = self._collect_due(now)
                if batch:
                    self._probe(tuple(batch.values()), now, ready)
                self._dispatch_ready(self._binding_ready, now)
                self._dispatch_ready(ready, now)
        finally:
            self.close()

    # LLM: 先丢弃堆顶的失效条目；就绪队首过期时刻只在派发被恢复容量挡住时才有意义，已过期仍挡住时退回节拍防空转。
    # 函数用途: 计算下一次 select 的超时；没有任何待办时返回 None。
    def _select_timeout(self, ready, now):
        if self._recheck:
            return 0.0
        due = None
        deadlines = self._deadlines
        while deadlines:
            slot = self._slots.get(deadlines[0][2])
            if slot is not None and slot.seq == deadlines[0][1]:
                due = deadlines[0][0]
                break
            heappop(deadlines)
        schedule = self._schedule
        while schedule:
            source = self._sources.get(schedule[0][2])
            if source is not None and source.due_seq == schedule[0][1]:
                due = schedule[0][0] if due is None else min(due, schedule[0][0])
                break
            heappop(schedule)
        if ready:
            head = ready[next(iter(ready))][0]
            expiry = head.deadline + self.server.request_queue_timeout
            expiry = expiry if expiry > now else now + PARKED_RECHECK_TICK_SECONDS
            due = expiry if due is None else min(due, expiry)
        if self._hub_idle:
            # T5A-24：最后一条停泊连接离开后，订阅保留期满的时刻也是到期点，不靠之后别的唤醒才关闭订阅。
            expiry = self._hub_idle[0][0] + PARKED_HUB_LINGER_SECONDS
            due = expiry if due is None else min(due, expiry)
        if self._hint_pending:
            due = self._hint_after if due is None else min(due, self._hint_after)
        return None if due is None else max(0.0, due - now)

    # LLM: 只在仍属本表的连接上登记；登记失败（FD 已失效）按断开释放。登记后立即复核一次：
    #   watch 的基线取于通知初读之前，订阅在此刻建立，基线到订阅之间的写入由这次复核补上（先订阅、再复核）。
    # 函数用途: 把新移交的连接登记进 selector、截止堆、来源计划与 owner 订阅。
    def _admit(self, response, now):
        connection = response.connection
        with self._lock:
            if self._closing or self._waiting.get(connection) is not response:
                return
        try:
            connection.setblocking(False)
            self._selector.register(connection, selectors.EVENT_READ, response)
        except (OSError, ValueError, KeyError):
            health_metrics.PARKED_WAKES.add("disconnect")
            if self._take(response, running=False):
                response.prefix.clear()
                self.server.shutdown_request(connection)
            return
        key = (response.owner_id, response.scope_key[0], response.watch.source_key)
        slot = _ParkedSlot(response, key, next(self._sequence))
        self._slots[connection] = slot
        heappush(self._deadlines, (response.deadline, slot.seq, connection))
        self._attach_source(slot, now, subscribe=not getattr(response.watch, "awaiting_owner", False))
        if getattr(response.watch, "awaiting_owner", False):
            response.watch.claim_owner = partial(self._claim_source_owner, ref(response))
        if start := getattr(response.watch, "start", None):
            start(partial(self._source_completed, ref(response)))
        self._compact_heaps()

    def _attach_source(self, slot, now, *, subscribe):
        response, key = slot.response, slot.key
        connection = response.connection
        source = self._sources.get(key)
        if source is None:
            source = self._sources[key] = _ParkedSource(key)
        source.connections[connection] = response
        hub = getattr(response, 'hub', None)
        if subscribe and hub is not None and self._bridge is not None:
            slot.hub_key = self._attach_hub(hub, response.owner_id, key, now)
            source.hub_key = slot.hub_key
            slot.notice_source = None
            owner = self._hub_owners[slot.hub_key]
            owner.notice_connections.setdefault(None, {})[connection] = response
        if source.due_seq < 0:
            self._reschedule(source, now)
        self._recheck.add(key)

    def _claim_source_owner(self, response_ref, owner_id):
        """原连接确认权威 owner 后换算同一名额，此前不订阅业务 owner 的提示。"""
        response = response_ref()
        if response is None or (slot := self._slots.get(response.connection)) is None:
            return False
        now = time.monotonic()
        with self._lock:
            if self._closing or self._waiting.get(response.connection) is not response:
                return False
            count = self._owners.get(owner_id, 0)
            if count >= self.owner_capacity or not self._fair.admit(
                owner_id, count, self._total - 1, len(self._owners), now,
            ):
                return False
            self._release_locked(response.owner_id)
            self._owners[owner_id] = count + 1
            self._total += 1
            response.owner_id = owner_id
        self._detach_source(slot)
        slot.key = (owner_id, response.scope_key[0], response.watch.source_key)
        slot.hub_key = None
        self._attach_source(slot, now, subscribe=True)
        return True

    # LLM: 每个 owner 只订阅一次 ("notice", owner_id)，所有订阅共用桥线程等待的 Event；失效订阅按间隔重试。
    #   S5-4b：订阅通知写者的提示主题，不订阅请求生命周期的 ("owner", owner_id)：后者每个流式分块都发，却不改通知水位。
    # 函数用途: 增加 owner 订阅的停泊引用，必要时建立或重建订阅。
    def _attach_hub(self, hub, owner_id, key, now):
        hub_key = (id(hub), owner_id)
        owner = self._hub_owners.get(hub_key)
        if owner is None:
            owner = self._hub_owners[hub_key] = _ParkedHubOwner(self._subscribe(hub, owner_id), now,
                                                                _hub_fallback_seconds(hub))
        elif owner.dead and now >= owner.retry_at:
            self._close_subscription(owner)
            owner.subscription = self._subscribe(hub, owner_id)
            owner.dead = owner.subscription is None
            owner.retry_at = now + PARKED_HUB_LINGER_SECONDS
        owner.refs += 1
        owner.sources.add(key)
        return hub_key

    # LLM: 订阅本身可能立刻带回缺口（容量、关闭）；该缺口经共享事件进入下一次提示收集再判定失效。
    # 函数用途: 以共享唤醒事件订阅 owner 的通知提示主题，失败时返回 None。
    def _subscribe(self, hub, owner_id):
        try:
            return hub.subscribe(('notice', owner_id), wake_event=self._hub_wake)
        except Exception:
            return None

    # LLM: 关闭订阅会置位共享事件，只造成一次空的提示收集。
    # 函数用途: 幂等关闭一个 owner 订阅。
    def _close_subscription(self, owner):
        subscription, owner.subscription = owner.subscription, None
        if subscription is not None:
            try:
                subscription.close()
            except Exception:
                pass

    # LLM: 有存活订阅的来源只为外部写者兜底，用长周期（事件中心的兜底轮询间隔，0 则原周期）；其余按节拍补查。
    #   相位按来源哈希分桶，不在同一拍集中补查。
    # 函数用途: 为来源排下一次补查（严格晚于 now 的下一个对齐时刻）。
    def _reschedule(self, source, now):
        owner = self._hub_owners.get(source.hub_key) if source.hub_key is not None else None
        hinted = owner is not None and not owner.dead
        tick = PARKED_RECHECK_TICK_SECONDS
        period = (owner.period or PARKED_RECHECK_PERIOD_SECONDS) if hinted else tick
        buckets = max(1, round(period / tick))
        phase = (hash(source.key) % buckets) * tick
        due = ((now - phase) // period + 1) * period + phase
        source.due_seq = next(self._sequence)
        heappush(self._schedule, (due, source.due_seq, source.key))

    # LLM: 失效条目最多保留到有效条目的两倍，再按序号整体重建。
    # 函数用途: 压缩截止堆与补查计划堆里的失效条目。
    def _compact_heaps(self):
        if len(self._deadlines) > 2 * len(self._slots) + 64:
            self._deadlines = [entry for entry in self._deadlines
                               if (slot := self._slots.get(entry[2])) is not None and slot.seq == entry[1]]
            heapify(self._deadlines)
        if len(self._schedule) > 2 * len(self._sources) + 64:
            self._schedule = [entry for entry in self._schedule
                              if (source := self._sources.get(entry[2])) is not None and source.due_seq == entry[1]]
            heapify(self._schedule)

    # LLM: 先注销再关闭，避免 FD 号复用后 selector 内仍留旧登记；来源清空时其计划条目随之失效，owner 归零后进入保留期。
    # 函数用途: 让一条连接离开 reactor 的私有登记（不在 reactor 内时为空操作）。
    def _detach(self, response):
        connection = response.connection
        slot = self._slots.pop(connection, None)
        if slot is None:
            return
        try:
            self._selector.unregister(connection)
        except (KeyError, ValueError, OSError):
            pass
        if cancel := getattr(response.watch, "cancel_pending", None):
            cancel()
        with self._lock:
            self._read_complete.pop(connection, None)
        self._detach_source(slot)

    def _detach_source(self, slot):
        connection = slot.response.connection
        source = self._sources.get(slot.key)
        if source is not None:
            source.connections.pop(connection, None)
            if not source.connections:
                del self._sources[slot.key]
                owner = self._hub_owners.get(source.hub_key) if source.hub_key is not None else None
                if owner is not None:
                    owner.sources.discard(slot.key)
        owner = self._hub_owners.get(slot.hub_key) if slot.hub_key is not None else None
        if owner is not None:
            self._remove_notice_connection(owner, slot)
            owner.refs -= 1
            if owner.refs == 0:
                owner.idle_since = time.monotonic()
                self._hub_idle.append((owner.idle_since, slot.hub_key))

    # LLM: 就绪连接不再登记读事件（与原实现一样不再探测断开），由派发决定恢复或过期拒绝。
    # 函数用途: 把连接从停泊转为就绪并按 owner 排队。
    def _mark_ready(self, response, ready):
        self._detach(response)
        response.ready = True
        publication = getattr(response.watch, "binding_publication", None)
        if publication is not None and not publication.supports_hot_reads:
            response.private_binding_delivery = True
            # 两个容量域独立轮转；普通队首满载不能堵住已有独立并发恢复工位的私页，反之亦然。
            ready = self._binding_ready
        ready.setdefault(response.owner_id, deque()).append(response)

    # LLM: 只有选中本连接的一方能关闭它；注销总在关闭之前。
    # 函数用途: 释放一条已断开的停泊连接。
    def _release(self, response):
        self._detach(response)
        if self._take(response, running=False):
            response.prefix.clear()
            self.server.shutdown_request(response.connection)

    # LLM: 读就绪时只窥视一个字节：b"" 或错误表示对端 FIN/RST，立即释放；有字节表示客户端在停泊期间又发了数据，
    #   提前恢复原请求（回放 wait=0 并带 Connection: close 应答，未读字节不被吞掉，客户端按 HTTP 关闭语义重发），
    #   不静默丢弃也不空转；TLS 套接字不能带标志窥视，同样按有数据处理。
    # 函数用途: 处理停泊连接的读就绪事件。
    def _readable(self, response, ready):
        connection = response.connection
        if self._slots.get(connection) is None:
            return
        try:
            data = connection.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, InterruptedError):
            return
        except ValueError:
            data = b'?'
        except OSError:
            data = b''
        if data:
            health_metrics.PARKED_WAKES.add("data")
            self._mark_ready(response, ready)
            return
        health_metrics.PARKED_WAKES.add("disconnect")
        self._release(response)

    # LLM: 只用公开 API：wait(0) 是不清事件的非阻塞检查，read() 消费提示（会清共享事件，故读到内容后再置一次事件让桥线程补一轮）。
    #   精确提示只复核对应正本线程。缺口或无来源提示仍复核整个 owner，并保留节拍补查。
    # 函数用途: 收集事件中心提示，标记受影响来源的复核。
    def _collect_hints(self, now):
        if not self._hint_pending or now < self._hint_after:
            return
        self._hint_pending = False
        self._hint_after = now + PARKED_HINT_COALESCE_SECONDS
        consumed = False
        for owner in tuple(self._hub_owners.values()):
            subscription = owner.subscription
            if subscription is None or owner.dead:
                continue
            try:
                events = subscription.read() if subscription.wait(0) else ()
            except Exception:
                events = ()
            if not events:
                continue
            consumed = True
            if any(isinstance(event, Gap) and event.reason in _PARKED_HUB_DEAD_REASONS for event in events):
                owner.dead = True
                owner.retry_at = now + PARKED_HUB_LINGER_SECONDS
                for key in owner.sources:
                    source = self._sources.get(key)
                    if source is not None:
                        self._reschedule(source, now)
            sources = {None if isinstance(event, Gap) else event.ref.get("notice_source") for event in events}
            if None in sources:
                self._recheck.update(owner.sources)
                health_metrics.PARKED_NOTICE_HINTS.add("owner_batches")
                continue
            self._notice_recheck.update(owner.notice_connections.get(None, ()))
            for source in sources:
                self._notice_recheck.update(owner.notice_connections.get(source, ()))
            health_metrics.PARKED_NOTICE_HINTS.add("thread_batches")
        if consumed:
            self._hub_wake.set()

    # LLM: 保留期满的时刻计入 select 超时（_select_timeout），到期即醒来检查；关闭订阅只会多一次空提示。
    # 函数用途: 关闭已无停泊连接且超过保留期的 owner 订阅。
    def _expire_hub_owners(self, now):
        idle = self._hub_idle
        while idle and idle[0][0] + PARKED_HUB_LINGER_SECONDS <= now:
            since, hub_key = idle.popleft()
            owner = self._hub_owners.get(hub_key)
            if owner is not None and owner.refs == 0 and owner.idle_since == since:
                del self._hub_owners[hub_key]
                self._close_subscription(owner)

    # LLM: 截止到期的连接直接入批（超时）；计划补查每轮至多 PARKED_RECHECK_BATCH_MAX_COUNT 个来源，余下的下一轮立即继续。
    # 函数用途: 汇总本轮需要评估的连接（到期、计划补查、提示与登记复核）。
    def _collect_due(self, now):
        with self._lock:
            batch, self._read_complete = self._read_complete, {}
        batch.update(self._notice_recheck)
        self._notice_recheck.clear()
        deadlines = self._deadlines
        while deadlines and deadlines[0][0] <= now:
            _deadline, seq, connection = heappop(deadlines)
            slot = self._slots.get(connection)
            if slot is not None and slot.seq == seq:
                batch[connection] = slot.response
        budget = PARKED_RECHECK_BATCH_MAX_COUNT
        schedule = self._schedule
        while budget and schedule and schedule[0][0] <= now:
            _due, seq, key = heappop(schedule)
            source = self._sources.get(key)
            if source is None or source.due_seq != seq:
                continue
            budget -= 1
            self._recheck.add(key)
            self._reschedule(source, now)
        for key in self._recheck:
            source = self._sources.get(key)
            if source is not None:
                batch.update(source.connections)
        self._recheck.clear()
        return batch

    def _dispatch_ready(self, ready, now):
        while ready:
            owner = next(iter(ready))
            queue = ready[owner]
            response = queue[0]
            expired = response.deadline + self.server.request_queue_timeout <= now
            if ready is self._binding_ready:
                # 只有 reactor 增加在途数，此处满额即可拒绝本票，释放不必等队首工作完成。
                with self._lock:
                    expired = expired or self._binding_running >= self.resume_capacity
            if not self._take(response, running=not expired):
                break
            queue.popleft()
            del ready[owner]
            if queue:
                ready[owner] = queue
            # 截止后不给请求池积累债务。只有已选中的连接能写回或关闭。
            if expired:
                response.prefix.clear()
                self.server._reject_without_wait(response.connection, reason="HTTP_RESUME_UNAVAILABLE")
            else:
                self.server._resume_deferred_http(response)

    def _take(self, response, *, running):
        binding = getattr(response, "private_binding_delivery", False)
        with self._lock:
            if self._closing or self._waiting.get(response.connection) is not response:
                return False
            if running and not binding and self._running >= self.resume_capacity:
                return False
            del self._waiting[response.connection]
            if not running:
                self._release_locked(response.owner_id)
            elif binding:
                self._binding_running += 1
            else:
                self._running += 1
            return True

    # LLM: 恢复容量释放后自唤醒一次，让 reactor 继续派发就绪队列。
    # 函数用途: 记录一次恢复结束并归还名额。
    def finished(self, response):
        with self._lock:
            if not getattr(response, "private_binding_delivery", False):
                self._running -= 1
            else:
                self._binding_running -= 1
            self._release_locked(response.owner_id)
        self._poke()

    def track_binding_future(self, future):
        """关停时撤回仍在绑定队列等候的原 socket。运行中票据由自己的收尾归还。"""
        with self._lock:
            closing = self._closing
            if not closing:
                self._binding_futures.add(future)
        if closing:
            future.cancel()
        else:
            future.add_done_callback(self._forget_binding_future)

    def _forget_binding_future(self, future):
        with self._lock:
            self._binding_futures.discard(future)

    # LLM: 先在锁内领取全部停泊连接并归还名额，再唤醒并等待 reactor 与桥线程退出（有界）；selector、自唤醒 FD 与订阅
    #   只在 reactor 不再运行时关闭（本线程即 reactor、从未启动或已退出），否则由 reactor 自己的收尾关闭。
    #   T5A-10：领到的客户端连接等 reactor 退出（或等满上限）之后才关闭：reactor 还在对它 recv(MSG_PEEK) 或注销时
    #   关掉 FD，号可能已被别的线程复用。
    # 函数用途: 关闭停泊表，释放全部连接、线程、FD 与事件中心订阅。
    def close(self):
        with self._lock:
            self._closing = True
            bindings, self._binding_futures = self._binding_futures, set()
            waiting = tuple(self._waiting.values())
            self._waiting.clear()
            self._read_complete.clear()
            for response in waiting:
                self._release_locked(response.owner_id)
        # cancel() 同步调用归还名额的回调，必须在票据锁外执行。
        for future in bindings:
            future.cancel()
        self._bridge_stop = True
        self._hub_wake.set()
        self._poke()
        current = threading.current_thread()
        for thread in (self._thread, self._bridge):
            if thread is not None and thread is not current and thread.ident is not None:
                thread.join(PARKED_CLOSE_JOIN_SECONDS)
        self._release_reactor_resources()
        for response in waiting:
            if cancel := getattr(response.watch, "cancel_pending", None):
                cancel()
            response.prefix.clear()
            self.server.shutdown_request(response.connection)

    # LLM: 只在 reactor 不再运行时调用；写端在 _lock 内关闭，与 _poke 的发送互斥。selector.close 不关闭已登记的连接。
    # 函数用途: 幂等关闭 selector、自唤醒 socketpair 与全部 owner 订阅，清空 reactor 私有登记。
    def _release_reactor_resources(self):
        current = threading.current_thread()
        with self._startup_lock:
            reactor = self._thread
            # 并发启动的 reactor 仍在运行时不碰它的 selector；它看到关闭标记后由自己的收尾释放。
            if reactor is not None and reactor is not current and reactor.is_alive():
                return
            self._fds_closed = True
            with self._lock:
                selector, wake_r, wake_w = self._selector, self._wake_r, self._wake_w
                self._selector = self._wake_r = self._wake_w = None
                if wake_w is not None:
                    wake_w.close()
        owners = tuple(self._hub_owners.values())
        self._hub_owners.clear()
        for owner in owners:
            self._close_subscription(owner)
        self._slots.clear()
        self._binding_ready.clear()
        self._sources.clear()
        self._deadlines.clear()
        self._schedule.clear()
        self._recheck.clear()
        self._notice_recheck.clear()
        if selector is not None:
            selector.close()
        if wake_r is not None:
            wake_r.close()

    def counts(self):
        with self._lock:
            return len(self._waiting), self._running + self._binding_running
