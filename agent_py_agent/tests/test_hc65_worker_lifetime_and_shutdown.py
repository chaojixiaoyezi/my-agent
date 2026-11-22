"""验证 Gateway 工作线程的两波复用、到期退休与保留停止席。"""
from __future__ import annotations

import contextvars
import gc
import threading
import time
import weakref
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

from agent_py_agent.agent.concurrency import work_item_pool
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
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
            time.sleep(0.3)
            assert wave() == first

            server.hold.set()
            with ExitStack() as stack:
                busy_clients = [stack.enter_context(request(server, "POST", path))
                                for path in ("/ask", "/ask", "/control")]
                server.busy.wait(3)
                stop = stack.enter_context(request(server, "POST", "/stop"))
                status = stack.enter_context(request(server, "GET", "/status"))
                assert _worker_name(stop) == first[3]
                assert _worker_name(status) == first[2]
                server.release.set()
                assert all(_worker_name(client) for client in busy_clients)
            server.hold.clear()

            pools = (server._request_executor, *server._lanes._lane_executors.values())
            for pool in pools:
                def retired():
                    with pool._shutdown_lock:
                        return not pool._threads

                eventually(retired, timeout=4)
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
