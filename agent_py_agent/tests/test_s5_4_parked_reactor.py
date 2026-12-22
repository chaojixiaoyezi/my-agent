"""S5-4：停泊长轮询 reactor（selectors + 截止堆 + 分桶补查 + 事件中心 owner 提示）的状态机与交错测试。"""
from __future__ import annotations

import contextlib
import os
import selectors
import socket
import struct
import sys
import threading
import time
from collections import deque
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import http_lanes
from agent_py_agent.agent.gateway_parts.http_lanes import _DeferredHTTPResponses
from agent_py_agent.agent.gateway_parts.request_event_hub import RequestEventHub
from agent_py_agent.agent.observability import health_metrics as hm
from agent_py_agent.tests.support.slice_clock import slice_clock

try:
    import resource
except ImportError:  # 原生 Windows 没有 resource；只有千连接用例要调 RLIMIT_NOFILE，其余用例照常收集。
    resource = None

# 等待条件成立的上限秒数（只作失败兜底，正常路径由事件推进）。
_WAIT_SECONDS = 5.0


@pytest.fixture
def clock(monkeypatch):
    """reactor 与用例同看一只逻辑钟：截止和补查时刻只在用例推进时才到，先后不受机器快慢影响。

    select 的超时照旧是真实秒数，睡醒后按逻辑钟判断；条件一直不成立就由整条用例的超时判红。
    """
    return slice_clock(monkeypatch, http_lanes, sys.modules[__name__])


class _Box:
    """一个来源的可变 stamp；外部写者直接改它。"""

    def __init__(self):
        self.value = 0


class _Calls:
    """线程安全的调用记录。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.rows = []

    def add(self, row):
        with self._lock:
            self.rows.append(row)

    def count(self, predicate=lambda row: True):
        with self._lock:
            return sum(1 for row in self.rows if predicate(row))

    def snapshot(self):
        with self._lock:
            return list(self.rows)


class _Watch:
    """与 _NoticeWatch 同形：基线取于构造时，changed 只与自己的基线比较。"""

    def __init__(self, source, box, calls):
        self.source_key = source
        self._box = box
        self._calls = calls
        self._before = box.value

    def read_stamp(self):
        self._calls.add((self.source_key, time.monotonic()))
        return self._box.value

    def changed(self, stamp):
        return stamp != self._before


class _Server:
    """_DeferredHTTPResponses 依赖的最小服务端面：记录恢复、拒绝与关闭。"""

    def __init__(self, *, workers=8, outstanding=4096, queue_timeout=2.0, auto_finish=True):
        self.max_outstanding_requests = outstanding
        self.max_request_workers = workers
        self.request_queue_timeout = queue_timeout
        self._closing = threading.Event()
        self._request_drain_runtime = None
        self.auto_finish = auto_finish
        self.resumed = _Calls()
        self.rejected = _Calls()
        self.shut = _Calls()
        self.resume_event = threading.Event()
        self.deferred = None

    def _lane_birth(self):
        return contextlib.nullcontext()

    def shutdown_request(self, connection):
        self.shut.add(connection)
        with contextlib.suppress(OSError):
            connection.shutdown(socket.SHUT_WR)
        connection.close()

    def _resume_deferred_http(self, response):
        self.resumed.add((time.monotonic(), response))
        self.resume_event.set()
        if self.auto_finish:
            self.deferred.finished(response)

    def _reject_without_wait(self, connection, *, reason):
        self.rejected.add((time.monotonic(), reason, connection))
        connection.close()


@pytest.fixture
def harness():
    created = []

    def build(**options):
        server = _Server(**options)
        deferred = _DeferredHTTPResponses(server)
        server.deferred = deferred
        created.append((server, deferred))
        return server, deferred

    sockets = []
    yield SimpleNamespace(build=build, sockets=sockets)
    for server, deferred in created:
        server._closing.set()
        deferred.close()
    for sock in sockets:
        sock.close()


def _pair(harness):
    server_end, client_end = socket.socketpair()
    harness.sockets.extend((server_end, client_end))
    return server_end, client_end


def _response(connection, *, owner="owner-a", thread="thread-a", box=None, calls=None, seconds=30.0, hub=None,
              source=None):
    box = box if box is not None else _Box()
    calls = calls if calls is not None else _Calls()
    watch = _Watch(source if source is not None else f"src-{thread}", box, calls)
    return SimpleNamespace(connection=connection, client_address=("127.0.0.1", 0), prefix=bytearray(b"replay"),
                           owner_id=owner, scope_key=(thread, 0, 0, ""), watch=watch,
                           deadline=time.monotonic() + seconds, ready=False, hub=hub)


def _park(deferred, response):
    assert deferred.reserve(response)
    assert deferred.handoff(response, valid=True)
    return response


def _until(predicate, timeout=_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "条件未在限时内成立"
        time.sleep(0.002)


def _until_hinted(deferred, clock, predicate):
    """等条件成立；其间有待收的提示，就把时钟推到合并间隔结束的那一刻，除此之外一步不走。"""
    def check():
        if deferred._hint_pending:
            clock.now = max(clock.now, deferred._hint_after)
        return predicate()

    _until(check)


def _admitted(deferred, *responses):
    return all(response.connection in deferred._slots for response in responses)


def _wakes():
    return dict(hm.PARKED_WAKES.snapshot())


def _delta(before):
    after = _wakes()
    return {label: after.get(label, 0) - before.get(label, 0) for label in after
            if after.get(label, 0) != before.get(label, 0)}


def _hub():
    return RequestEventHub(ring_events=64, topic_capacity=64, subscribers_per_topic=8, idle_seconds=0)


def _open_fds():
    root = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    return len(os.listdir(root))


@pytest.mark.parametrize("abort", [False, True], ids=["fin", "rst"])
def test_client_disconnect_releases_parked_connection_within_one_cycle(harness, abort):
    server, deferred = harness.build()
    server_end, client_end = _pair(harness)
    response = _park(deferred, _response(server_end))
    _until(lambda: _admitted(deferred, response))
    before = _wakes()
    if abort:
        client_end.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    started = time.monotonic()
    client_end.close()
    _until(lambda: deferred.parked_count() == 0, timeout=1.0)
    assert time.monotonic() - started < 1.0
    assert server.shut.snapshot() == [server_end] and server.resumed.count() == 0
    delta = _delta(before)
    assert delta.get("disconnect") == 1 and "data" not in delta and "change" not in delta
    assert deferred.counts() == (0, 0) and deferred._total == 0 and not deferred._owners
    assert server_end not in deferred._slots
    # 释放前已注销：selector 里只剩自唤醒端。
    assert len(deferred._selector.get_map()) == 1


def test_released_fd_number_can_be_parked_again(harness):
    server, deferred = harness.build()
    server_end, client_end = _pair(harness)
    first = _park(deferred, _response(server_end, thread="first"))
    _until(lambda: _admitted(deferred, first))
    number = server_end.fileno()
    client_end.close()
    _until(lambda: deferred.parked_count() == 0 and server_end.fileno() == -1)
    # 最低可用 FD 规则下新连接通常复用同一编号；登记与注销成对时它必须正常停泊，而不是被当成断开释放。
    reused, _peer = _pair(harness)
    second = _park(deferred, _response(reused, thread="second"))
    _until(lambda: _admitted(deferred, second))
    assert deferred.parked_count() == 1 and server.shut.count(lambda conn: conn is reused) == 0
    if reused.fileno() == number:
        assert deferred._selector.get_map()[number].data is second


def test_hub_hint_wakes_only_that_owners_connections_fast(harness, monkeypatch, clock):
    # 计划补查推到三十年后（分桶相位随机，60 秒的周期也可能下一秒就到），时钟也不走，证明唤醒只来自提示。
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 1e9)
    selects = _Calls()
    monkeypatch.setattr(_CountingSelector, "timeouts", selects)
    monkeypatch.setattr(selectors, "DefaultSelector", _CountingSelector)
    hub = _hub()
    server, deferred = harness.build()
    box_a, box_b, calls = _Box(), _Box(), _Calls()
    a = _park(deferred, _response(_pair(harness)[0], owner="owner-a", thread="ta", box=box_a, calls=calls, hub=hub))
    b = _park(deferred, _response(_pair(harness)[0], owner="owner-b", thread="tb", box=box_b, calls=calls, hub=hub))
    _until(lambda: _admitted(deferred, a, b) and calls.count() == 2)
    assert deferred._bridge is not None and deferred._bridge.is_alive()
    # 订阅建立时的空提示收集结束、reactor 睡进一次几十秒的 select 之后再计数：接下来马上恢复，只能是提示把它叫醒的。
    _until_hinted(deferred, clock,
                  lambda: not deferred._hint_pending and (selects.snapshot()[-1][1] or 0) > _WAIT_SECONDS)
    reads_b = calls.count(lambda row: row[0] == "src-tb")
    before = _wakes()
    box_a.value += 1
    hub.publish(("notice", "owner-a"), "message", "", {})
    _until_hinted(deferred, clock, server.resume_event.is_set)
    assert [row[1] for row in server.resumed.snapshot()] == [a]
    assert calls.count(lambda row: row[0] == "src-tb") == reads_b
    assert a.connection.fileno() not in deferred._selector.get_map()
    assert deferred.parked_count() == 1 and b.connection in deferred._slots
    assert _delta(before).get("change") == 1
    # 另一个 owner 的提示只复核它自己的来源，没有变化就留在停泊。
    reads_a = calls.count(lambda row: row[0] == "src-ta")
    hub.publish(("notice", "owner-b"), "message", "", {})
    _until_hinted(deferred, clock, lambda: calls.count(lambda row: row[0] == "src-tb") == reads_b + 1)
    assert calls.count(lambda row: row[0] == "src-ta") == reads_a
    assert deferred.parked_count() == 1 and server.resumed.count() == 1


def test_hub_off_external_write_is_seen_on_the_tick_never_earlier(harness, clock):
    server, deferred = harness.build()
    box, calls = _Box(), _Calls()
    response = _park(deferred, _response(_pair(harness)[0], box=box, calls=calls))
    tick = http_lanes.PARKED_RECHECK_TICK_SECONDS
    _until(lambda: _admitted(deferred, response) and calls.count() == 1)
    # 登记复核之后只按节拍补查：时钟每走一拍恰好多读一次，不走就一次也不多。
    for ticks in range(1, 4):
        time.sleep(2 * tick)
        assert calls.count() == ticks
        clock.now += tick
        _until(lambda: calls.count() == ticks + 1)
    box.value += 1
    assert not server.resume_event.wait(2 * tick) and calls.count() == 4
    clock.now += tick
    server.resume_event.wait()
    assert response.ready and deferred.parked_count() == 0


def test_hub_on_external_write_waits_for_the_owner_bucket(harness, monkeypatch, clock):
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 0.5)
    hub = _hub()
    server, deferred = harness.build()
    box, calls = _Box(), _Calls()
    response = _park(deferred, _response(_pair(harness)[0], box=box, calls=calls, hub=hub))
    _until_hinted(deferred, clock,
                  lambda: _admitted(deferred, response) and calls.count() >= 1 and not deferred._hint_pending)
    settled = calls.count()
    # 时钟每走满一个周期恰好补查一次；周期内的分桶时刻之前不读。
    for periods in range(1, 3):
        clock.now += 0.5
        _until(lambda: calls.count() == settled + periods)
    box.value += 1  # 外部写者：没有任何提示。
    assert not server.resume_event.wait(0.3) and calls.count() == settled + 2
    clock.now += 0.5
    server.resume_event.wait()
    assert response.ready


def test_deadlines_expire_in_order_and_expired_resume_is_rejected(harness, monkeypatch, clock):
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 60.0)
    hub = _hub()
    server, deferred = harness.build(workers=4, queue_timeout=0.2, auto_finish=False)
    assert deferred.resume_capacity == 1
    late = _park(deferred, _response(_pair(harness)[0], thread="t3", seconds=0.30, hub=hub))
    early = _park(deferred, _response(_pair(harness)[0], thread="t1", seconds=0.10, hub=hub))
    middle = _park(deferred, _response(_pair(harness)[0], thread="t2", seconds=0.20, hub=hub))
    before = _wakes()
    _until(lambda: _admitted(deferred, late, early, middle))
    # 第一个到期者占住唯一的恢复名额；其余就绪后被名额挡住，到 deadline + 排队时限时按原过期路径拒绝。
    for done, (resumed, rejected_count) in ((0.11, (1, 0)), (0.31, (1, 0)), (0.41, (1, 1)), (0.51, (1, 2))):
        clock.now = early.deadline - 0.10 + done
        _until(lambda: (server.resumed.count(), server.rejected.count()) == (resumed, rejected_count))
    assert [row[1] for row in server.resumed.snapshot()] == [early]
    rejected = server.rejected.snapshot()
    assert [row[2] for row in rejected] == [middle.connection, late.connection]
    assert all(row[1] == "HTTP_RESUME_UNAVAILABLE" for row in rejected)
    for (at, _reason, _conn), item in zip(rejected, (middle, late)):
        assert at >= item.deadline + 0.2 - 0.01
    assert _delta(before).get("timeout") == 3
    assert deferred.counts() == (0, 1)
    deferred.finished(early)
    assert deferred.counts() == (0, 0) and deferred._total == 0


def test_dispatch_keeps_owner_round_robin_and_resume_capacity(harness):
    server, deferred = harness.build(workers=8, auto_finish=False)
    assert deferred.resume_capacity == 2
    rows = []
    for owner, count_ in (("a", 3), ("b", 1)):
        for index in range(count_):
            response = _response(_pair(harness)[0], owner=owner, thread=f"{owner}{index}")
            assert deferred.reserve(response)
            with deferred._lock:
                deferred._waiting[response.connection] = response
            rows.append(response)
    a1, a2, a3, b1 = rows
    ready = {"a": deque([a1, a2, a3]), "b": deque([b1])}
    deferred._dispatch_ready(ready, time.monotonic())
    assert [row[1] for row in server.resumed.snapshot()] == [a1, b1]
    assert list(ready) == ["a"] and list(ready["a"]) == [a2, a3]
    deferred.finished(a1)
    deferred._dispatch_ready(ready, time.monotonic())
    assert [row[1] for row in server.resumed.snapshot()] == [a1, b1, a2]
    assert deferred.counts() == (1, 2)


def test_client_bytes_while_parked_resume_early_without_consuming_them(harness):
    server, deferred = harness.build()
    server_end, client_end = _pair(harness)
    calls = _Calls()
    response = _park(deferred, _response(server_end, calls=calls))
    _until(lambda: _admitted(deferred, response) and calls.count() >= 1)
    before = _wakes()
    started = time.monotonic()
    client_end.sendall(b"GET /next HTTP/1.1\r\n\r\n")
    assert server.resume_event.wait(_WAIT_SECONDS)
    assert server.resumed.snapshot()[0][0] - started < 0.5
    delta = _delta(before)
    assert delta.get("data") == 1 and "disconnect" not in delta and "change" not in delta
    assert server.shut.count() == 0 and response.ready
    # 转为就绪即注销，水平触发的读就绪不会让 reactor 空转。
    assert len(deferred._selector.get_map()) == 1
    # 新字节原样留在内核缓冲，由恢复后的 Connection: close 应答收尾，不被 reactor 吞掉。
    server_end.setblocking(False)
    assert server_end.recv(64, socket.MSG_PEEK).startswith(b"GET /next")


def test_close_releases_connections_threads_subscriptions_and_reactor_fds(harness):
    hub = _hub()
    server, deferred = harness.build()
    pairs = [_pair(harness) for _ in range(3)]
    baseline = _open_fds()
    parked = [_park(deferred, _response(pairs[index][0], owner=f"o{index}", thread=f"t{index}",
                                        hub=hub if index else None)) for index in range(3)]
    _until(lambda: _admitted(deferred, *parked) and len(deferred._hub_owners) == 2)
    reactor, bridge = deferred._thread, deferred._bridge
    assert reactor.name == "gateway-http-parked" and bridge.name == "gateway-http-parked-hub"
    # selector 加自唤醒 socketpair 恰好三个 FD。
    assert _open_fds() == baseline + 3
    deferred.close()
    assert not reactor.is_alive() and not bridge.is_alive()
    assert deferred.counts() == (0, 0) and deferred._total == 0 and not deferred._owners
    assert all(item.connection.fileno() == -1 for item in parked)
    assert deferred._selector is None and deferred._wake_r is None and deferred._wake_w is None
    assert not deferred._hub_owners and not deferred._slots
    # 三个停泊连接与 reactor 的三个 FD 都已关闭。
    assert _open_fds() == baseline - 3
    # 关闭后再停泊被拒，不会重新创建 FD。
    late = _response(_pair(harness)[0])
    assert not deferred.reserve(late)
    assert deferred._selector is None


class _CountingSelector(selectors.DefaultSelector):
    timeouts = None

    def select(self, timeout=None):
        if type(self).timeouts is not None:
            type(self).timeouts.add((time.monotonic(), timeout))
        return super().select(timeout)


@pytest.fixture
def fd_room():
    if resource is None:
        pytest.skip("没有 resource 模块（原生 Windows），无法调 RLIMIT_NOFILE")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 2 * 1000 + 512
    if hard != resource.RLIM_INFINITY and hard < target:
        pytest.skip(f"硬限 {hard} 放不下 1000 对 socketpair")
    if soft != resource.RLIM_INFINITY and soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.parametrize("mode", ["hub-off-shared-sources", "hub-on-distinct-sources"])
def test_thousand_idle_parked_connections_do_no_per_connection_work(harness, monkeypatch, fd_room, mode):
    selects = _Calls()
    monkeypatch.setattr(_CountingSelector, "timeouts", selects)
    monkeypatch.setattr(selectors, "DefaultSelector", _CountingSelector)
    probes = _Calls()
    original_getsockopt = socket.socket.getsockopt
    original_recv = socket.socket.recv

    def counting_getsockopt(self, *args):
        probes.add(("getsockopt", threading.current_thread().name))
        return original_getsockopt(self, *args)

    def counting_recv(self, *args):
        probes.add(("recv", threading.current_thread().name))
        return original_recv(self, *args)

    hub = _hub() if mode.startswith("hub-on") else None
    server, deferred = harness.build()
    calls = _Calls()
    boxes = {}
    parked = []
    for index in range(1000):
        source = f"s{index % 10}" if hub is None else f"s{index}"
        box = boxes.setdefault(source, _Box())
        # 去重键是 (owner, 线程, watch 来源)：共享来源模式下同一来源只属于一个 owner。
        owner = f"o{index % 10}" if hub is None else f"o{index % 50}"
        parked.append(_park(deferred, _response(_pair(harness)[0], owner=owner, thread=source, box=box,
                                                calls=calls, hub=hub, source=source)))
    _until(lambda: _admitted(deferred, *parked), timeout=20)
    sources = len(boxes)
    # 登记复核全部完成后开始空闲窗口。
    _until(lambda: len({row[0] for row in calls.snapshot()}) == sources, timeout=20)
    monkeypatch.setattr(socket.socket, "getsockopt", counting_getsockopt)
    monkeypatch.setattr(socket.socket, "recv", counting_recv)
    window = 1.0
    start_reads, start_selects = calls.count(), selects.count()
    time.sleep(window)
    reads = calls.count() - start_reads
    wakeups = selects.count() - start_selects
    assert probes.count(lambda row: row[1].startswith("gateway-http-parked")) == 0
    tick = http_lanes.PARKED_RECHECK_TICK_SECONDS
    if hub is None:
        # 10 个来源每拍各读一次；与 1000 条连接无关。
        assert reads <= sources * (window / tick + 2), reads
    else:
        # 1000 个来源按 2 秒周期分桶：一秒窗口内每个来源至多一次，远低于每拍全扫的 8000 次。
        assert reads <= sources * (window / http_lanes.PARKED_RECHECK_PERIOD_SECONDS) * 1.3 + 64, reads
    assert wakeups <= window / tick * 2 + 4, wakeups
    # 截止都在 30 秒外：每次 select 的超时由下一个补查时刻决定，不超过一拍（分批续做时为 0）。
    idle = [timeout for at, timeout in selects.snapshot()[start_selects:]]
    assert all(timeout is not None and timeout <= tick + 1e-6 for timeout in idle), idle[:10]
    assert deferred.parked_count() == 1000 and server.resumed.count() == 0


def test_select_timeout_follows_deadline_then_blocks_forever_when_empty(harness, monkeypatch, clock):
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 1e9)
    selects = _Calls()
    monkeypatch.setattr(_CountingSelector, "timeouts", selects)
    monkeypatch.setattr(selectors, "DefaultSelector", _CountingSelector)
    hub = _hub()
    server, deferred = harness.build()
    response = _park(deferred, _response(_pair(harness)[0], seconds=0.4, hub=hub))
    # 有提示订阅的来源补查在三十年后，等待只由 0.4 秒的截止驱动：超时恰好是离截止还剩的时间，按节拍补查时不会超过一拍。
    _until_hinted(deferred, clock,
                  lambda: selects.snapshot()[-1][1] == pytest.approx(response.deadline - clock.now))
    assert selects.snapshot()[-1][1] > http_lanes.PARKED_RECHECK_TICK_SECONDS and not server.resumed.count()
    clock.now += 0.4
    server.resume_event.wait()
    assert server.resumed.snapshot()[0][0] >= response.deadline
    # 最后一条连接离开后只剩订阅保留期这一个到期点，它也过了就再没有要等的时刻。
    _until(lambda: deferred._hub_idle)
    clock.now += http_lanes.PARKED_HUB_LINGER_SECONDS
    _until_hinted(deferred, clock, lambda: selects.snapshot()[-1][1] is None)
    assert deferred.parked_count() == 0


def test_handoff_racing_close_releases_exactly_once(harness):
    server, deferred = harness.build()
    keeper = _park(deferred, _response(_pair(harness)[0], thread="keeper"))
    _until(lambda: _admitted(deferred, keeper))
    response = _response(_pair(harness)[0], thread="racer")
    assert deferred.reserve(response)
    inserted, release = threading.Barrier(2), threading.Barrier(2)
    original_poke = deferred._poke

    def poke(**kwargs):
        if threading.current_thread().name == "handoff-racer":
            inserted.wait(_WAIT_SECONDS)
            release.wait(_WAIT_SECONDS)
        return original_poke(**kwargs)

    deferred._poke = poke
    results = []
    racer = threading.Thread(target=lambda: results.append(deferred.handoff(response, valid=True)),
                             name="handoff-racer")
    racer.start()
    inserted.wait(_WAIT_SECONDS)
    closer = threading.Thread(target=deferred.close)
    closer.start()
    _until(lambda: deferred._closing)
    release.wait(_WAIT_SECONDS)
    racer.join(_WAIT_SECONDS)
    closer.join(_WAIT_SECONDS)
    assert results == [True]
    assert server.shut.count(lambda conn: conn is response.connection) == 1
    assert server.shut.count(lambda conn: conn is keeper.connection) == 1
    assert deferred.counts() == (0, 0) and deferred._total == 0 and not deferred._owners
    assert not deferred._thread.is_alive() and deferred._selector is None
    # 关闭之后到达的移交立即归还名额。
    late = _response(_pair(harness)[0], thread="late")
    with deferred._lock:
        deferred._owners[late.owner_id] = 1
        deferred._total += 1
    assert deferred.handoff(late, valid=True) is False
    assert deferred._total == 0 and not deferred._owners


@pytest.mark.parametrize("moment", ["before-subscribe", "after-subscribe"])
def test_write_between_baseline_and_subscription_is_not_lost(harness, monkeypatch, moment):
    # 计划补查推到很远；只有“先订阅、再复核”能及时发现基线之后的写入。
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 60.0)
    hub = _hub()
    server, deferred = harness.build()
    box, calls = _Box(), _Calls()
    response = _response(_pair(harness)[0], box=box, calls=calls, hub=hub)  # 基线在此取得
    subscribe = hub.subscribe
    marks = {}

    def racing_subscribe(topic, after_seq=None, *, wake_event=None):
        if moment == "before-subscribe":
            box.value += 1
            hub.publish(topic, "chunk", "req-1", {})  # 尚无订阅者：这条提示必然丢失
        subscription = subscribe(topic, after_seq, wake_event=wake_event)
        if moment == "after-subscribe":
            box.value += 1
            hub.publish(topic, "chunk", "req-1", {})
        marks["changed_at"] = time.monotonic()
        return subscription

    hub.subscribe = racing_subscribe
    _park(deferred, response)
    assert server.resume_event.wait(_WAIT_SECONDS)
    assert server.resumed.snapshot()[0][0] - marks["changed_at"] < 0.1
    # 登记复核与提示落在同一来源上：恰好恢复一次，来源随即离开停泊，后续提示不再读 stamp。
    _until(lambda: not deferred._hint_pending)
    assert server.resumed.count() == 1 and deferred.parked_count() == 0
    assert calls.count() == 1


def test_finish_racing_a_blocked_wake_still_dispatches(harness, monkeypatch):
    # 两条连接都由截止转为就绪，不发任何提示；计划补查在 60 秒外。名额释放后唯一能叫醒 reactor 的只有 finished()。
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 60.0)
    hub = _hub()
    server, deferred = harness.build(workers=4, queue_timeout=30.0, auto_finish=False)
    blocked, proceed = threading.Barrier(2), threading.Barrier(2)
    first = _response(_pair(harness)[0], owner="o1", thread="t1", seconds=0.1, hub=hub)
    second = _response(_pair(harness)[0], owner="o2", thread="t2", seconds=0.3, hub=hub)
    original_take = deferred._take

    def take(item, *, running):
        taken = original_take(item, running=running)
        if not taken and running and item is second:
            blocked.wait(_WAIT_SECONDS)
            proceed.wait(_WAIT_SECONDS)
        return taken

    deferred._take = take
    _park(deferred, first)
    _park(deferred, second)
    blocked.wait(_WAIT_SECONDS)  # reactor 正因名额已满放弃派发 second
    assert [row[1] for row in server.resumed.snapshot()] == [first]
    deferred.finished(first)     # 名额释放与这次放弃交错
    finished_at = time.monotonic()
    proceed.wait(_WAIT_SECONDS)
    _until(lambda: server.resumed.count() == 2, timeout=1.0)
    assert server.resumed.snapshot()[1][1] is second
    assert server.resumed.snapshot()[1][0] - finished_at < 0.5
    assert server.rejected.count() == 0


@pytest.mark.skipif(sys.platform == "win32", reason="依赖 /dev/fd 计数")
def test_reactor_fds_are_created_once_lazily(harness):
    baseline = _open_fds()
    server, deferred = harness.build()
    assert deferred._selector is None and _open_fds() == baseline
    first = _park(deferred, _response(_pair(harness)[0], thread="one"))
    second = _park(deferred, _response(_pair(harness)[0], thread="two"))
    _until(lambda: _admitted(deferred, first, second))
    selector = deferred._selector
    third = _park(deferred, _response(_pair(harness)[0], thread="three"))
    _until(lambda: _admitted(deferred, third))
    assert deferred._selector is selector
    # 三对 socketpair 加 reactor 的三个 FD。
    assert _open_fds() == baseline + 6 + 3
