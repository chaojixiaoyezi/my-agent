"""正常单户回环：排队只算到出队，读视图停泊复用原预算与原车道。"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack, closing
from http.client import HTTPConnection, RemoteDisconnected
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import conversation_status_view, http_lanes
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture
def gateway(tmp_path):
    token = uuid4().hex
    config = AgentConfig(
        my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_plugins=False,
        enable_self_learning=False, memory_curator_enabled=False, gateway_auth_token=token,
        gateway_http_control_lane_workers=2, gateway_http_queue_timeout_seconds=3.0,
    )
    agent = SimpleAgent(config, tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    transport = server.server

    def call(command):
        headers = {"X-User-Id": "local-agent", "X-Channel": "chat", "X-Gateway-Token": token,
                   "X-Conversation-Id": "lane-budget", "Content-Type": "application/json"}
        data = json.dumps({"command": command, "conversation_id": "lane-budget",
                           "metadata": {"message_id": "lane-request"}})
        with closing(HTTPConnection(*transport.server_address, timeout=6)) as client:
            client.request("POST", "/control", data, headers)
            with client.getresponse() as response:
                return response.status, json.loads(response.read())

    try:
        yield SimpleNamespace(transport=transport, call=call)
    finally:
        server.stop()
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize("expired", [False, True], ids=["dequeued-before-deadline", "at-deadline"])
def test_queue_clock_stops_at_dequeue(gateway, monkeypatch, expired):
    router = gateway.transport._lanes
    clock = [time.monotonic()]
    monkeypatch.setattr(http_lanes, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    original_ticket = http_lanes._LaneTicket.__init__
    awaiting_registration = threading.Event()
    handshakes = []

    class Ready:
        def __init__(self, event, ticket):
            self.event, self.ticket = event, ticket

        def wait(self):
            # 载入 worker 包装器后，提交方的现有就绪握手才结束。
            clock[0] = self.ticket.enqueued_at + router.queue_timeout_seconds + 0.25
            handshakes.append(clock[0])
            awaiting_registration.set()
            return self.event.wait()

        def set(self):
            return self.event.set()

    def init(ticket, *args):
        original_ticket(ticket, *args)
        ticket._ready = Ready(ticket._ready, ticket)

    queue_events = []
    record = http_lanes.record_lane_dequeue

    def observed(lane, seconds, *, expired=False):
        queue_events.append((lane, seconds, expired))
        record(lane, seconds, expired=expired)

    delay = router.queue_timeout_seconds if expired else 0.25
    original_submit = router._control_executor.submit
    anchors = []

    def submit(worker, ticket):
        anchors.append(ticket.enqueued_at)
        clock[0] = ticket.enqueued_at + delay
        future = original_submit(worker, ticket)
        assert awaiting_registration.wait(6)
        return future

    monkeypatch.setattr(http_lanes._LaneTicket, "__init__", init)
    monkeypatch.setattr(router._control_executor, "submit", submit)
    monkeypatch.setattr(http_lanes, "record_lane_dequeue", observed)
    code, reply = gateway.call("/help")
    assert len(anchors) == len(handshakes) == 1
    assert (code, reply.get("reason_code"), queue_events) == (
        503 if expired else 200, "HTTP_QUEUE_EXPIRED" if expired else None, [("control", delay, expired)],
    )


def _park_with_original_age(gateway, monkeypatch, *, age=0.75, outcome="completion"):
    transport = gateway.transport
    router = transport._lanes
    control = router._control_executor
    submit = control.submit
    monotonic = time.monotonic
    anchors, parked, resumed, releases = [], [], [], []
    release_view = threading.Event()
    released = threading.Event()
    build = conversation_status_view.build_gateway_status_snapshot
    reserve = transport._deferred.reserve
    original_release = router.release_lane

    def aged_enqueue():
        now = monotonic()
        return now - age if threading.current_thread().name.startswith("gateway-http-readiness-") else now

    def observe_submit(worker, item):
        if worker == router._run_ticket:
            anchors.append(item.enqueued_at)
        elif worker == transport._run_deferred_http:
            resumed.append(threading.current_thread().name)
            if outcome == "submit-failure":
                raise RuntimeError("ordinary synthetic resume submission failure")
            if outcome == "cancelled":
                future = Future()
                assert future.cancel()
                return future
        return submit(worker, item)

    def hold_snapshot(*args, **kwargs):
        assert release_view.wait(6)
        return build(*args, **kwargs)

    def observe_reserve(response):
        parked.append(response.deadline)
        try:
            return reserve(response)
        finally:
            release_view.set()

    def observe_release(lane, slots):
        original_release(lane, slots)
        releases.append(lane)
        if releases.count("control") == 2:
            released.set()

    monkeypatch.setattr(http_lanes, "time", SimpleNamespace(monotonic=aged_enqueue, time=time.time))
    monkeypatch.setattr(control, "submit", observe_submit)
    monkeypatch.setattr(conversation_status_view, "build_gateway_status_snapshot", hold_snapshot)
    monkeypatch.setattr(transport._deferred, "reserve", observe_reserve)
    monkeypatch.setattr(router, "release_lane", observe_release)
    return SimpleNamespace(anchors=anchors, parked=parked, resumed=resumed, releases=releases,
                           release_view=release_view, released=released)


@pytest.mark.parametrize("age", [0.75, 2.25], ids=["remaining-budget", "exhausted-budget"])
def test_status_parks_only_within_its_original_budget(gateway, monkeypatch, age):
    # 真实默认状态预算 2s，两个模拟入队账龄仍都小于测试服务器已有的 3s 准入期。
    observed = _park_with_original_age(gateway, monkeypatch, age=age)
    try:
        code, reply = gateway.call("/status")
        assert code == 200, (code, reply)
        assert len(observed.anchors) == 1
        if age == 2.25:
            assert not observed.parked and reply.get("error_code") == "CONVERSATION_STATUS_SNAPSHOT_PENDING", reply
        else:
            assert reply["ok"]
            [deadline] = observed.parked
            remaining = deadline - observed.anchors[0]
            assert remaining == pytest.approx(2.0, abs=0.000001), remaining
    finally:
        observed.release_view.set()


@pytest.mark.parametrize("outcome", ["completion", "submit-failure", "cancelled"])
def test_status_resume_keeps_control_slot_when_general_is_full(gateway, monkeypatch, outcome):
    observed = _park_with_original_age(gateway, monkeypatch, outcome=outcome)
    transport = gateway.transport
    # 只占本测试自己的普通准入名额，不启动额外负载；原控制车道仍正常工作。
    with ExitStack() as ordinary:
        for _ in range(transport.max_outstanding_requests):
            assert transport._request_slots.acquire(blocking=False)
            ordinary.callback(transport._request_slots.release)
        try:
            if outcome == "cancelled":
                with pytest.raises(RemoteDisconnected):
                    gateway.call("/status")
            else:
                code, reply = gateway.call("/status")
                expected = (200, None) if outcome == "completion" else (503, "HTTP_RESUME_UNAVAILABLE")
                assert (code, reply.get("reason_code")) == expected, (code, reply, observed.parked)
            assert len(observed.resumed) == 1
            assert observed.released.wait(5), observed.releases
            assert observed.releases == ["control", "control"]
            assert not transport._request_slots.acquire(blocking=False)
        finally:
            observed.release_view.set()
