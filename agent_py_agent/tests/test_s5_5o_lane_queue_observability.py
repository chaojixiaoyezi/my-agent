"""S5-5：各 HTTP 车道的排队深度、最近窗口排队等待与过期/拒绝计数（真实回环连接、真实车道执行器）。"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import status_health as status_health_module
from agent_py_agent.agent.gateway_parts.http_lanes import http_lane_status
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.observability.health_metrics import ShardedCounter, WindowedHistogram
from agent_py_agent.tests.test_s1w1_http_lanes import (
    Handler,
    TinyServer,
    eventually,
    request,
    response,
)
from agent_py_agent.tests.test_s1w1_http_lanes import server as server


@pytest.fixture
def lane_metrics(monkeypatch):
    wait = WindowedHistogram("http_lane_wait_test", window_seconds=health_metrics.HTTP_LANE_WAIT_WINDOW_SECONDS)
    events = ShardedCounter("http_lane_events_test")
    monkeypatch.setattr(health_metrics, "HTTP_LANE_WAIT", wait)
    monkeypatch.setattr(health_metrics, "HTTP_LANE_EVENTS", events)
    return SimpleNamespace(wait=wait, events=events)


@pytest.fixture
def plain_server():
    # 无选择器、无独立控制池：TLS 与旧路径都走 _process_request_worker。
    result = TinyServer(('127.0.0.1', 0), Handler)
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


def _general(server):
    return http_lane_status(server)['lanes']['general']


def test_queued_request_shows_in_depth_and_its_forced_wait_in_the_window(server, lane_metrics):
    blockers = [request(server, 'POST', '/ask') for _ in range(server.max_request_workers)]
    queued = None
    try:
        eventually(lambda: server.started == server.max_request_workers)
        queued = request(server, 'POST', '/ask')
        eventually(lambda: _general(server)['queued'] == 1)
        row = _general(server)
        assert (row['workers'], row['threads']) == (server.max_request_workers, server.max_request_workers)
        time.sleep(0.1)
    finally:
        server.release.set()
    for client in [*blockers, queued]:
        with client:
            assert b'200 OK' in response(client)
    lanes = http_lane_status(server)['lanes']
    general = lanes['general']
    assert general['queued'] == 0
    assert (general['wait']['total'], general['wait']['count']) == (3, 3)
    # 三个样本：两个即时开工，一个被强制排队约 0.1 秒；p95 取最大样本所在桶并以最大值封顶。
    assert general['wait']['max_ms'] >= 100
    assert general['wait']['p95_ms'] == general['wait']['max_ms']
    assert general['wait']['p50_ms'] < 100
    assert (general['expired_total'], general['rejected_total']) == (0, 0)
    assert list(lanes) == ['control', 'status', 'stop', 'callback', 'general', 'stream']
    assert all(lanes[lane]['workers'] >= 2 and lanes[lane]['queued'] == 0 for lane in ('control', 'status', 'stop', 'callback'))
    assert lanes['stream']['pool'] == 'general' and lanes['stream']['wait']['count'] == 0
    assert http_lane_status(server)['window_seconds'] == health_metrics.HTTP_LANE_WAIT_WINDOW_SECONDS


def test_expired_and_rejected_requests_are_counted_on_their_lane(server, lane_metrics):
    blockers = [request(server, 'POST', '/ask') for _ in range(server.max_request_workers)]
    try:
        eventually(lambda: server.started == server.max_request_workers)
        waiting = [request(server, 'POST', '/ask') for _ in range(2)]
        eventually(lambda: server._request_slots._value == 0)
        with request(server, 'POST', '/ask') as refused:
            assert b'503' in response(refused)
        eventually(lambda: _general(server)['expired_total'] == 2, timeout=3)
        for client in waiting:
            with client:
                assert b'503' in response(client)
        general = _general(server)
        assert general['rejected_total'] == 1
        # 两个开工（约 0）加两个排满期限后过期；过期出队同样计入等待窗口。
        assert general['wait']['count'] == 4
        assert general['wait']['max_ms'] >= server.request_queue_timeout * 1000
        assert all(row['expired_total'] == 0 for lane, row in http_lane_status(server)['lanes'].items()
                   if lane != 'general')
    finally:
        server.release.set()
        for client in blockers:
            client.close()


def test_status_route_wait_lands_on_the_status_lane_and_in_status_health(server, lane_metrics):
    with request(server) as client:
        assert b'200 OK' in response(client)
    lanes = http_lane_status(server)['lanes']
    assert lanes['status']['wait']['count'] == 1
    assert all(lanes[lane]['wait']['count'] == 0 for lane in ('control', 'stop', 'general', 'stream'))
    health = status_health_module.status_health(SimpleNamespace(server=server))
    published = health['http']['lanes']
    assert published['window_seconds'] == health_metrics.HTTP_LANE_WAIT_WINDOW_SECONDS
    assert published['lanes']['status']['wait']['total'] == 1


def test_fallback_worker_path_records_the_general_lane(plain_server, lane_metrics):
    server = plain_server
    assert server._lanes is None
    blockers = [request(server, 'POST', '/ask') for _ in range(server.max_request_workers)]
    try:
        eventually(lambda: server.started == server.max_request_workers)
        waiting = [request(server, 'POST', '/ask') for _ in range(2)]
        eventually(lambda: _general(server)['queued'] == 2)
        with request(server, 'POST', '/ask') as refused:
            assert b'503' in response(refused)
        time.sleep(server.request_queue_timeout + 0.05)
    finally:
        server.release.set()
    for client in waiting:
        with client:
            assert b'503' in response(client)
    for client in blockers:
        with client:
            assert b'200 OK' in response(client)
    status = http_lane_status(server)
    assert list(status['lanes']) == ['general']
    general = status['lanes']['general']
    assert (general['expired_total'], general['rejected_total'], general['wait']['count']) == (2, 1, 4)
    assert general['wait']['max_ms'] >= server.request_queue_timeout * 1000
