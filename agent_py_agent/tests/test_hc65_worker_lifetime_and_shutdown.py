"""验证 Gateway 工作线程的两波复用、到期退休与保留停止席。"""
from __future__ import annotations

import contextvars
import gc
import hashlib
import json
import threading
import time
import weakref
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency import work_item_pool
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.cli import gateway_process
from agent_py_agent.tests.test_s1w1_http_lanes import eventually, request, response


def _work_wave(pool, count):
    ready = threading.Barrier(count)
    workers = []
    lock = threading.Lock()
    value = contextvars.ContextVar("wave_value", default=None)

    def run(expected):
        assert value.get() == expected
        with lock:
            workers.append(threading.current_thread())
        ready.wait(3)

    handles = []
    for index in range(count):
        context = contextvars.Context()
        context.run(value.set, index)
        handles.append(pool.submit(lambda index=index: run(index), context=context))
    assert all(handle.join(3) for handle in handles)
    assert len(set(workers)) == count
    return set(workers)


def test_model_and_tool_workers_reuse_a_wave_then_really_retire(monkeypatch):
    config = SimpleNamespace(gateway_worker_idle_retire_seconds=1.0)
    pools = [work_item_pool.WorkItemPool(name, max_threads=3) for name in ("model-wave", "tool-wave")]
    monkeypatch.setattr(work_item_pool, "MODEL_CALL_POOL", pools[0])
    monkeypatch.setattr(work_item_pool, "TOOL_WAIT_POOL", pools[1])
    with work_item_pool.gateway_work_item_retirement(config), ExitStack() as stack:
        for pool in pools:
            stack.callback(pool._executor.shutdown, wait=True)
        first = [_work_wave(pool, 3) for pool in pools]
        for pool in pools:
            eventually(lambda: _worker_waiters(pool) == 3)
        time.sleep(0.3)
        for pool, workers in zip(pools, first):
            assert workers == _work_wave(pool, 3)
            assert pool.capacity_snapshot()["overflow_started"] == 0
        for workers in first:
            for worker in workers:
                worker.join(3)
                assert not worker.is_alive()
        for pool, workers in zip(pools, first):
            assert workers.isdisjoint(_work_wave(pool, 3))


def _worker_waiters(pool):
    queue = pool._queue
    with queue.mutex:
        return len(queue.not_empty._waiters)


class _WorkerHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path in {"/control", "/ask"} and self.server.hold.is_set():
            self.server.busy.wait(3)
            self.server.release.wait(3)
        payload = threading.current_thread().name.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_POST = do_GET


def _worker_name(client):
    packet = response(client)
    assert b"200 OK" in packet
    return packet.split(b"\r\n\r\n")[-1].decode()


def test_http_worker_waves_and_stop_reservation():
    config = SimpleNamespace(
        gateway_worker_idle_retire_seconds=1.0, gateway_http_max_request_workers=2,
        gateway_http_max_outstanding_requests=4,
    )
    with GatewayBoundedHTTPServer(("127.0.0.1", 0), _WorkerHandler, config=config, control_lane_workers=1) as server:
        server.hold, server.release = threading.Event(), threading.Event()
        server.busy = threading.Barrier(4)
        listener = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        listener.start()
        routes = (("GET", "/"), ("POST", "/control"), ("GET", "/status"), ("POST", "/stop"))
        try:
            def wave():
                with ExitStack() as stack:
                    clients = [stack.enter_context(request(server, method, path)) for method, path in routes]
                    return tuple(_worker_name(client) for client in clients)

            first = wave()
            assert first[0].startswith("gateway-http_")
            assert [item.split("_")[0] for item in first[1:]] == [
                "gateway-http-control", "gateway-http-status", "gateway-http-stop",
            ]
            def drained(pool):
                with pool._shutdown_lock:
                    return not pool._threads

            # stop 席排空即退，另外三席仍须在空闲期内复用原来的工位。
            eventually(lambda: drained(server._lanes._lane_executors["stop"]))
            second = wave()
            assert second[:3] == first[:3]
            assert second[3].startswith("gateway-http-stop_") and second[3] != first[3]

            server.hold.set()
            with ExitStack() as stack:
                busy_clients = [stack.enter_context(request(server, "POST", path))
                                for path in ("/ask", "/ask", "/control")]
                server.busy.wait(3)
                stop = stack.enter_context(request(server, "POST", "/stop"))
                status = stack.enter_context(request(server, "GET", "/status"))
                stop_name = _worker_name(stop)
                assert stop_name.startswith("gateway-http-stop_") and stop_name != first[3]
                assert _worker_name(status) == first[2]
                server.release.set()
                assert all(_worker_name(client) for client in busy_clients)
            server.hold.clear()

            pools = (server._request_executor, *server._lanes._lane_executors.values())
            for pool in pools:
                eventually(lambda: drained(pool), timeout=4)
            assert all(a != b for a, b in zip(first, wave()))
        finally:
            server.release.set()
            server.shutdown()
            listener.join(3)
            assert not listener.is_alive()


def test_zero_gateway_idle_budget_keeps_worker_until_shutdown(monkeypatch):
    config = SimpleNamespace(gateway_worker_idle_retire_seconds=0)
    pool = work_item_pool.WorkItemPool("unlimited-idle", max_threads=1, idle_timeout_seconds=0.01)
    monkeypatch.setattr(work_item_pool, "MODEL_CALL_POOL", pool)
    with work_item_pool.gateway_work_item_retirement(config):
        try:
            (worker,) = _work_wave(pool, 1)
            eventually(lambda: _worker_waiters(pool) == 1)
            time.sleep(0.05)
            assert _work_wave(pool, 1) == {worker}
            assert worker.is_alive()
        finally:
            pool._executor.shutdown(wait=True)
        assert not worker.is_alive()


def test_warm_worker_does_not_keep_creator_or_finished_item_context_alive():
    pool = work_item_pool.WorkItemPool("released-context", max_threads=1)
    value = contextvars.ContextVar("request_object")

    class Request:
        pass

    def submit_first():
        request = Request()
        token = value.set(request)
        observed = []
        try:
            call = pool.submit(lambda: observed.append(weakref.ref(value.get())), context=contextvars.copy_context())
            assert call.join(3)
            assert observed[0]() is request
            return observed[0]
        finally:
            value.reset(token)

    try:
        item_ref = submit_first()
        eventually(lambda: _worker_waiters(pool) == 1)
        gc.collect()
        assert item_ref() is None
    finally:
        pool._executor.shutdown(wait=True)


@pytest.mark.parametrize("termination_status,unfinished,planned_handover", [
    ("stopped", False, False), ("stopped", True, False), ("failed", True, False), ("stopped", True, True),
])
def test_host_drain_observes_original_work_before_settling_model_ledger(
    monkeypatch, termination_status, unfinished, planned_handover,
):
    from agent_py_agent.agent.concurrency import restart_gate
    from agent_py_agent.agent.conversation import background_shutdown
    from agent_py_agent.agent.gateway_parts import request_worker

    stop_event = gateway_process._GatewayHostStop()
    stop_event.planned_handover = planned_handover
    natural_drain = termination_status == "stopped" and not planned_handover
    claim_ref = {"reason": "foreground_turn_unsettled", "ref": "request-1", "execution_attempt_id": "attempt-1",
                 "lease_epoch": 2, "side_effect_state": "unknown"}
    terminal_committed = threading.Event()
    order = []

    def foreground_snapshot():
        order.append("snapshot")
        assert stop_event.is_set()
        return [] if terminal_committed.is_set() else [claim_ref]

    stop_event.bind_foreground_blockers(foreground_snapshot)
    context = SimpleNamespace(agent=object(), paths=SimpleNamespace(pid=None, stop_request=None))
    request = SimpleNamespace(context=context, stop_event=stop_event, pid=1, termination_status=termination_status,
                              termination_reason="test_shutdown", http_server=None)

    def join(registered_request):
        assert registered_request is request and stop_event.is_set()
        assert stop_event.cancel_active is True, "普通停止与计划交接都立即中断在跑回合"
        order.append("join")
        if unfinished:
            return ["request"]
        terminal_committed.set()
        return []

    def settle():
        assert stop_event.is_set()
        order.append("settle")
        return 0

    monkeypatch.setattr(gateway_process, "_join_gateway_loops", join)
    monkeypatch.setattr(gateway_process, "_settle_interrupted_model_calls", settle)
    monkeypatch.setattr(gateway_process, "_cancel_active_decisions", lambda _request: None)
    monkeypatch.setattr(gateway_process, "_mark_host_shutdown_executors", lambda: 0)
    monkeypatch.setattr(gateway_process, "_record_surviving_background_sessions", lambda _request: 0)
    monkeypatch.setattr(gateway_process, "_flush_decision_reach_counts", lambda: None)
    monkeypatch.setattr(gateway_process, "remove_pid_file_if_owned", lambda _path: None)
    monkeypatch.setattr(gateway_process, "remove_gateway_stop_request_if_owned", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway_process, "_gateway_context_process_identity", lambda _context: {})
    monkeypatch.setattr(gateway_process, "_write_gateway_heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(restart_gate, "executing_tool_snapshot", lambda **kwargs: [])
    monkeypatch.setattr(background_shutdown, "model_shutdown_blockers", lambda: [])
    monkeypatch.setattr(request_worker, "admission", SimpleNamespace(snapshot=lambda: {"total": int(unfinished)}))

    context.process_started_at = 0
    report = gateway_process._cmd_gateway_run_cleanup(request)
    assert report["drain_complete"] is (not unfinished)
    if unfinished and not natural_drain:
        assert report["unresolved_operation_refs"] == [{
            "reason": "foreground_turn_unsettled", "ref": "gateway_admission", "count": 1,
        }]
        assert order == ["join", "settle"]
    else:
        assert report["unresolved_operation_refs"] == ([claim_ref] if unfinished else [])
        assert order == (["join", "snapshot"] if unfinished else ["join", "snapshot", "settle"])


def test_incomplete_host_drain_publishes_durable_exact_refs_before_state(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path)
    identity = {"pid": 71, "start_time": "test-generation"}
    context = SimpleNamespace(process_identity=identity, process_started_at=1.0)
    initial = {"status": "stopped", "pid": 71, "process_identity": identity, "started_at": 1.0}
    gateway_process.write_json_file_atomic(paths.state, initial)
    claim = {"reason": "foreground_turn_unsettled", "ref": "request-71", "execution_attempt_id": "attempt-71",
             "lease_epoch": 3, "side_effect_state": "unknown"}
    cleanup = {"drain_complete": False, "shutdown_mode": "host_drain", "unresolved_operation_refs": [claim]}
    original_write = gateway_process.write_json_file_atomic
    named_writes = []

    def write(proof_path, payload, **kwargs):
        # 原写者此时持 state 锁；直接只读这份临时测试文件以确认 marker 顺序。
        assert json.loads(paths.state.read_bytes()) == initial
        assert kwargs == {"durability": "state"}
        named_writes.append(proof_path)
        return original_write(proof_path, payload, **kwargs)

    monkeypatch.setattr(gateway_process, "write_json_file_atomic", write)
    gateway_process._record_gateway_drain_failure(paths, None, 71, cleanup, context=context)
    state = gateway_process.read_json_file(paths.state)
    assert state["error_code"] == "GATEWAY_DRAIN_INCOMPLETE"
    digest = refs_digest([claim])
    proof_path = named_writes[0]
    sha256 = hashlib.sha256(proof_path.read_bytes()).hexdigest()
    assert state["drain_proof"] == {
        "status": "durable", "ref": proof_path.name, "refs_digest": digest, "sha256": sha256,
    }
    proof = gateway_process.read_json_file(proof_path)
    assert proof["schema_version"] == "gateway_drain_incomplete.v1"
    assert proof["process_identity"] == identity and proof["process_started_at"] == 1.0
    assert proof["unresolved_operation_refs"] == [claim] and proof["refs_digest"] == digest
    assert not named_writes[0].stat().st_mode & 0o077

    stale = SimpleNamespace(process_identity={**identity, "start_time": "another-generation"}, process_started_at=1.0)
    gateway_process._record_gateway_drain_failure(paths, None, 71, cleanup, context=stale)
    assert len(named_writes) == 1 and gateway_process.read_json_file(paths.state) == state

    def fail_write(*args, **kwargs):
        raise OSError("test synchronization failure")

    monkeypatch.setattr(gateway_process, "write_json_file_atomic", fail_write)
    gateway_process._record_gateway_drain_failure(paths, None, 71, cleanup, context=context)
    failed_state = gateway_process.read_json_file(paths.state)
    assert failed_state["error_code"] == "GATEWAY_DRAIN_INCOMPLETE"
    assert failed_state["drain_proof"] == {"status": "write_unconfirmed", "error_type": "OSError"}

    processing = paths.processing / "request-71.json"
    monkeypatch.setattr(gateway_process, "write_json_file_atomic", original_write)
    original_claim = {"id": claim["ref"], "execution_attempt_id": claim["execution_attempt_id"], "lease_epoch": 3}
    original_write(processing, original_claim)
    successor_identity = {"pid": 72, "start_time": "successor"}
    successor_context = SimpleNamespace(process_identity=successor_identity, process_started_at=2.0)
    original_write(paths.state, {"pid": 72, "process_identity": successor_identity, "started_at": 2.0})
    later_claim = {**claim, "ref": "request-72", "execution_attempt_id": "attempt-72"}
    gateway_process._record_gateway_drain_failure(
        paths, None, 72, {**cleanup, "unresolved_operation_refs": [later_claim]}, context=successor_context,
    )
    successor_state = gateway_process.read_json_file(paths.state)
    later_proof = proof_path.read_bytes()
    assert hashlib.sha256(later_proof).hexdigest() == successor_state["drain_proof"]["sha256"] != sha256
    assert json.loads(later_proof)["process_identity"] == successor_identity
    assert gateway_process.read_json_file(processing) == original_claim


def test_dispatch_idle_wait_wakes_once_on_host_stop_outside_subscription_lock():
    stop = gateway_process._GatewayHostStop()
    woken = threading.Event()
    nested_wake = threading.Event()
    removed = threading.Event()
    modes = []

    def wake():
        # 唤醒回调可立即登记新的监听，这也验证没有在订阅锁内执行回调。
        stop.subscribe_dispatch_stop(nested_wake.set)()
        modes.append((stop.is_set(), stop.cancel_active))
        woken.set()

    stop.subscribe_dispatch_stop(wake)
    unsubscribe = stop.subscribe_dispatch_stop(removed.set)
    unsubscribe()
    unsubscribe()
    setter = threading.Thread(target=lambda: stop.begin(cancel_active=False), daemon=True)
    setter.start()
    assert woken.wait(3)
    setter.join(3)
    assert not setter.is_alive()
    assert nested_wake.is_set() and not removed.is_set()
    stop.set()
    assert modes == [(True, False)]


def test_dispatch_subscribing_during_host_stop_cannot_miss_wake():
    stop = gateway_process._GatewayHostStop()
    ready = threading.Barrier(2)
    calls = []

    def subscribe():
        ready.wait(3)
        stop.subscribe_dispatch_stop(lambda: calls.append("stopped"))

    subscriber = threading.Thread(target=subscribe, daemon=True)
    subscriber.start()
    ready.wait(3)
    stop.set()
    subscriber.join(3)
    assert not subscriber.is_alive()
    assert calls == ["stopped"]
