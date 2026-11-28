"""沿真实入站 HTTP 验证只读取消、截止和半关闭兼容性。"""

from __future__ import annotations

import json
import os
import socket
import struct
from http.client import HTTPConnection
from threading import Event

import pytest

from agent_py_agent.agent.common.cancellation import ToolCancelled, raise_if_cancelled
from agent_py_agent.agent.gateway_parts import business_api, http_lanes
from agent_py_agent.tests.test_consolidated_c9_g1 import USER, _seed_lesson
from agent_py_agent.tests.test_v13_w0_harness import v13_native  # noqa: F401


def _request(server, action, params):
    connection = HTTPConnection(*server.server.server_address, timeout=5)
    connection.request("POST", "/client/business", json.dumps({
        "action": action,
        "request_id": "r2-cancel-private",
        "params": params,
    }), headers={
        "Content-Type": "application/json",
        "Connection": "close",
        "X-Gateway-Token": server._local_client_credential,
        "X-User-Id": USER,
        "X-Channel": "feishu",
    })
    return connection


@pytest.mark.parametrize("cause", ["reset", "deadline", "half-close"])
def test_native_read_stops_before_scan_on_reset_or_deadline(v13_native, monkeypatch, cause):  # noqa: F811
    server, agent = v13_native
    _seed_lesson(agent)
    if cause == "deadline":
        monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 1.5)
    waiting, release, cancelled, scanning, finished = (Event() for _ in range(5))
    invoke = business_api.BusinessServices.invoke

    def held_read(self, action, *args, **kwargs):
        if action != "learning.candidates.list":
            return invoke(self, action, *args, **kwargs)
        waiting.set()
        try:
            # 以受控事件模拟来源尚未就绪，和候选分页复用同一取消检查。
            while not release.wait(0.01):
                raise_if_cancelled()
            raise_if_cancelled()
            scanning.set()
            return invoke(self, action, *args, **kwargs)
        except ToolCancelled:
            cancelled.set()
            raise
        finally:
            finished.set()

    monkeypatch.setattr(business_api.BusinessServices, "invoke", held_read)
    connection = _request(server, "learning.candidates.list", {"kind": "memory"})
    try:
        assert waiting.wait(5)
        if cause == "reset":
            linger = struct.pack("HH" if os.name == "nt" else "ii", 1, 0)
            connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            connection.close()
            assert cancelled.wait(4)
            assert not scanning.is_set()
        elif cause == "deadline":
            response = connection.getresponse()
            assert response.status == 503
            body = json.loads(response.read())
            assert body["request_id"] == "r2-cancel-private"
            assert body["error"]["code"] == "GATEWAY_HTTP_READ_DEADLINE_EXPIRED"
            assert body["effect_outcome"] == "not_started"
            assert cancelled.is_set() and not scanning.is_set()
        else:
            connection.sock.shutdown(socket.SHUT_WR)
            release.set()
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["data"]["items"]
            assert scanning.is_set() and not cancelled.is_set()
    finally:
        release.set()
        connection.close()
        if waiting.is_set():
            assert finished.wait(5)
