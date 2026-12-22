"""S1 门：stop 首次 POST 的收敛等待只省一次 GET，本 HTTP 车道有其它请求排队时立即让出 worker。"""
from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler

from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import http_lanes, stop_convergence
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _hold_queued_settlement,
    _obligations,
    _queued,
    _request,
    _settled,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


class _LaneServer(GatewayBoundedHTTPServer):
    max_request_workers = 2
    max_outstanding_requests = 8
    request_socket_timeout = 2.0
    request_queue_timeout = 5.0


class _BlockingStopHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def do_POST(self):
        server = self.server
        with server.lock:
            server.started += 1
        server.watch.wait()
        seen = http_lanes.http_lane_queued_requests()
        noted = False
        while not server.release.wait(0.005):
            seen = max(seen, http_lanes.http_lane_queued_requests())
            with server.lock:
                server.polls += 1
                server.max_seen = max(server.max_seen, seen)
                if seen and not noted:
                    noted, server.saw_backlog = True, server.saw_backlog + 1
        with server.lock:
            server.observed.append(seen)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"{}")


def _eventually(predicate):
    while not predicate():
        time.sleep(0.005)


def _turn_stop(server):
    client = socket.create_connection(server.server_address, timeout=5)
    client.sendall(b"POST /client/turn-stop HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n")
    return client


def test_lane_probe_counts_only_requests_still_queued_on_the_same_lane(monkeypatch):
    # 没有容量画像时停止车道用下限 2 个 worker（S1-11）；本测依赖这一点让第三个 stop 排队。
    monkeypatch.setattr(capacity_profile, "_PROFILE", None)
    assert http_lanes.http_lane_queued_requests() == 0
    server = _LaneServer(("127.0.0.1", 0), _BlockingStopHandler, control_lane_workers=2,
                         pending_connection_limit=16)
    server.lock, server.watch, server.release = threading.Lock(), threading.Event(), threading.Event()
    server.started, server.polls, server.max_seen, server.saw_backlog, server.observed = 0, 0, 0, 0, []
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    clients = []
    try:
        # 停止车道只有两个 worker：前两个 stop 占满车道，第三个只能排队。
        clients = [_turn_stop(server) for _ in range(2)]
        _eventually(lambda: server.started == 2)
        # 第二个请求被领走之前自己也排过一会儿队；两个都开工后才让处理器开始看队列。
        server.watch.set()
        _eventually(lambda: server.polls >= 4)
        assert server.max_seen == 0
        clients.append(_turn_stop(server))
        _eventually(lambda: server._lanes._stop_executor._work_queue.qsize() == 1)
        # 两个在跑的处理器都看到排队者之后才放行；只等第一个看到会让另一个在放行前来不及轮询。
        _eventually(lambda: server.saw_backlog == 2)
        assert server.max_seen == 1
        server.release.set()
        _eventually(lambda: len(server.observed) == 3)
        # 两个在跑的处理器看到同车道 1 个排队请求；排队者开工时自己已出队，车道里不再有别人。
        assert sorted(server.observed) == [0, 1, 1]
        assert http_lanes.http_lane_queued_requests() == 0
    finally:
        server.watch.set()
        server.release.set()
        for client in clients:
            client.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def _yields():
    return stop_convergence.stop_watermark()["counts"].get("first_wait_yielded", 0)


def test_first_stop_post_yields_its_worker_when_the_lane_has_a_backlog(gateway, monkeypatch):
    agent, paths, _ = gateway
    # 等待上限放长到 5 秒；车道有排队时首次 POST 不能空等这 5 秒。
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 5.0)
    path = _queued(gateway, _thread(gateway), "q-yield")
    release = _hold_queued_settlement(monkeypatch)
    monkeypatch.setattr(http_lanes, "http_lane_queued_requests", lambda: 1)
    before = _yields()
    started = time.monotonic()
    code, body = _stop(gateway, "stop-yield")
    assert time.monotonic() - started < 2.5
    assert code == 202 and body["control_state"] == "stop_convergence_pending", body
    assert _yields() == before + 1
    # 让出只是提前交给后台车道：停止义务仍登记，车道照常收敛到 completed。
    operation_id = body["operation_id"]
    assert _obligations(gateway) == [operation_id]
    release()
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "completed"
    assert _settled(gateway, path) and _obligations(gateway) == []


def test_stop_lane_backlog_hands_off_first_proof_after_original_manifest_is_durable(gateway, monkeypatch):
    agent, paths, _ = gateway
    path = _queued(gateway, _thread(gateway), "q-proof-handoff")
    evaluated, woken = [], []
    native = operations._settle_and_evaluate_stop

    def evaluate(*args):
        evaluated.append(True)
        return native(*args)

    monkeypatch.setattr(http_lanes, "http_lane_queued_requests", lambda: 1)
    monkeypatch.setattr(operations, "_settle_and_evaluate_stop", evaluate)
    unregister = stop_convergence.register_stop_obligation_waker(paths, lambda: woken.append(True))
    try:
        code, body = _stop(gateway, "stop-proof-handoff")
        assert code == 202 and body["control_state"] == "prepared", body
        operation_id = body["operation_id"]
        assert not evaluated and woken and _obligations(gateway) == [operation_id]
        receipt = operations.read_gateway_control_operation(paths, operation_id)
        assert receipt.stop_manifest["stop_requests"] == [path.stem]

        operations.drain_stop_obligations(agent, paths)
        code, settled = _request(gateway, "GET", f"/control-status/{operation_id}")
        assert code == 200 and settled["control_state"] == "completed"
        assert all(value is True for value in settled["details"]["convergence"]["proofs"].values())
        assert evaluated and _settled(gateway, path) and _obligations(gateway) == []
    finally:
        unregister()


def test_first_stop_post_without_backlog_keeps_waiting_until_converged(gateway, monkeypatch):
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 5.0)
    path = _queued(gateway, _thread(gateway), "q-wait")
    original, checks = stop_convergence.evaluate_stop_proofs, []

    def late_proofs(*args):
        # 前三次复查报告未收敛，模拟执行体稍后才退出；车道空闲时首次 POST 应等到第四次复查。
        checks.append(1)
        proofs = original(*args)
        return proofs if len(checks) > 3 else {**proofs, "converged": False}

    monkeypatch.setattr(stop_convergence, "evaluate_stop_proofs", late_proofs)
    monkeypatch.setattr(http_lanes, "http_lane_queued_requests", lambda: 0)
    before = _yields()
    code, body = _stop(gateway, "stop-wait")
    assert code == 200 and body["control_state"] == "completed", body
    assert len(checks) == 4 and _yields() == before and _settled(gateway, path)
