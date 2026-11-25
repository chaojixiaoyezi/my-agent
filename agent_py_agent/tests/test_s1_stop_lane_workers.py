"""S1 门：停止车道的工作线程数按容量画像派生（现值 2 为下限），同时在跑的 stop 数随之放大。"""
from __future__ import annotations

import threading

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.gateway_parts.http_lanes import (
    HTTP_FAST_LANE_WORKERS_COUNT,
    http_stop_lane_workers,
)
from agent_py_agent.tests.test_gw_stress_remediation_control_lane import (
    LaneServer,
    SlowControlHandler,
    _eventually,
    _json_reply,
    _open,
    _post_control_bytes,
)

GIB = 1024 ** 3


def _profile(monkeypatch, cpus, memory_bytes=128 * GIB, nofile=245760):
    monkeypatch.setattr(cp, "_PROFILE", {"inputs": {}, "reasons": [], "applied": False,
                                         "derived": cp.derive_capacity(cpus, memory_bytes, nofile)})


class _BlockingStopHandler(SlowControlHandler):
    def do_POST(self):
        if self.path == '/stop':
            with self.server.test_lock:
                self.server.running_stops += 1
            self.server.release.wait(10)
        super().do_POST()


@pytest.fixture
def stop_server():
    servers = []

    def start():
        server = LaneServer(('127.0.0.1', 0), _BlockingStopHandler, control_lane_workers=2)
        server.release, server.test_lock = threading.Event(), threading.Lock()
        server.slow_started = server.running_stops = 0
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        servers.append((server, thread))
        return server

    yield start
    for server, thread in servers:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_stop_lane_workers_follow_the_profile_with_the_constant_as_floor(monkeypatch):
    monkeypatch.setattr(cp, "_PROFILE", None)
    assert http_stop_lane_workers() == HTTP_FAST_LANE_WORKERS_COUNT == 2
    _profile(monkeypatch, 18)
    assert http_stop_lane_workers() == 4
    _profile(monkeypatch, 64, 256 * GIB, 262144)
    assert http_stop_lane_workers() == 16
    # 小机器派生出 2 以下时仍用现值；画像缺这一项时也不降到现值以下。
    _profile(monkeypatch, 4, 8 * GIB, 10240)
    assert http_stop_lane_workers() == HTTP_FAST_LANE_WORKERS_COUNT
    monkeypatch.setattr(cp, "_PROFILE", {"inputs": {}, "reasons": [], "applied": False, "derived": {}})
    assert http_stop_lane_workers() == HTTP_FAST_LANE_WORKERS_COUNT


def test_router_runs_as_many_stops_at_once_as_the_derived_stop_lane(monkeypatch, stop_server):
    _profile(monkeypatch, 18)
    server = stop_server()
    lanes = server._lanes
    # S5-5：状态车道与停止车道同一公式，18C 画像上都是 4。
    assert (lanes._stop_executor._max_workers, lanes._status_executor._max_workers) == (4, 4)
    assert server.effective_capacity()["stop_lane_workers"] == 4
    clients = [_open(server, _post_control_bytes('', path='/stop')) for _ in range(5)]
    try:
        # 4 个 stop 同时在处理器里，第 5 个排队；旧的常数 2 只能让 2 个同时运行。
        _eventually(lambda: server.running_stops == 4)
        _eventually(lambda: lanes._stop_executor._work_queue.qsize() == 1)
        server.release.set()
        for client in clients:
            head, payload = _json_reply(client)
            assert b'200 OK' in head and payload['thread'].startswith('gateway-http-stop'), (head, payload)
        assert server.running_stops == 5
    finally:
        for client in clients:
            client.close()
