"""真实回环连接验证就绪分类、独立容量、排队过期及票据交错。"""
from __future__ import annotations

import http.client
import json
import math
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import Future
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import bounded_http_server, http_lanes
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.http_lanes import (
    HTTP_CONTROL_PEEK_BYTES,
    HTTP_CONTROL_ROUTES,
    _LaneTicket,
    classify_peeked_request,
    http_lane_status,
)
from agent_py_agent.agent.gateway_parts.http_routes import (
    GATEWAY_HTTP_ROUTES,
    match_gateway_http_route,
)
from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver


class TinyServer(GatewayBoundedHTTPServer):
    max_request_workers = 2
    max_outstanding_requests = 4
    request_socket_timeout = 0.5
    request_queue_timeout = 0.3


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def do_GET(self):
        self.server.handled.set()
        self.send_response(200)
        self.send_header('Content-Length', '2')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(b'{}')

    def do_POST(self):
        if self.path == '/ask':
            with self.server.test_lock:
                self.server.started += 1
            # 保持执行槽被占用，直到用例或夹具明确释放。
            self.server.release.wait()
        self.do_GET()


def eventually(predicate, timeout=1):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, '等待真实资源状态收敛超时'
        time.sleep(0.005)


@pytest.fixture
def server():
    result = TinyServer(('127.0.0.1', 0), Handler, control_lane_workers=2,
        pending_connection_limit=TinyServer.max_request_workers + 8)
    result.release = threading.Event()
    result.handled = threading.Event()
    result.test_lock = threading.Lock()
    result.started = 0
    thread = threading.Thread(target=result.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        yield result
    finally:
        result.release.set()
        result.shutdown()
        result.server_close()
        thread.join(1)
        assert not thread.is_alive()
        assert not result._lanes.shards[0].thread.is_alive()


def connect(server, data=None):
    client = socket.create_connection(server.server_address, timeout=1)
    if data is not None:
        client.sendall(data)
    return client


def request(server, method='GET', path='/status'):
    return connect(server, f'{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n'.encode())


def response(client):
    chunks = []
    while True:
        try:
            chunk = client.recv(4096)
        except ConnectionResetError:
            assert chunks
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b''.join(chunks)


def test_status_has_independent_workers_and_outstanding_slots(server):
    clients = [request(server, 'POST', '/ask') for _ in range(server.max_request_workers)]
    try:
        eventually(lambda: server.started == server.max_request_workers)
        clients.extend(request(server, 'POST', '/ask') for _ in range(2))
        eventually(lambda: server._request_slots._value == 0)
        start = time.monotonic()
        with request(server) as status:
            assert b'200 OK' in response(status)
        assert time.monotonic() - start < 1
        assert server.started == server.max_request_workers
        assert server._lanes._control_executor is not server._request_executor
        assert all(t.daemon for t in server._lanes._control_executor._threads)
    finally:
        server.release.set()
        for client in clients:
            client.close()
    eventually(lambda: server._request_slots._value == server.max_outstanding_requests)


def test_idle_connections_use_no_workers_and_expire_silently(server):
    clients = [connect(server) for _ in range(server.max_request_workers + 5)]
    try:
        eventually(lambda: len(server._lanes.shards[0].pending) == len(clients))
        assert not server._request_executor._threads
        assert server._request_slots._value == server.max_outstanding_requests
        with request(server) as status:
            assert b'200 OK' in response(status)
        server.release.set()
        with request(server, 'POST', '/ask') as ask:
            assert b'200 OK' in response(ask)
        for client in clients:
            assert client.recv(1) == b''
        eventually(lambda: not server._lanes.shards[0].pending)
        assert server._request_slots._value == server.max_outstanding_requests
    finally:
        for client in clients:
            client.close()


def test_eof_does_not_submit_or_take_a_slot(server):
    client = connect(server)
    client.shutdown(socket.SHUT_WR)
    assert client.recv(1) == b''
    client.close()
    assert not server._request_executor._threads
    assert server._request_slots._value == server.max_outstanding_requests


def test_partial_first_line_waits_without_worker_and_preserves_bytes(server):
    with connect(server, b'GET /sta') as client:
        eventually(lambda: any(item.prefix for item in server._lanes.shards[0].pending.copy().values()))
        assert server._request_slots._value == server.max_outstanding_requests
        assert not server._request_executor._threads
        assert not server._lanes._control_executor._threads
        client.sendall(b'tus HTTP/1.1\r\nHost: localhost\r\n\r\n')
        assert b'200 OK' in response(client)
    eventually(lambda: server._request_slots._value == server.max_outstanding_requests)


def test_queued_request_expires_while_workers_remain_blocked(server):
    clients = [request(server, 'POST', '/ask') for _ in range(server.max_request_workers)]
    try:
        eventually(lambda: server.started == server.max_request_workers)
        start = time.monotonic()
        host, port = server.server_address
        endpoint = f"http://{host}:{port}"
        wire = NetworkGatewayObserver(SimpleNamespace(
            config=SimpleNamespace(gateway_request_timeout=2),
            gateway_request_identity=lambda: {"user_id": "receipt-owner", "channel": "feishu"},
            gateway_network_headers=lambda: {},
        ), endpoint)
        status, payload = wire.request_json("POST", "/ask", {"prompt": "preserve original identity"})
        assert status == 503 and payload["error_code"] == "GATEWAY_HTTP_BUSY"
        assert payload["reason_code"] == "HTTP_QUEUE_EXPIRED"
        assert payload["effect_outcome"] == "not_started"
        assert time.monotonic() - start < server.request_queue_timeout + 0.5
        queued = urllib.request.Request(f"{endpoint}/ask", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(queued, timeout=2)
        with rejected.value as response:
            assert response.code == 503
            retry_after = response.getheader("Retry-After")
            assert retry_after == "1"
            raw_payload = json.load(response)
        assert "retry_after" not in raw_payload
        assert payload == {**raw_payload, "retry_after": retry_after}
        assert not server.release.is_set()
        assert server.started == server.max_request_workers
    finally:
        server.release.set()
        for client in clients:
            client.close()
    eventually(lambda: server._request_slots._value == server.max_outstanding_requests)


@pytest.mark.parametrize('winner, reserved', [('worker', False), ('expiry', False), ('worker', True), ('expiry', True)],
                         ids=['worker', 'expiry', 'ready-worker', 'ready-expiry'])
def test_expiry_worker_cas_has_one_owner_close_and_slot_release(server, monkeypatch, winner, reserved):
    blocker = request(server, 'POST', '/ask') if reserved else None
    if blocker is not None:
        eventually(lambda: server.started == 1)
    worker_entered, expiry_entered = threading.Event(), threading.Event()
    worker_go, expiry_go = threading.Event(), threading.Event()
    running, expired = _LaneTicket.claim_running, _LaneTicket.claim_expired
    tickets, closes = [], Counter()
    shutdown = server.shutdown_request

    def claim_running(ticket):
        tickets.append(ticket)
        worker_entered.set()
        assert worker_go.wait(2)
        return running(ticket)

    def claim_expired(ticket):
        expiry_entered.set()
        assert expiry_go.wait(2)
        return expired(ticket)

    def close(sock):
        closes[sock] += 1
        shutdown(sock)

    monkeypatch.setattr(_LaneTicket, 'claim_running', claim_running)
    monkeypatch.setattr(_LaneTicket, 'claim_expired', claim_expired)
    monkeypatch.setattr(server, 'shutdown_request', close)
    try:
        with request(server, 'GET', '/ordinary') as client:
            assert worker_entered.wait(1)
            assert expiry_entered.wait(1)
            (worker_go if winner == 'worker' else expiry_go).set()
            payload = response(client)
            assert (b'200 OK' in payload) is (winner == 'worker')
            assert (b'GATEWAY_HTTP_BUSY' in payload) is (winner == 'expiry')
            assert server.handled.is_set() is (winner == 'worker')
    finally:
        worker_go.set()
        expiry_go.set()
        if blocker is not None:
            server.release.set()
            blocker.close()
    eventually(lambda: server._request_slots._value == server.max_outstanding_requests)
    assert len(tickets) == 1
    assert tickets[0].executor is server._request_executor
    assert closes[tickets[0].request] == 1
    assert tickets[0].state == 'DONE'


def test_pending_limit_rejects_without_consuming_a_worker(server):
    server._lanes.pending_limit = 1
    server._lanes._pending_slots = threading.BoundedSemaphore(1)
    with connect(server) as idle:
        eventually(lambda: len(server._lanes.shards[0].pending) == 1)
        start = time.monotonic()
        with connect(server) as excess:
            assert b'GATEWAY_HTTP_BUSY' in response(excess)
        assert time.monotonic() - start < server.request_socket_timeout
        assert not server._request_executor._threads
        assert idle.recv(1) == b''


def test_zero_workers_preserves_legacy_path(monkeypatch):
    result = TinyServer(('127.0.0.1', 0), Handler, control_lane_workers=0)
    handled = threading.Event()
    client, accepted = socket.socketpair()
    monkeypatch.setattr(result, 'finish_request', lambda _sock, _addr: handled.set())
    try:
        assert result._lanes is None
        result.process_request(accepted, ('127.0.0.1', 1))
        assert handled.wait(1)
        client.settimeout(1)
        assert client.recv(1) == b''
        eventually(lambda: result._request_slots._value == result.max_outstanding_requests)
    finally:
        client.close()
        accepted.close()
        result.server_close()


def test_classification_matches_runtime_route_table():
    expected = frozenset({('GET', '/status'), ('GET', '/metrics'), ('GET', '/control-status/*'),
        ('POST', '/control'), ('POST', '/client/agent-stop'), ('POST', '/client/agent-guidance'),
        ('POST', '/client/agent-permission'), ('POST', '/stop'), ('POST', '/client/turn-stop'),
        ('GET', '/portal-auth/status'), ('POST', '/portal-auth/verify-password'), ('POST', '/portal-auth/introspect')})
    assert expected == HTTP_CONTROL_ROUTES
    callbacks = frozenset({('POST', '/plugin-host/query'), ('POST', '/plugin-host/v2/call')})
    assert callbacks == http_lanes.HTTP_CALLBACK_LANE_ROUTES
    for method, routes in GATEWAY_HTTP_ROUTES.items():
        for route in routes:
            path = route.template.replace('*', 'sample')
            assert match_gateway_http_route(method, path) is route
            lane = ('control' if (method, route.template) in expected
                    else 'callback' if (method, route.template) in callbacks else 'general')
            assert classify_peeked_request(f'{method} {path}?q=1 HTTP/1.1\r\n'.encode()) == lane
    for raw, lane in [(b'', 'eof'), (b'GET /status', 'general'), (b'\xff /status HTTP/1.1\n', 'general'),
            (b'GET  /status HTTP/1.1\n', 'general'), (b'GET /new-route HTTP/1.1\n', 'general'),
            (b'GET /status HTTP/1.1 extra\n', 'general'),
            (b'GET /status?' + b'x' * HTTP_CONTROL_PEEK_BYTES + b' HTTP/1.1\n', 'general')]:
        assert classify_peeked_request(raw) == lane


def test_repeated_expiry_removes_cancelled_executor_work_items(server):
    clients = [request(server, 'POST', '/ask') for _ in range(server.max_request_workers)]
    try:
        eventually(lambda: server.started == server.max_request_workers)
        for _ in range(3):
            with request(server, 'POST', '/ask') as queued:
                assert b'GATEWAY_HTTP_BUSY' in response(queued)
            eventually(lambda: server._request_slots._value == server.max_outstanding_requests - server.max_request_workers)
            assert server._request_executor._work_queue.qsize() == 0
        assert server.started == server.max_request_workers
        assert not server.release.is_set()
    finally:
        server.release.set()
        for client in clients:
            client.close()


@pytest.mark.parametrize('boundary', ['before', 'at', 'after'])
def test_worker_checks_expiry_when_selector_has_not_swept(server, monkeypatch, boundary):
    # 接受、worker和selector共享同一单调时钟；不能用sleep推断Windows粗时钟已经越过截止。
    clock = [1000.0]
    timer = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(http_lanes, 'time', timer)
    monkeypatch.setattr(bounded_http_server, 'time', timer)
    tickets = []
    worker_entered, selector_paused = threading.Event(), threading.Event()
    worker_go, selector_go = threading.Event(), threading.Event()
    shard = server._lanes.shards[0]
    run, expire = server._lanes._run_ticket, shard._expire_due

    def delay_worker(ticket):
        tickets.append(ticket)
        worker_entered.set()
        assert worker_go.wait(2)
        run(ticket)

    def delay_expiry(now):
        if worker_entered.is_set():
            selector_paused.set()
            assert selector_go.wait(2)
        return expire(now)

    monkeypatch.setattr(server._lanes, '_run_ticket', delay_worker)
    monkeypatch.setattr(shard, '_expire_due', delay_expiry)
    try:
        with request(server, 'GET', '/ordinary') as client:
            assert worker_entered.wait(1)
            assert selector_paused.wait(1)
            assert len(tickets) == 1
            deadline = tickets[0].enqueued_at + server._lanes.queue_timeout_seconds
            clock[0] = (math.nextafter(deadline, -math.inf) if boundary == 'before' else
                        math.nextafter(deadline, math.inf) if boundary == 'after' else deadline)
            worker_go.set()
            payload = response(client)
            assert (b'GATEWAY_HTTP_BUSY' in payload) is (boundary != 'before')
            assert (b'200 OK' in payload) is (boundary == 'before')
            assert server.handled.is_set() is (boundary == 'before')
            assert not selector_go.is_set(), '响应必须由worker裁决，selector仍未获准sweep'
    finally:
        worker_go.set()
        selector_go.set()
    eventually(lambda: server._request_slots._value == server.max_outstanding_requests)


@pytest.mark.parametrize('boundary', ['before', 'at', 'after'])
def test_fallback_worker_uses_the_same_absolute_deadline(server, monkeypatch, boundary):
    accepted_at = 1000.0
    deadline = accepted_at + server.request_queue_timeout
    now = (math.nextafter(deadline, -math.inf) if boundary == 'before' else
           math.nextafter(deadline, math.inf) if boundary == 'after' else deadline)
    monkeypatch.setattr(bounded_http_server, 'time', SimpleNamespace(monotonic=lambda: now))
    client, accepted = socket.socketpair()
    with client, accepted:
        client.settimeout(1)
        client.sendall(b'GET /ordinary HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
        server._process_request_worker(accepted, ('127.0.0.1', 1), accepted_at)
        payload = response(client)
    assert (b'GATEWAY_HTTP_BUSY' in payload) is (boundary != 'before')
    assert (b'200 OK' in payload) is (boundary == 'before')
    assert server.handled.is_set() is (boundary == 'before')


def test_dead_selector_closes_admission_after_recoverable_worker_failure(server, monkeypatch):
    router = server._lanes
    shard = router.shards[0]
    select = shard._selector.select
    fail_selector = threading.Event()
    selector_error = OSError('readiness_selector_unavailable')
    selector_failures = []
    submitted = []
    excepthook = threading.excepthook

    def submit_failure(_fn, ticket):
        submitted.append((ticket, server._request_slots._value))
        raise RuntimeError('submit_unavailable')

    def select_with_failure(timeout):
        if fail_selector.is_set():
            raise selector_error
        return select(timeout)

    def record_selector_failure(args):
        if args.thread is shard.thread:
            selector_failures.append(args.exc_value)
        else:
            excepthook(args)

    monkeypatch.setattr(threading, 'excepthook', record_selector_failure)
    monkeypatch.setattr(shard._selector, 'select', select_with_failure)
    with monkeypatch.context() as patch:
        patch.setattr(server._request_executor, 'submit', submit_failure)
        with request(server, 'GET', '/ordinary') as client:
            payload = response(client)
        assert b'GATEWAY_HTTP_BUSY' in payload
        assert b'HTTP_WORKER_UNAVAILABLE' in payload
    [(ticket, slots_at_submit)] = submitted
    assert slots_at_submit == server.max_outstanding_requests - 1
    assert server._request_slots._value == server.max_outstanding_requests
    eventually(lambda: ticket.request.fileno() == -1)
    assert not server.handled.is_set()
    assert shard.thread.is_alive() and not router._closing.is_set()

    # 可恢复的提交失败由原车道退票，单独向真实 readiness reactor 投递致命故障。
    fail_selector.set()
    shard.wake()
    eventually(lambda: not shard.thread.is_alive())
    assert selector_failures == [selector_error]
    assert router._closing.is_set()
    assert not shard.incoming and not shard.pending and not shard.queued
    assert shard.wake_read.fileno() == shard.wake_write.fileno() == -1
    with connect(server) as later:
        payload = response(later)
    assert b'GATEWAY_HTTP_BUSY' in payload
    assert b'HTTP_LISTENER_CLOSING' in payload
    assert server._request_slots._value == server.max_outstanding_requests
    assert not server.handled.is_set()


def test_enqueue_then_thread_creation_failure_never_enters_handler(server, monkeypatch):
    executor = server._request_executor
    handled = []
    monkeypatch.setattr(server, 'finish_request', lambda _sock, _addr: handled.append(True))
    def fail_start():
        raise RuntimeError('thread_start_unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(executor, '_adjust_thread_count', fail_start)
        with request(server, 'GET', '/ordinary') as client:
            assert b'GATEWAY_HTTP_BUSY' in response(client)
    executor.submit(lambda: None).result(1)
    assert handled == []
    assert executor._work_queue.qsize() == 0
    assert server._request_slots._value == server.max_outstanding_requests


def test_close_closes_registered_and_unregistered_idle_connections(server):
    with connect(server) as idle:
        eventually(lambda: len(server._lanes.shards[0].pending) == 1)
        server._lanes.close()
        assert idle.recv(1) == b''
        assert not server._lanes.shards[0].pending and not server._lanes.shards[0].incoming
        assert not server._lanes.shards[0].thread.is_alive()
        assert server._lanes.shards[0].wake_read.fileno() == -1
        assert server._lanes.shards[0].wake_write.fileno() == -1
        with connect(server) as later:
            assert b'GATEWAY_HTTP_BUSY' in response(later)


def test_tls_socket_uses_legacy_worker_without_peek(server, monkeypatch):
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    client, accepted = socket.socketpair()
    secured = context.wrap_socket(accepted, server_side=True, do_handshake_on_connect=False)
    handled = threading.Event()

    def forbidden(_sock, _addr):
        raise AssertionError('TLS连接不得进入MSG_PEEK路径')

    monkeypatch.setattr(server._lanes, 'admit', forbidden)
    monkeypatch.setattr(server, 'finish_request', lambda _sock, _addr: handled.set())
    try:
        server.process_request(secured, ('127.0.0.1', 1))
        assert handled.wait(1)
        eventually(lambda: server._request_slots._value == server.max_outstanding_requests)
        assert secured.fileno() == -1
    finally:
        client.close()
        secured.close()


@pytest.mark.parametrize('layout', ['args', 'task', 'future'])
def test_cancel_queue_discards_original_work_item_identity(layout):
    from concurrent.futures import Future
    from types import SimpleNamespace

    from agent_py_agent.agent.concurrency.lifo_work_queue import CancellableWorkQueue

    queue = CancellableWorkQueue()
    ticket, future = object(), Future()
    if layout == 'args':
        work = SimpleNamespace(future=future, args=(ticket,))
    else:
        work = SimpleNamespace(future=future, task=(lambda: None, (ticket,), {}))
    retained = object()
    queue.put(work)
    queue.put(retained)
    queue.discard(future if layout == 'future' else ticket)
    assert queue.qsize() == 1
    assert queue.get_nowait() is retained


def test_partial_bodies_leave_original_general_capacity_for_complete_request(server):
    """同一普通路由的部分正文不得占满原池；不用控制路由兜底。"""
    original = Handler.do_POST
    entered = threading.Event()
    calls = []

    def read_body(handler):
        entered.set()
        body = handler.rfile.read(int(handler.headers['Content-Length']))
        calls.append(body)
        handler.do_GET()

    Handler.do_POST = read_body
    clients = []
    try:
        for _ in range(server.max_request_workers + 3):
            clients.append(connect(server, b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4096\r\n\r\n{'))
        with connect(server, b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{}') as complete:
            assert b'200 OK' in response(complete)
        assert calls == [b'{}']
        assert not server._lanes._control_executor._threads
        assert len(server._request_executor._threads) <= server.max_request_workers
    finally:
        Handler.do_POST = original
        for client in clients:
            client.close()


def test_segmented_body_under_saturation_waits_for_exact_completion(server, monkeypatch):
    seen = []
    blocker_entered = threading.Event()

    def read_body(handler):
        if handler.path == '/blocker':
            blocker_entered.set()
        body = handler.rfile.read(int(handler.headers['Content-Length']))
        if handler.path != '/blocker':
            seen.append(body)
        handler.do_GET()

    monkeypatch.setattr(Handler, 'do_POST', read_body)
    blocker = connect(server, b'POST /blocker HTTP/1.1\r\nContent-Length: 9000\r\n\r\nx')
    try:
        assert blocker_entered.wait(1)
        with connect(server, b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 6\r\n\r\nab') as client:
            eventually(lambda: any(p.endswith(b'ab') for p in (item.prefix for item in server._lanes.shards[0].pending.copy().values())))
            assert len(server._request_executor._threads) == 1
            client.sendall(b'cd')
            eventually(lambda: any(p.endswith(b'abcd') for p in (item.prefix for item in server._lanes.shards[0].pending.copy().values())))
            assert len(server._request_executor._threads) == 1
            client.sendall(b'ef')
            assert b'200 OK' in response(client)
        assert seen == [b'abcdef']
        eventually(lambda: not server._lanes.shards[0].pending)
    finally:
        blocker.close()


def test_large_body_keeps_original_payload_and_general_worker(server, monkeypatch):
    from agent_py_agent.agent.gateway_parts.http_body_readiness import HTTP_READY_PREFIX_BYTES

    entered = threading.Event()
    seen = []
    body = b'x' * (HTTP_READY_PREFIX_BYTES + 100)

    def read_body(handler):
        entered.set()
        seen.append(handler.rfile.read(int(handler.headers['Content-Length'])))
        handler.do_GET()

    monkeypatch.setattr(Handler, 'do_POST', read_body)
    with connect(server, f'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body[:1]) as client:
        assert entered.wait(1)
        assert len(server._request_executor._threads) == 1
        client.sendall(body[1:])
        assert b'200 OK' in response(client)
    assert seen == [body]


@pytest.mark.parametrize('framing', [
    b'Content-Length: 2\r\nContent-Length: 3',
    b'Content-Length: +2',
    b'Content-Length: ' + b'9' * 5000,
    b'Transfer-Encoding: chunked',
    b'Expect: 100-continue\r\nContent-Length: 2',
])
def test_ambiguous_framing_never_signs_complete(framing):
    from agent_py_agent.agent.gateway_parts.http_body_readiness import complete_request_length

    prefix = bytearray(b'POST /ordinary HTTP/1.1\r\n' + framing + b'\r\n\r\n{}')
    assert complete_request_length(prefix, single_request=True) == 0


def test_keepalive_second_partial_request_cannot_take_reserved_worker(monkeypatch):
    import http.client

    class PersistentHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.send_header('Content-Length', '2')
            if self.headers.get('Connection') == 'close':
                self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(b'{}')

    server = TinyServer(('127.0.0.1', 0), PersistentHandler, control_lane_workers=2)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
    thread.start()
    client = connect(server, b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{}')
    try:
        first = http.client.HTTPResponse(client)
        first.begin()
        assert first.status == 200 and first.read() == b'{}'
        assert len(server._request_executor._threads) == 1
        client.sendall(b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 6\r\n\r\na')
        with connect(server, b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: 2\r\n\r\n{}') as complete:
            assert b'200 OK' in response(complete)
        client.sendall(b'bcdef')
        second = http.client.HTTPResponse(client)
        second.begin()
        assert second.status == 200 and second.read() == b'{}'
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(1)
        assert not thread.is_alive() and not server._lanes.shards[0].thread.is_alive()


def test_pending_prefixes_are_bounded_do_not_spin_and_release_on_eof(server, monkeypatch):
    from agent_py_agent.agent.gateway_parts.http_body_readiness import HTTP_READY_PREFIX_BYTES

    observed = []
    shard = server._lanes.shards[0]
    original = shard._read_ready

    def observe(*args):
        observed.append(1)
        return original(*args)

    monkeypatch.setattr(shard, '_read_ready', observe)
    clients = [connect(server, b'POST /ordinary HTTP/1.1\r\nContent-Length: 4000\r\nX-Fixture: x') for _ in range(5)]
    try:
        eventually(lambda: sum(bool(item.prefix) for item in shard.pending.copy().values()) == len(clients))
        count = len(observed)
        threading.Event().wait(0.03)
        assert len(observed) == count  # 已消费的前缀不再让level-trigger selector反复就绪。
        sizes = [len(item.prefix) for item in shard.pending.copy().values()]
        assert all(size <= HTTP_READY_PREFIX_BYTES for size in sizes)
        assert sum(sizes) <= server._lanes.pending_limit * HTTP_READY_PREFIX_BYTES
        assert not server._request_executor._threads
    finally:
        for client in clients:
            client.close()
    eventually(lambda: not shard.pending)
    eventually(lambda: server._request_slots._value == server.max_outstanding_requests)


def test_real_gateway_complete_request_still_requires_authentication(tmp_path):
    import json
    from pathlib import Path

    from agent_py_agent.tests.slo.fake_provider import FakeProvider
    from agent_py_agent.tests.slo.load import GatewayProcess, durable_receipt, json_request
    from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

    parameters = json.loads((Path(__file__).parent / 'slo' / 'slo_targets.json').read_text())['fixture']
    with FakeProvider(tmp_path / 'provider', teardown_seconds=parameters['teardown_seconds']) as provider:
        gateway = GatewayProcess(tmp_path / 'gateway', provider, parameters, {'gateway_http_control_lane_workers': 4})
        clients = []
        try:
            gateway.start()
            for _ in range(52):
                endpoint = gateway.base_url.rsplit(':', 1)
                client = socket.create_connection(('127.0.0.1', int(endpoint[1])), timeout=2)
                client.sendall(b'POST /ask HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4096\r\n\r\n{')
                clients.append(client)
            body = {'prompt': 'isolated-auth-boundary', 'conversation_id': 'ready-auth',
                    'delivery_intent': 'queue', 'metadata': {'message_id': 'ready-auth'}}
            denied, response_body = json_request(gateway.base_url, '/ask', body, headers={'X-Gateway-Token': 'invalid-fixture-token'})
            assert denied == 403 and not durable_receipt(response_body)
            accepted, response_body = json_request(gateway.base_url, '/ask', body, headers=authenticated_headers(gateway.home))
            assert accepted == 202 and durable_receipt(response_body)
        finally:
            for client in clients:
                client.close()
            gateway.close()


def test_prefix_replay_preserves_pipeline_bytes_and_peek_without_consuming():
    from agent_py_agent.agent.gateway_parts.http_body_readiness import PrefetchedSocket

    left, right = socket.socketpair()
    prefix = bytearray(b'first\r\nsecond\r\n')
    wrapped = PrefetchedSocket(left, prefix)
    try:
        assert left.fileno() == wrapped.fileno() and wrapped._socket is left
        assert wrapped.recv(5, socket.MSG_PEEK) == b'first'
        right.sendall(b'kernel\r\n')
        with wrapped.makefile('rb') as reader:
            assert reader.readline() == b'first\r\n'
            assert reader.readline() == b'second\r\n'
            assert reader.readline() == b'kernel\r\n'
        assert wrapped._prefix is None
    finally:
        wrapped.close()
        right.close()


def test_ready_framing_does_not_guess_keepalive_close_tokens():
    from agent_py_agent.agent.gateway_parts.http_body_readiness import complete_request_length

    for value in (b'keep-alive', b'close, keep-alive', b'close '):
        prefix = bytearray(b'POST /ordinary HTTP/1.1\r\nConnection: ' + value + b'\r\nContent-Length: 0\r\n\r\n')
        assert complete_request_length(prefix, single_request=False) == 0


def test_replay_setup_failure_closes_original_socket_without_gc(server, monkeypatch):
    from agent_py_agent.agent.gateway_parts.http_body_readiness import PrefetchedSocket

    failed, closed = threading.Event(), threading.Event()
    retained = []
    original_close = server.close_request

    def observe_close(sock):
        original_close(sock)
        if retained and sock is retained[0]:
            closed.set()

    def fail_timeout(wrapped, _timeout):
        retained.append(wrapped)
        failed.set()
        raise OSError('isolated-replay-initialization')

    with monkeypatch.context() as scoped:
        scoped.setattr(PrefetchedSocket, 'settimeout', fail_timeout)
        scoped.setattr(server, 'close_request', observe_close)
        with request(server, 'GET', '/ordinary') as client:
            assert b'GATEWAY_HTTP_BUSY' in response(client)
        # 收到 TCP FIN 只证明 shutdown(SHUT_WR)；再等原句柄自己的 close 完成，仍保留强引用。
        assert failed.wait(1) and closed.wait(1) and retained[0].fileno() == -1
    assert server._lanes.shards[0].thread.is_alive()
    assert server._request_slots._value == server.max_outstanding_requests
    with request(server, 'GET', '/ordinary') as client:
        assert b'200 OK' in response(client)


def test_closed_replay_releases_prefix_even_with_strong_socket_reference():
    from agent_py_agent.agent.gateway_parts.http_body_readiness import PrefetchedSocket

    left, right = socket.socketpair()
    wrapped = PrefetchedSocket(left, bytearray(b'not-yet-read'))
    try:
        wrapped.close()
        assert wrapped.fileno() == -1 and wrapped._prefix is None
    finally:
        wrapped.close()
        right.close()


def test_fragmented_header_search_only_revisits_boundary_suffix(server, monkeypatch):
    from queue import Queue
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import http_lanes

    original = http_lanes.complete_request_length
    work, progress = [], Queue()
    epoch, ticks, clock_lock = time.monotonic(), [0], threading.Lock()

    def budget_now():
        # 资格只证明逐段解析的线性工作量，不要求20次TCP往返挤进TinyServer的0.3s。
        # 仍是有界单调时钟；原真实截止/迟到header/过载由下方独立用例验证。
        with clock_lock:
            ticks[0] += 1
            return epoch + ticks[0] / 1_000_000

    monkeypatch.setattr(http_lanes, 'time', SimpleNamespace(**{**vars(time), 'monotonic': budget_now}))

    def observe(prefix, **options):
        work.append(len(prefix) - options['search_from'])
        result = original(prefix, **options)
        progress.put(len(prefix))
        return result

    def acknowledged(expected):
        # 每段仍须真实selector/parser确认；不靠sleep猜处理完成，不让TCP合并吞掉分段覆盖。
        deadline, received = time.monotonic() + 1, 0
        while received < expected:
            received = progress.get(timeout=max(0, deadline - time.monotonic()))
            assert received <= expected

    monkeypatch.setattr(http_lanes, 'complete_request_length', observe)
    head = b'GET /ordinary HTTP/1.1\r\nX-Fixture: '
    with connect(server, head) as client:
        acknowledged(len(head))
        sent = len(head)
        for _ in range(20):
            client.sendall(b'x' * 100)
            sent += 100
            acknowledged(sent)
        client.sendall(b'\r\n\r\n')
        assert b'200 OK' in response(client), (len(work), sum(work), ticks[0])
    assert len(work) >= 22
    assert sum(work) <= sent + 4 + 3 * len(work)


@pytest.fixture
def patient_body_server():
    class PatientServer(TinyServer):
        request_socket_timeout = 5.0
        request_queue_timeout = 2.0

    class BodyHandler(Handler):
        def do_POST(self):
            self.server.body_entered.set()
            self.server.received.append(self.rfile.read(int(self.headers['Content-Length'])))
            self.do_GET()

    result = PatientServer(('127.0.0.1', 0), BodyHandler, control_lane_workers=2)
    result.body_entered = threading.Event()
    result.handled = threading.Event()
    result.received = []
    thread = threading.Thread(target=result.serve_forever, kwargs={'poll_interval': 0.01})
    thread.start()
    try:
        yield result
    finally:
        result.shutdown()
        result.server_close()
        thread.join(1)
        assert not thread.is_alive() and not result._lanes.shards[0].thread.is_alive()


def test_early_headers_with_original_mixed_capacity_keep_slow_small_body_success(patient_body_server):
    server = patient_body_server
    with connect(server, b'POST /ordinary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{') as client:
        assert server.body_entered.wait(1), '原混合席位可用时应及时进入原body reader'
        # 故意跨原queue=2s，但在原socket=5s内完整；不是提高产品预算或成功重试。
        threading.Event().wait(2.1)
        client.sendall(b'}')
        assert b'200 OK' in response(client)
    assert server.received == [b'{}']


@pytest.mark.parametrize('late_headers', [False, True])
def test_unsubmitted_body_or_late_headers_do_not_consume_queue_budget(patient_body_server, monkeypatch, late_headers):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import http_lanes

    server = patient_body_server
    clock = [time.monotonic()]
    monkeypatch.setattr(http_lanes, 'time', SimpleNamespace(**{**vars(time), 'monotonic': lambda: clock[0]}))
    blocker = None
    try:
        if not late_headers:
            blocker = connect(server, b'POST /ordinary HTTP/1.1\r\nContent-Length: 9000\r\n\r\nx')
            assert server.body_entered.wait(1)
        prefix = b'POST /ordinary HTTP/1.1\r\nContent-Length: 2\r\n'
        if not late_headers:
            prefix += b'\r\n{'
        with connect(server, prefix) as client:
            eventually(lambda: any(item.prefix for item in server._lanes.shards[0].pending.copy().values()))
            if not late_headers:
                eventually(lambda: bool(server._lanes.shards[0].waiting))
            clock[0] += 2.1
            client.sendall(b'\r\n{}' if late_headers else b'}')
            assert b'200 OK' in response(client)
        assert server.received == [b'{}']
    finally:
        if blocker is not None:
            blocker.close()


def test_body_waiting_before_original_deadline_uses_newly_freed_mixed_capacity(patient_body_server):
    server = patient_body_server
    blocker = connect(server, b'POST /ordinary HTTP/1.1\r\nContent-Length: 9000\r\n\r\nx')
    try:
        assert server.body_entered.wait(1)
        server.body_entered.clear()
        with connect(server, b'POST /ordinary HTTP/1.1\r\nContent-Length: 2\r\n\r\n{') as client:
            eventually(lambda: bool(server._lanes.shards[0].waiting))
            blocker.close()
            assert server.body_entered.wait(1), '原截止前释放席位须唤醒并推进已完整header的责任'
            client.sendall(b'}')
            assert b'200 OK' in response(client)
        assert server.received[-1] == b'{}'
    finally:
        blocker.close()


@pytest.mark.parametrize('private', [False, True], ids=['general', 'binding'])
@pytest.mark.parametrize('submit_fails', [False, True], ids=['completion', 'submit-failure'])
def test_parked_response_resume_wakes_only_for_a_returned_general_slot(server, monkeypatch, private, submit_fails):
    from agent_py_agent.agent.gateway_parts.http_body_readiness import HTTP_READY_PREFIX_BYTES

    lanes = server._lanes
    shard = http_lanes._ReadinessShard(lanes)
    slots = server._request_slots
    held_slots = server.max_outstanding_requests - int(not private)
    for _ in range(held_slots):
        assert slots.acquire(blocking=False)

    def submit(worker, parked):
        submissions.append((worker, parked))
        assert not slots.acquire(blocking=False)
        shard._register_incoming()
        key, item = next(iter(shard.pending.items()))
        while item.registered:
            events = shard._selector.select(0)
            assert events
            for event, _ in events:
                if event.data == key:
                    shard._read_ready(key, item)
                else:
                    shard._drain_wake()
        assert shard.waiting == {key: item}
        assert len(item.prefix) == HTTP_READY_PREFIX_BYTES
        assert not shard._selector.select(0)
        if submit_fails:
            raise RuntimeError('测试注入的提交拒绝')
        return future

    future = Future()
    submissions = []
    executor = server._binding_delivery_executor if private else server._request_executor
    monkeypatch.setattr(executor, 'submit', submit)
    try:
        with ExitStack() as sockets:
            parked_socket, parked_client = (sockets.enter_context(sock) for sock in socket.socketpair())
            body_socket, body_client = (sockets.enter_context(sock) for sock in socket.socketpair())
            parked = bounded_http_server._DeferredHTTPResponse(
                parked_socket, ('127.0.0.1', 0), bytearray(b'replay'), 'parked-owner', ('parked-owner',),
                object(), time.monotonic() + 5, private_binding_delivery=private,
            )
            assert server._deferred.reserve(parked)
            # 在正式派发边界停住 reactor，随后手动推进一次已就绪票据。
            with server._deferred._lock:
                server._deferred._waiting[parked_socket] = parked
            assert server._deferred._take(parked, running=True)

            headers = b'POST /ordinary HTTP/1.1\r\nContent-Length: 9000\r\n\r\n'
            body_client.sendall(headers + b'x' * (HTTP_READY_PREFIX_BYTES - len(headers)))
            assert lanes._pending_slots.acquire(blocking=False)
            assert shard.add(http_lanes._Pending(body_socket, ('127.0.0.1', 0), time.monotonic() + 5))

            server._resume_deferred_http(parked)
            if not submit_fails:
                assert server._deferred.counts() == (0, 1)
                future.set_result(None)
            worker = server._run_binding_delivery if private else server._run_deferred_http
            assert submissions == [(worker, parked)]
            assert server._deferred.counts() == (0, 0)
            assert parked.prefix == b''
            assert parked_socket.fileno() == -1
            if submit_fails:
                parked_client.settimeout(1)
                assert b'HTTP_RESUME_UNAVAILABLE' in response(parked_client)

            assert slots._value == int(not private)
            assert bool(shard._selector.select(0)) is not private
    finally:
        for key, item in tuple(shard.pending.items()):
            shard._drop(key, item)
        shard._close_selector()
        for _ in range(held_slots):
            slots.release()


def test_replay_factory_never_reconstructs_or_detaches_native_socket(monkeypatch):
    from agent_py_agent.agent.gateway_parts.http_body_readiness import PrefetchedSocket

    left, right = socket.socketpair()
    original_descriptor = left.fileno()

    def forbidden_constructor(*_args, **_options):
        raise AssertionError('回放不应重建原生socket')

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(socket, 'socket', forbidden_constructor)
            wrapped = PrefetchedSocket(left, bytearray(b'prefix'))
            assert wrapped._socket is left and left.fileno() == original_descriptor
            assert wrapped.recv(6) == b'prefix'
        right.sendall(b'native')
        assert wrapped.recv(6) == b'native'
        wrapped.close()
        assert left.fileno() == -1
        # 再次close只作用于同一已关闭原生对象，不对旧descriptor数字做盲close。
        other_left, other_right = socket.socketpair()
        try:
            wrapped.close()
            other_left.sendall(b'live')
            assert other_right.recv(4) == b'live'
        finally:
            other_left.close()
            other_right.close()
    finally:
        left.close()
        right.close()


def test_replay_file_reference_preserves_original_native_lifetime():
    from agent_py_agent.agent.gateway_parts.http_body_readiness import PrefetchedSocket

    left, right = socket.socketpair()
    wrapped = PrefetchedSocket(left, bytearray(b'prefix\n'))
    reader = wrapped.makefile('rb')
    try:
        wrapped.close()
        assert left.fileno() >= 0
        assert reader.readline() == b'prefix\n'
        right.sendall(b'native\n')
        assert reader.readline() == b'native\n'
        reader.close()
        assert left.fileno() == -1 and wrapped._prefix is None
    finally:
        reader.close()
        wrapped.close()
        right.close()


# 函数用途: 从处理器内经回环向同一监听器发一次宿主回调（/plugin-host/query），返回状态码；连接失败记 0。
def _host_callback(server) -> int:
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(host, port, timeout=2)
    try:
        connection.request('POST', '/plugin-host/query', body=b'{}', headers={'Content-Type': 'application/json'})
        return connection.getresponse().status
    except OSError:
        return 0
    finally:
        connection.close()


class CallbackHandler(Handler):
    def do_POST(self):
        if self.path == '/client/plugins':
            # 所有普通 worker 都被外层命令占住后才发回调，复现“等待者占满普通池”的重叠。
            self.server.outer_barrier.wait(2)
            body = json.dumps({'callback': _host_callback(self.server)}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_POST()


# LLM: GPT-6 B1：外层普通请求在普通池里同步等待一个发往同一监听器的宿主回调；普通池被这样的外层请求占满时，回调必须
#   走独立回调车道完成（200），而不是排在等待它的外层请求之后直到排队过期（503）。
# 函数用途: 验证普通池被等待回调的请求占满时宿主回调仍能完成。
def test_host_callback_completes_while_general_workers_wait_on_it():
    srv = TinyServer(('127.0.0.1', 0), CallbackHandler, control_lane_workers=2,
                     pending_connection_limit=TinyServer.max_request_workers + 8)
    srv.release, srv.handled, srv.test_lock, srv.started = threading.Event(), threading.Event(), threading.Lock(), 0
    srv.outer_barrier = threading.Barrier(srv.max_request_workers)
    thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        clients = [request(srv, 'POST', '/client/plugins') for _ in range(srv.max_request_workers)]
        results = []
        for client in clients:
            with client:
                raw = response(client)
            assert b'200 OK' in raw, raw
            results.append(json.loads(raw.partition(b'\r\n\r\n')[2])['callback'])
        assert results == [200] * srv.max_request_workers
        assert http_lane_status(srv)['lanes']['callback']['workers'] >= 2
    finally:
        srv.outer_barrier.abort()
        srv.shutdown()
        srv.server_close()
        thread.join(1)
    assert not thread.is_alive()


@pytest.mark.parametrize("advance_before_tracking", [True, False])
def test_admitted_stop_survives_both_queue_expiry_paths(server, monkeypatch, advance_before_tracking):
    from agent_py_agent.agent.gateway_parts.io import gateway_request_remaining_seconds

    router = server._lanes
    shard = router.shards[0]
    track, run = shard.track_ticket, router._run_ticket
    remaining = []

    def age(ticket):
        ticket.enqueued_at -= http_lanes.HTTP_REQUEST_DEADLINE_SECONDS + 1

    def register(ticket):
        if advance_before_tracking:
            age(ticket)
        key = track(ticket)
        if advance_before_tracking:
            shard._expire_due(time.monotonic())
        return key

    def dequeue(ticket):
        ticket._ready.wait()
        if not advance_before_tracking:
            age(ticket)
        run(ticket)

    def handle(handler):
        remaining.append(gateway_request_remaining_seconds())
        handler.do_GET()

    monkeypatch.setattr(shard, "track_ticket", register)
    monkeypatch.setattr(router, "_run_ticket", dequeue)
    monkeypatch.setattr(Handler, "do_POST", handle)
    with request(server, "POST", "/client/turn-stop") as client:
        payload = response(client)
        assert payload.count(b"200 OK") == 1, payload
    assert len(remaining) == 1 and remaining[0] > 0
    eventually(lambda: router._lane_slots["stop"]._value == server.max_outstanding_requests)
