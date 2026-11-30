"""真实回环 HTTP 验证上一波空闲线程让位及后续请求再扩容。"""
from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def do_POST(self):
        with self.server.lock:
            self.server.active += 1
        try:
            if not self.server.release.wait(15):
                raise TimeoutError('test gate was not released')
            self.do_GET()
        finally:
            with self.server.lock:
                self.server.active -= 1

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *_args):
        pass


@contextmanager
def _listener(*, selector):
    server = GatewayBoundedHTTPServer(('127.0.0.1', 0), _Handler,
        # 轮询间隔为 0.16 秒，留住承接轮询的工位，其余工位在观测窗口内退役。
        config=SimpleNamespace(gateway_http_max_request_workers=128, gateway_worker_idle_retire_seconds=1.0),
        control_lane_workers=2 if selector else 0)
    server.active = 0
    server.release = threading.Event()
    server.lock = threading.Lock()
    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        worker.join(3)
        assert not worker.is_alive()


def _request(server, method='GET', path='/ordinary'):
    connection = http.client.HTTPConnection(*server.server_address, timeout=15)
    try:
        connection.request(method, path, body=b'')
        response = connection.getresponse()
        response.read()
        assert response.status == 200
    finally:
        connection.close()


def _wait(predicate, timeout=10):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError('HTTP worker state did not converge')
        time.sleep(0.02)


def _counts(server):
    pool = server._request_executor
    with server.lock, pool._shutdown_lock:
        live = len(pool._threads)
        return {'active': server.active, 'queued': pool._work_queue.qsize(), 'idle': live - server.active}


def _exercise(assert_retirement, *, selector=True):
    with _listener(selector=selector) as server, ThreadPoolExecutor(max_workers=8) as clients:
        assert server._request_executor._max_workers == server.max_request_workers == 128
        burst = [clients.submit(_request, server, 'POST') for _ in range(8)]
        try:
            _wait(lambda: _counts(server)['active'] == 8)
            held = _counts(server)
            if selector:
                _request(server, path='/status')
                assert server._lanes._status_executor._threads
                assert _counts(server)['active'] == 8
            with server._request_executor._shutdown_lock:
                burst_workers = set(server._request_executor._threads)
        finally:
            server.release.set()
        for response in burst:
            response.result(10)
        _wait(lambda: _counts(server) == {'active': 0, 'queued': 0, 'idle': 8})
        first_poll_workers = set(burst_workers)
        until = time.monotonic() + 3.0
        while time.monotonic() < until:
            _request(server)
            with server._request_executor._shutdown_lock:
                first_poll_workers.update(server._request_executor._threads)
            time.sleep(0.16)
        cooled = _counts(server)
        print(json.dumps({'selector': selector, 'burst': held, 'cooled': cooled, 'workers_seen': len(first_poll_workers)}))
        if assert_retirement:
            assert held == {'active': 8, 'queued': 0, 'idle': 0}
            assert cooled == {'active': 0, 'queued': 0, 'idle': 1}
            assert len(first_poll_workers) == 8
            previous = set(first_poll_workers)
            _wait(lambda: _counts(server)['idle'] == 0)
            _request(server)
            _wait(lambda: _counts(server)['idle'] == 1)
            assert not previous.intersection(server._request_executor._threads)


def test_ordinary_http_workers_retire_and_rewarm_after_real_burst(monkeypatch):
    # 这两个用例验证无常驻核心的监听器，退役下限须为零。
    monkeypatch.setattr(daemon_executor, '_core_resident_threads', 0)
    _exercise(assert_retirement=True)


def test_plain_listener_uses_recently_idle_worker_before_spawning(monkeypatch):
    monkeypatch.setattr(daemon_executor, '_core_resident_threads', 0)
    _exercise(assert_retirement=True, selector=False)


if __name__ == '__main__':
    _exercise(assert_retirement='--baseline' not in sys.argv, selector='--plain' not in sys.argv)


def test_cancelled_item_reuses_newborn_ordinary_http_worker(monkeypatch):
    original = daemon_executor._daemon_worker
    started = threading.Event()
    allow_take = threading.Event()

    def held_start(*args):
        if threading.current_thread().name.startswith("gateway-http_"):
            started.set()
            assert allow_take.wait(10)
        return original(*args)

    monkeypatch.setattr(daemon_executor, "_daemon_worker", held_start)
    with _listener(selector=True) as server:
        pool = server._request_executor
        executed = []
        try:
            expired = pool.submit(executed.append, "expired")
            assert started.wait(5)
            assert expired.cancel()
            pool._work_queue.discard(expired)
            live = pool.submit(executed.append, "live")
            assert _counts(server) == {"active": 0, "queued": 1, "idle": 1}
            _request(server, path="/status")
            assert not live.done()
        finally:
            allow_take.set()
        live.result(timeout=5)
        assert executed == ["live"] and expired.cancelled()
        assert not pool._work_queue._starting_workers


def test_ordinary_http_worker_start_failure_does_not_hide_next_demand(monkeypatch):
    start = threading.Thread.start
    rejected = threading.Event()

    def fail_first_worker(thread):
        if thread.name.startswith("gateway-http_") and not rejected.is_set():
            rejected.set()
            raise OSError("controlled worker birth failure")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_first_worker)
    with _listener(selector=True) as server:
        connection = http.client.HTTPConnection(*server.server_address, timeout=10)
        try:
            connection.request("GET", "/ordinary")
            response = connection.getresponse()
            assert response.status == 503
            assert b"HTTP_WORKER_UNAVAILABLE" in response.read()
        finally:
            connection.close()
        assert rejected.is_set()
        assert not server._request_executor._work_queue._starting_workers
        _request(server, path="/ordinary")
