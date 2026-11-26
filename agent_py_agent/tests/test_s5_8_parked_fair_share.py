"""S5-8（D-9）：停泊长轮询在竞争下的 owner 公平份额。

真实 GatewayBoundedHTTPServer + 真实停泊 reactor + 真实 HTTP 套接字：一个 owner 占满 75% 借用上限、池被填满后，
其它 owner 的长轮询被拒（503 GATEWAY_HTTP_PARK_LIMIT）。旧实现里重 owner 每次完成后立即重连总能先拿回名额，
被拒的 owner 在整个长轮询周期内都停泊不上；D-9 之后一个周期内让出，已停泊的连接从不被踢。
"""
from __future__ import annotations

import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler

import pytest

from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer

# 等待条件成立的上限秒数（只作失败兜底，正常路径由事件推进）。
_WAIT_SECONDS = 10.0
# 停泊池容量：owner 借用上限 = 8 * 3 // 4 = 6。
_CAPACITY = 8
# 今天 503 拒绝停泊的原样应答体（bounded_http_server.defer_http_response）。
_PARK_LIMIT_BODY = {"ok": False, "error_code": "GATEWAY_HTTP_PARK_LIMIT",
                    "message": "HTTP 等候连接容量已满，请稍后重连，或用 wait=0 读取当前页。", "effect": "not_started"}


class _Flags:
    """线程安全的已就绪令牌集合；测试置位即让对应停泊连接的 watch 变化。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._tokens = set()

    def add(self, token):
        with self._lock:
            self._tokens.add(token)

    def has(self, token):
        with self._lock:
            return token in self._tokens


class _Watch:
    """与 _NoticeWatch 同形：每条请求一个来源，令牌置位即变化。"""

    def __init__(self, flags, token):
        self.source_key = token
        self._flags = flags
        self._token = token

    def read_stamp(self):
        return self._flags.has(self._token)

    def changed(self, stamp):
        return bool(stamp)


class _ParkServer(GatewayBoundedHTTPServer):
    max_request_workers = 4
    max_outstanding_requests = _CAPACITY


class _ParkHandler(BaseHTTPRequestHandler):
    """wait>0 的请求像 /client/notices 一样停泊；恢复时回放 wait=0 的同一请求并 200 应答。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *_args):
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        if body.get("wait") and self.server.defer_http_response(
                self, {**body, "wait": 0}, owner_id=body["owner"], scope_key=(body["token"],),
                watch=_Watch(self.server.flags, body["token"]), seconds=30):
            return
        self._send_json(200, {"ok": True, "token": body["token"]})


def _until(predicate, timeout=_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "条件未在限时内成立"
        time.sleep(0.002)


def _held(server):
    deferred = server._deferred
    with deferred._lock:
        return dict(deferred._owners), deferred._total


def _read_response(sock):
    sock.settimeout(_WAIT_SECONDS)
    chunks = []
    while True:
        data = sock.recv(65536)
        if not data:
            break
        chunks.append(data)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


class _Clients:
    """按 owner 发起停泊请求，并把每次结果判为 parked 或 503。"""

    def __init__(self, server):
        self.server = server
        self.port = server.server_address[1]
        self.parked = {}
        self.sequence = 0

    def poll(self, owner):
        self.sequence += 1
        token = f"{owner}-{self.sequence}"
        before = _held(self.server)[0].get(owner, 0)
        payload = json.dumps({"owner": owner, "token": token, "wait": 30}).encode("utf-8")
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=_WAIT_SECONDS)
        sock.sendall(b"POST /park HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n" % len(payload) + payload)
        outcome = []

        def settled():
            if select.select([sock], [], [], 0)[0]:
                outcome.append(_read_response(sock))
                return True
            return _held(self.server)[0].get(owner, 0) > before

        _until(settled)
        if outcome:
            sock.close()
            return outcome[0]
        self.parked[token] = sock
        return "parked"

    def complete(self, token):
        sock = self.parked.pop(token)
        self.server.flags.add(token)
        try:
            return _read_response(sock)
        finally:
            sock.close()

    def tokens(self, owner):
        return [token for token in self.parked if token.split("-")[0] == owner]

    def close(self):
        for sock in self.parked.values():
            sock.close()
        self.parked.clear()


@pytest.fixture
def park_server():
    server = _ParkServer(("127.0.0.1", 0), _ParkHandler)
    server.flags = _Flags()
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    serving.start()
    clients = _Clients(server)
    try:
        yield server, clients
    finally:
        clients.close()
        server.shutdown()
        serving.join(5)
        server.server_close()


@pytest.mark.parametrize("starving", [1, 3])
def test_heavy_owner_yields_parked_slots_to_refused_owners_within_one_long_poll_period(park_server, starving):
    server, clients = park_server
    # 无竞争：单个 owner 照旧借到 75%（6/8），第 7 条按原 503 拒绝。
    for _ in range(6):
        assert clients.poll("A") == "parked"
    assert clients.poll("A") == (503, _PARK_LIMIT_BODY)
    assert clients.poll("B") == "parked"
    assert clients.poll("B") == "parked"
    assert _held(server) == ({"A": 6, "B": 2}, _CAPACITY)
    others = [f"S{index}" for index in range(starving)]
    for owner in others:
        assert clients.poll(owner) == (503, _PARK_LIMIT_BODY)
    # 一个长轮询周期：A 的 6 条停泊依次完成，A 每次都比被拒的 owner 先重连，被拒的 owner 随后各重试一次。
    rounds = []
    for token in clients.tokens("A"):
        assert clients.complete(token) == (200, {"ok": True, "token": token})
        _until(lambda: _held(server)[1] == _CAPACITY - 1)
        row = [("A", clients.poll("A"))]
        for owner in others:
            if _held(server)[0].get(owner, 0) == 0:
                row.append((owner, clients.poll(owner)))
        rounds.append(row)
    held, total = _held(server)
    starved = [owner for owner in others if held.get(owner, 0) == 0]
    assert not starved, f"一个长轮询周期后仍停泊不上的 owner：{starved}；逐轮结果：{rounds}"
    # A 让出的名额正好给饥饿 owner；轮到 A 时的拒绝沿用原 503 形状，饥饿解除后 A 立即恢复借用（工作保守）。
    assert [row[0][1] for row in rounds] == [(503, _PARK_LIMIT_BODY)] * starving + ["parked"] * (6 - starving)
    assert held == {"A": 6 - starving, "B": 2, **dict.fromkeys(others, 1)} and total == _CAPACITY
    # 已停泊的连接从不被踢：B 与各 owner 余下的停泊连接仍在，完成时都正常 200。
    for token in list(clients.parked):
        assert clients.complete(token) == (200, {"ok": True, "token": token})
    _until(lambda: _held(server) == ({}, 0))
