"""M22 的真实连接就绪、运行容量和阶段耗时回归。"""
from __future__ import annotations

import json
import random
import selectors
import sys
import sysconfig
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.direct_socket_io import DirectSocketIO
from agent_py_agent.agent.common.fast_dataclass import check_slots_compat
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import http_lanes, request_execution
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.http_body_readiness import (
    _parse_request_length,
    complete_request_length,
    scan_request_length,
)
from agent_py_agent.agent.gateway_parts.http_lanes import classify_peeked_request, lane_queue_ms
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPHandler,
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.defaults import default_agent_config
from agent_py_agent.cli.gateway_process import _build_run_state
from agent_py_agent.cli.local_status_payload import _gateway_payload
from agent_py_agent.cli.local_status_snapshot import read_gateway_status_snapshot
from agent_py_agent.tests.test_gateway_c_http_wait import request as http_request
from agent_py_agent.tests.test_s1w1_http_lanes import (
    Handler,
    connect,
    eventually,
    request,
    response,
)
from agent_py_agent.tests.test_s1w1_http_lanes import server as server


def g1_case_lane_classification():
    prefix = b"POST /client/turn-stop HTTP/1.1\r\nHost: localhost\r\n\r\n"

    def classify():
        return classify_peeked_request(prefix)

    return classify


def g1_case_http_server_params():
    return GatewayHTTPServerParams


def test_readiness_delay_does_not_consume_queue_timeout(server):
    # 先让状态车道出生一个工位：负载下冷池起线程本身就可超过 0.3 秒排队期限，那段等待与就绪延迟无关。
    with request(server) as warm:
        assert b"200 OK" in response(warm)
    # 只放宽首行期限这一场景几何（原 0.5 秒只给 0.2 秒窗口，客户端睡眠超时就被静默断开）；排队期限不变。
    server._lanes.header_timeout_seconds = server.request_queue_timeout + 2
    with connect(server) as client:
        # 从服务端登记这条空闲连接起计时，服务端看到的就绪等待一定超过排队期限。
        eventually(lambda: sum(len(shard.pending) for shard in server._lanes.shards) == 1)
        time.sleep(server.request_queue_timeout + 0.04)
        client.sendall(b"GET /status HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert b"200 OK" in response(client)


def _make_server(workers):
    return GatewayBoundedHTTPServer(
        ("127.0.0.1", 0), Handler, control_lane_workers=2,
        config=SimpleNamespace(gateway_http_max_request_workers=workers),
    )


@pytest.mark.parametrize(("workers", "shards"), [(128, 4), (256, 8)])
def test_readiness_shard_count(workers, shards):
    with _make_server(workers) as listener:
        actual = listener._lanes.shards
        assert len(actual) == shards
        assert {shard.thread.name for shard in actual} == {
            f"gateway-http-readiness-{i}" for i in range(shards)
        }
        assert all(shard.thread.is_alive() for shard in actual)
    assert all(not shard.thread.is_alive() and shard.wake_read.fileno() == -1
               and shard.wake_write.fileno() == -1 for shard in actual)


def test_run_state_reflects_live_http_capacities(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.daemon_control import write_pid_record
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    identity = build_process_identity()
    started_at = time.time()
    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    agent = SimpleAgent(AgentConfig(
        my_agent_home=str(home), model_backend="echo", enable_plugins=False,
        gateway_http_max_request_workers=128, gateway_http_control_lane_workers=2,
    ), tmp_path / "workspace")
    paths = gateway_paths_from_root(tmp_path / "gateway")
    service = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    service.start()
    try:
        listener = service.server
        listener_thread = service._thread
        assert listener is not None and listener_thread is not None and listener_thread.is_alive()
        request = SimpleNamespace(
            context=SimpleNamespace(
                paths=paths,
                agent=agent,
                config_path=tmp_path / "config",
                log_start_offset_bytes=0, process_identity=identity, process_started_at=started_at,
            ),
            requeued=0, failed=0, http_port=listener.server_port,
            http_server=service,
        )
        state = _build_run_state(request, identity["pid"])
        capacity = state["http_capacity"]
        assert capacity["max_request_workers"] == 128
        assert capacity["configured_max_request_workers"] == 128
        assert capacity["max_outstanding_requests"] == listener.max_outstanding_requests
        assert capacity["readiness_shards"] == 4
        assert capacity["control_lane_workers"] == 2
        assert capacity["queue_timeout_seconds"] == listener.request_queue_timeout
        assert "POST /client/turn-stop" in capacity["stop_lane_routes"]
        assert capacity["gil_enabled"] is getattr(sys, "_is_gil_enabled", lambda: True)()
        assert capacity["free_threaded_build"] is bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
        paths.root.mkdir(exist_ok=True)
        write_pid_record(paths.pid, process_identity=identity, started_at=started_at)
        paths.state.write_text(json.dumps(state))
        runtime = read_gateway_status_snapshot(paths).state
        status_context = SimpleNamespace(
            gateway_status="running", pid=identity["pid"], alive=True, heartbeat_age=0, request_counts={},
            archive_request_counts={}, paths=paths, unidentified_stale_attempts=0,
            surviving_background_sessions=0, gateway_state_load_error=None,
            gateway_heartbeat_load_error=None, http_capacity=runtime["http_capacity"],
        )
        assert _gateway_payload(status_context)["http_capacity"] == capacity
    finally:
        service.stop()

    assert service.server is None and listener.fileno() == -1
    assert not listener_thread.is_alive()
    assert _build_run_state(request, 1)["http_capacity"] == {}
    request.context.agent = SimpleNamespace(config=SimpleNamespace(), subagents=agent.subagents)
    state = _build_run_state(request, 1)
    defaults = default_agent_config()
    assert state["user_inflight_limit"] == defaults.gateway_user_inflight_limit
    assert state["global_inflight_limit"] == defaults.gateway_global_inflight_limit


def test_persisted_lane_delay_goes_into_its_request_stages(tmp_path, monkeypatch):
    monkeypatch.setattr(request_execution, "audit_request_processing", lambda *_: None)
    monkeypatch.setattr(request_execution, "gateway_paths", lambda _: None)
    monkeypatch.setattr(request_execution, "gateway_response_path", lambda _, request_id: tmp_path / request_id)
    for request_id, delay in (("first", 17), ("second", 348)):
        path = tmp_path / f"{request_id}.json"
        path.write_text(json.dumps({"id": request_id, "kind": "ask", "lane_queue_ms": delay}))
        context = request_execution._prepare_gateway_request_context(None, path)
        assert context["stage_timings"]["lane_queue_ms"] == delay


def test_byte_scanner_matches_old_parser_on_100000_mutated_prefixes():
    rng = random.Random(22)
    template = (
        b"POST /ask HTTP/1.1\r\nHost: localhost\r\nContent-Length: \t00002\r\n"
        b"Connection: close\r\n\r\n{}"
    )
    samples = (
        template, template.replace(b"HTTP/1.1", b"HTTP/1.0"),
        template.replace(b"\r\n", b"\n"),
        template.replace(b"Content-Length", b"Expect"),
        template.replace(b"Connection", b"Transfer-Encoding"),
        template.replace(b"Host: localhost", b"Content-Length: 2"),
        template.replace(b"Host: localhost", b"Host: localhost\r\n folded"),
        template.replace(b"Host: localhost\r\n", b""),
        template.replace(b"Host: localhost\r\n", b"X: y\r\n" * 100),
        b"GET /status HTTP/1.1\r\n\r\n",
        b"POST / HTTP/1.1\r\nContent-Length: " + b"0" * 5000 + b"2\r\n\r\n{}",
    )
    for i in range(100_000):
        prefix = bytearray(rng.choice(samples))
        if i % 4 == 1:
            prefix = bytearray(rng.randbytes(rng.randrange(96)))
        elif i % 4 >= 2:
            start = rng.randrange(len(prefix))
            prefix[start:start + rng.randrange(4)] = rng.randbytes(rng.randrange(5))
            if i % 8 == 3:
                del prefix[rng.randrange(len(prefix)):]
        if i % 2 == 0:
            prefix = bytes(prefix)
        offset = rng.randrange(5) if i % 5 else rng.randrange(len(prefix) + 1)
        options = {"single_request": bool(i % 3), "search_from": offset}
        slow = _parse_request_length(prefix, **options)
        fast = scan_request_length(prefix, **options)
        assert fast == 0 or fast == slow, (i, prefix, fast, slow)
        assert complete_request_length(prefix, **options) == slow, (i, prefix)


def test_500_status_requests_while_all_business_workers_are_busy():
    capacity = 512
    workers = 128
    listener = GatewayBoundedHTTPServer(
        ("127.0.0.1", 0), Handler, control_lane_workers=2,
        pending_connection_limit=capacity + workers,
        config=SimpleNamespace(
            gateway_http_max_request_workers=workers,
            gateway_http_max_outstanding_requests=capacity,
            gateway_http_listen_backlog=capacity,
        ),
    )
    listener.release = threading.Event()
    listener.handled = threading.Event()
    listener.test_lock = threading.Lock()
    listener.started = 0
    thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        with ExitStack() as sockets:
            polls = [sockets.enter_context(connect(listener)) for _ in range(500)]
            answers = sockets.enter_context(selectors.DefaultSelector())
            for _ in range(workers):
                answers.register(sockets.enter_context(request(listener, "POST", "/ask")), selectors.EVENT_READ)
            # 前置条件只是 128 个业务请求都已占住执行槽。冷池在负载下逐个出生 128 个工位可接近 2 秒排队期限，
            #   过期票据按合同回 503（not_started）且永不开工；像真实客户端一样重发被拒的那几个，等真实状态收敛。
            # 被测的是之后 500 个状态请求在排队超时内全部答复，那条断言不放宽。
            converge_by = time.monotonic() + 30
            while listener.started != workers:
                assert time.monotonic() < converge_by, '等待真实资源状态收敛超时'
                for rejected, _mask in answers.select(0.005):
                    answers.unregister(rejected.fileobj)
                    rejected.fileobj.close()
                    answers.register(sockets.enter_context(request(listener, "POST", "/ask")), selectors.EVENT_READ)
            started = time.monotonic()
            for client in polls:
                client.sendall(b"GET /status HTTP/1.1\r\nHost: localhost\r\n\r\n")
            answered = 0
            for client in polls:
                # 每次读取等到被测期限为止，而不是连接默认的 1 秒：晚于 1 秒、早于排队期限的答复仍合规。
                client.settimeout(max(0.001, started + listener.request_queue_timeout - time.monotonic()))
                answered += b"200 OK" in response(client)
            assert answered == 500
            assert time.monotonic() - started < listener.request_queue_timeout
    finally:
        listener.release.set()
        listener.shutdown()
        listener.server_close()
        thread.join()
    assert all(not shard.thread.is_alive() for shard in listener._lanes.shards)


def test_loopback_request_delays_are_isolated_and_first_receipt_wins(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    agent = SimpleAgent(AgentConfig(my_agent_home=str(home), model_backend="echo",
                                   enable_plugins=False, gateway_http_control_lane_workers=2), tmp_path / "workspace")
    paths = gateway_paths_from_root(tmp_path / "gateway")
    service = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    service.start()
    assert service.server is not None
    router = service.server._lanes
    injection_time = ContextVar("fixture_lane_start", default=None)
    outcomes = []
    asks_entered = threading.Barrier(2)
    start_at = time.monotonic
    monkeypatch.setattr(http_lanes, "time", SimpleNamespace(monotonic=lambda: injection_time.get() or start_at()))
    original_run = router._run_ticket
    original_setup = GatewayHTTPHandler.setup
    readers = []

    def check_setup(handler):
        original_setup(handler)
        readers.append((handler.rbufsize, type(handler.rfile.raw)))
        # 两个处理器在领取票据之后相遇，避免测试屏障本身推进仍在排队的票据到期。
        if lane_queue_ms.get() in (17, 348):
            asks_entered.wait(timeout=2)

    def run(ticket):
        ticket._ready.wait()
        wire = bytes(ticket.request._prefix)
        delay_ms = next((delay for delay in (17, 348, 701) if f"X-Fixture: {delay}\r\n".encode() in wire), 0)
        token = injection_time.set(ticket.enqueued_at + (delay_ms + 0.1) / 1000)
        try:
            original_run(ticket)
            outcomes.append(lane_queue_ms.get())
        finally:
            injection_time.reset(token)

    monkeypatch.setattr(GatewayHTTPHandler, "setup", check_setup)
    monkeypatch.setattr(router, "_run_ticket", run)

    def ask(name, delay):
        body = {"goal": name, "delivery_intent": "queue", "metadata": {"message_id": name}}
        return http_request(service, "POST", "/ask", body,
                            headers={"X-Channel": "local", "X-Fixture": str(delay)})

    try:
        with ThreadPoolExecutor(max_workers=4) as clients:
            first = clients.submit(ask, "first", 17)
            second = clients.submit(ask, "second", 348)
            polls = [clients.submit(http_request, service, "GET", "/status") for _ in range(2)]
            records = [first.result(), second.result()]
            for poll in polls:
                status, payload = poll.result()
                assert status == 200 and "lane_queue_ms" not in payload
        assert {code for code, _ in records} == {202}, records
        stored = {}
        for expected, (_, receipt) in zip((17, 348), records, strict=True):
            request_id = receipt["request_id"]
            path = paths.inbox / f"{request_id}.json"
            stored[expected] = path.read_bytes()
            context = request_execution._prepare_gateway_request_context(agent, path)
            assert context["request_id"] == request_id
            assert context["stage_timings"]["lane_queue_ms"] == expected
        replay_code, replay = ask("first", 701)
        assert replay_code in (200, 202) and replay["request_id"] == records[0][1]["request_id"]
        assert {path.read_bytes() for path in paths.inbox.glob("*.json")} == set(stored.values())
        eventually(lambda: len(outcomes) == 5)
        assert outcomes == [None] * 5
        assert readers == [(-1, DirectSocketIO)] * 5
    finally:
        service.stop()


def test_http_params_keep_dataclass_value_semantics():
    @dataclass(frozen=True)
    class PlainParams:
        cross_channel: object = None
        admin_query: object = None
        auth_middleware: object = None
        bind_host: str = "127.0.0.1"
        agent: object = None

    assert check_slots_compat(GatewayHTTPServerParams) == []
    expected = PlainParams(bind_host="localhost")
    live = GatewayHTTPServerParams(bind_host="localhost")
    assert asdict(live) == asdict(expected)
    assert hash(live) == hash(expected)
    assert live == GatewayHTTPServerParams(bind_host="localhost")
    assert repr(live) == repr(expected).replace(PlainParams.__qualname__, "GatewayHTTPServerParams", 1)
