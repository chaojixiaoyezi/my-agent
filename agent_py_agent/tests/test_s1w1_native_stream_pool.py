"""原生流池容量、线程所有权及真实HTTP移交回归；HTTP移交经仍由流池承载的请求事件SSE路由。"""
from __future__ import annotations

import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.business_stream_pool import (
    BusinessStreamPool,
    NativeStreamStopped,
)
from agent_py_agent.agent.gateway_parts.request_event_hub import RequestEventHub

STREAM_REQUEST = 'pool-stream-request'


def eventually(predicate, timeout=1):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, '流资源未在期限内释放'
        time.sleep(0.005)


@pytest.fixture
def pool():
    result = BusinessStreamPool(max_streams=2, per_owner_max=1, write_timeout_seconds=0.5)
    result.start()
    try:
        yield result
    finally:
        result.close()


def test_global_owner_limits_and_idempotent_release(pool):
    alice = pool.reserve(('alice', '/a'))
    assert alice is not None
    assert pool.reserve(('alice', '/a')) is None
    bob = pool.reserve(('bob', '/b'))
    assert bob is not None
    assert pool.reserve(('carol', '/c')) is None
    alice.release()
    alice.release()
    assert pool.active_count == 1
    replacement = pool.reserve(('alice', '/a'))
    assert replacement is not None
    replacement.release()
    bob.release()
    assert pool.active_count == 0
    pool.close()
    assert pool.reserve(('alice', '/a')) is None


def test_ticket_wait_observes_stop_and_peer_eof(pool):
    first = pool.reserve(('alice', '/a'))
    first.stop()
    with pytest.raises(NativeStreamStopped):
        first.wait(30)
    first.release()
    ticket = pool.reserve(('alice', '/a'))
    writer, peer = socket.socketpair()
    try:
        ticket.attach(writer)
        peer.close()
        with pytest.raises(NativeStreamStopped):
            ticket.wait(30)
    finally:
        writer.close()
        peer.close()
        ticket.release()


def test_submit_encodes_checks_and_closes_every_frame(pool):
    writer, peer = socket.socketpair()
    ticket = pool.reserve(('alice', '/a'))
    ticket.attach(writer)
    seen, closed, owners = [], [], []

    def events():
        try:
            yield 'one'
            yield 'two'
        finally:
            owners.append(threading.current_thread().name)
            closed.append(pool.active_count)

    pool.submit(ticket, writer, events(), lambda event: (event + '\n').encode(), seen.append)
    peer.settimeout(1)
    data = b''
    try:
        while chunk := peer.recv(1024):
            data += chunk
    finally:
        peer.close()
    eventually(lambda: pool.active_count == 0)
    assert data == b'one\ntwo\n'
    assert seen == ['one', 'two']
    assert closed == [1], '名额不能在迭代器关闭前释放'
    assert owners[0].startswith('gateway-native-stream')
    assert writer.fileno() == -1


def test_close_wakes_waiting_writer_without_advancing_from_closer(pool):
    writer, peer = socket.socketpair()
    ticket = pool.reserve(('alice', '/a'))
    ticket.attach(writer)
    entered, finished = threading.Event(), threading.Event()
    close_threads = []

    def events():
        try:
            entered.set()
            ticket.wait(30)
            yield b'not-after-stop'
        finally:
            close_threads.append(threading.current_thread().name)
            finished.set()

    pool.submit(ticket, writer, events())
    assert entered.wait(1)
    start = time.monotonic()
    pool.close()
    assert finished.wait(1)
    eventually(lambda: pool.active_count == 0)
    assert time.monotonic() - start < 1
    assert close_threads[0].startswith('gateway-native-stream')
    peer.close()










def test_stopped_queued_stream_releases_and_closes_on_worker(pool):
    block, entered = threading.Event(), threading.Event()

    def occupy():
        entered.set()
        block.wait(2)

    # 用满真正的执行器，关闭时排队流必须等待writer接管清理而非在关闭线程中关闭。
    blockers = [pool._executor.submit(occupy) for _ in range(2)]
    assert entered.wait(1)
    ticket = pool.reserve(('alice', '/a'))
    writer, peer = socket.socketpair()
    ticket.attach(writer)
    try:
        pool.submit(ticket, writer, iter([b'not-sent']))
        pool.close()
        assert pool.active_count == 1
        block.set()
        eventually(lambda: pool.active_count == 0)
        peer.settimeout(1)
        assert peer.recv(1) == b''
        assert writer.fileno() == -1
    finally:
        block.set()
        for future in blockers:
            future.result(1)
        peer.close()


@pytest.fixture
def native(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))
    config = AgentConfig(model_backend='echo', enable_tools=False,
        memory_path='memory.jsonl')
    config.gateway_user_inflight_limit = 1
    agent = SimpleAgent(config, tmp_path / 'workspace')
    # Agent初始化会重建规范配置，集成前的新键须放到server实际消费的实例。
    agent.config.gateway_native_stream_max = 2
    agent.config.gateway_http_control_lane_workers = 2
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    # 一条在途请求：事件流先发心跳帧，再由流池写者持有长连接，直到请求终态、停机或断连。
    server.paths.processing.mkdir(parents=True, exist_ok=True)
    (server.paths.processing / (STREAM_REQUEST + '.json')).write_text(json.dumps({
        'id': STREAM_REQUEST, 'user_id': 'local-main', 'channel': 'chat', 'execution_attempt_id': 'attempt-a'}))
    assert server.business_stream_pool is not None
    assert server.server._lanes is not None
    try:
        yield server, agent
    finally:
        server.stop()


def open_stream(native):
    import http.client

    server, _agent = native
    conn = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=20)
    conn.request('GET', '/client/requests/' + STREAM_REQUEST + '/events',
        headers={'X-Gateway-Token': server._local_client_credential})
    return conn, conn.getresponse()


def first_event(response):
    """读完第一条SSE帧并返回事件名；真实HTTP响应先于流池移交写出这一帧。"""
    name = None
    for _ in range(8):
        line = response.readline()
        if line.startswith(b'event: '):
            name = line[7:].strip().decode()
        if line in (b'\n', b''):
            return name
    pytest.fail('没有读到完整SSE帧')


def close_stream(conn, response):
    response.close()
    conn.close()


def test_http_open_stream_releases_single_general_worker(native, monkeypatch):
    import http.client

    from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer

    server, agent = native
    server.stop()
    monkeypatch.setattr(GatewayBoundedHTTPServer, 'max_request_workers', 1)
    agent.config.gateway_http_control_lane_workers = 0
    server.start()
    conn, response = open_stream(native)
    try:
        assert response.status == 200
        assert first_event(response) == 'heartbeat'
        pool = server.business_stream_pool
        eventually(lambda: pool.active_count == 1)
        eventually(lambda: server.server._request_slots._value == server.server.max_outstanding_requests)
        start = time.monotonic()
        plain = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=5)
        try:
            plain.request('GET', '/result/' + STREAM_REQUEST, headers={'X-Gateway-Token': server._local_client_credential})
            pending = plain.getresponse()
            assert pending.status == 202 and json.loads(pending.read())['status'] == 'processing'
        finally:
            plain.close()
        assert time.monotonic() - start < 1
        assert pool.active_count == 1
    finally:
        close_stream(conn, response)
    eventually(lambda: pool.active_count == 0, 2)




def test_http_stop_ends_live_stream_within_two_seconds(native):
    server, _agent = native
    conn, response = open_stream(native)
    assert response.status == 200
    assert first_event(response) == 'heartbeat'
    pool = server.business_stream_pool
    start = time.monotonic()
    try:
        server.stop()
        assert response.read() == b''
        eventually(lambda: pool.active_count == 0, 2)
        assert time.monotonic() - start < 2
        assert server.business_stream_pool is None
    finally:
        close_stream(conn, response)


def test_http_disconnect_returns_reservation_within_two_seconds(native):
    server, _agent = native
    conn, response = open_stream(native)
    assert response.status == 200
    assert first_event(response) == 'heartbeat'
    pool = server.business_stream_pool
    assert pool.active_count == 1
    close_stream(conn, response)
    eventually(lambda: pool.active_count == 0, 2)






def test_attach_after_pool_close_preserves_stop_and_handler_reservation(pool):
    ticket = pool.reserve(('alice', '/a'))
    pool.close()
    writer, peer = socket.socketpair()
    try:
        ticket.attach(writer)
        peer.settimeout(1)
        assert peer.recv(1) == b''
        with pytest.raises(NativeStreamStopped):
            ticket.wait(0)
        assert pool.active_count == 1, '尚在handler的预留不能被close提前释放'
    finally:
        writer.close()
        peer.close()
        ticket.release()
    assert pool.active_count == 0


def test_queued_handoff_is_closed_only_by_a_writer(pool):
    block = threading.Event()
    blockers = [pool._executor.submit(block.wait, 2) for _ in range(2)]
    ticket = pool.reserve(('alice', '/a'))
    writer, peer = socket.socketpair()
    ticket.attach(writer)
    closed = []

    class Iterator:
        def __iter__(self):
            return self

        def __next__(self):
            raise AssertionError('已停止的排队流不得推进')

        def close(self):
            closed.append((threading.current_thread().name, pool.active_count))

    try:
        pool.submit(ticket, writer, Iterator())
        pool.close()
        assert ticket.stop_event.is_set()
        assert pool.active_count == 1
        assert closed == []
        block.set()
        for future in blockers:
            future.result(1)
        eventually(lambda: pool.active_count == 0)
        assert len(closed) == 1 and closed[0][0].startswith('gateway-native-stream')
        assert closed[0][1] == 1
    finally:
        block.set()
        peer.close()


def test_submit_enqueue_then_worker_start_failure_leaves_handler_as_only_cleaner(pool, monkeypatch):
    ticket = pool.reserve(('alice', '/a'))
    writer, peer = socket.socketpair()
    ticket.attach(writer)
    closed = []

    class Iterator:
        def __iter__(self):
            return self

        def __next__(self):
            raise AssertionError('提交未确认的writer不得推进')

        def close(self):
            closed.append(threading.current_thread().name)

    iterator = Iterator()

    def fail_start():
        raise RuntimeError('thread_start_unavailable')

    try:
        with monkeypatch.context() as patch:
            patch.setattr(pool._executor, '_adjust_thread_count', fail_start)
            with pytest.raises(RuntimeError, match='thread_start_unavailable'):
                pool.submit(ticket, writer, iterator)
        # 模拟未移交handler的finally，随后再让执行器处理已入队的旧WorkItem。
        iterator.close()
        writer.close()
        ticket.release()
        pool._executor.submit(lambda: None).result(1)
        assert closed == [threading.current_thread().name]
        assert pool.active_count == 0
        assert pool._executor._work_queue.qsize() == 0
    finally:
        writer.close()
        peer.close()
        ticket.release()


def test_http_socket_wrapper_failure_closes_detached_descriptor(native, monkeypatch):
    import os

    original = socket.socket
    detached = []

    def fail_wrapper(family=None, type=None, proto=None, fileno=None):
        if family is None and fileno is not None:
            detached.append(fileno)
            raise OSError('socket_wrapper_unavailable')
        return original(socket.AF_INET if family is None else family,
            socket.SOCK_STREAM if type is None else type, 0 if proto is None else proto, fileno=fileno)

    conn = response = None
    try:
        with monkeypatch.context() as patch:
            patch.setattr(socket, 'socket', fail_wrapper)
            conn, response = open_stream(native)
            assert response.status == 200
            assert first_event(response) == 'heartbeat'
            assert response.read() == b''
            eventually(lambda: native[0].business_stream_pool.active_count == 0)
        assert len(detached) == 1
        with pytest.raises(OSError):
            os.fstat(detached[0])
    finally:
        if conn is not None:
            close_stream(conn, response)
        for fd in detached:
            try:
                socket.close(fd)
            except OSError:
                pass




def test_stop_between_frames_does_not_advance_iterator_again(pool):
    writer, peer = socket.socketpair()
    ticket = pool.reserve(('alice', '/a'))
    ticket.attach(writer)
    sent, proceed = threading.Event(), threading.Event()
    advanced, closed = [], []

    class GatedSocket:
        def sendall(self, data):
            writer.sendall(data)
            sent.set()
            assert proceed.wait(1)

        def shutdown(self, how):
            writer.shutdown(how)

        def close(self):
            writer.close()

    class Iterator:
        def __iter__(self):
            return self

        def __next__(self):
            advanced.append(True)
            assert len(advanced) == 1, '停止后不得推进下一帧'
            return b'one\n'

        def close(self):
            closed.append((threading.current_thread().name, pool.active_count))

    try:
        pool.submit(ticket, GatedSocket(), Iterator())
        assert sent.wait(1)
        pool.close()
        proceed.set()
        eventually(lambda: pool.active_count == 0)
        assert advanced == [True]
        assert len(closed) == 1 and closed[0][0].startswith('gateway-native-stream')
        assert closed[0][1] == 1 and writer.fileno() == -1
    finally:
        proceed.set()
        peer.close()
