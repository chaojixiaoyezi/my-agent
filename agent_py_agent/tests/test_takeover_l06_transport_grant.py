"""L06 相同权威文件槽与真实 HTTP 响应边界。"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import gateway_helpers as http
from agent_py_agent.agent.backends import request_scope as scope
from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.llm_scale import gateway_transport_admission as shared
from agent_py_agent.tests.test_provider_queue import wait_until


def test_global_wait_has_no_partial_endpoint_lease_and_times_out_on_original_deadline(tmp_path, record_property):
    request = SimpleNamespace(api_base="http://endpoint.invalid", provider_max_concurrent_requests=1,
                              deadline=time.monotonic() + 1)
    with shared.gateway_transport_binding(tmp_path, 1), ThreadPoolExecutor(max_workers=1) as executor:
        held = shared.acquire(time.monotonic() + 1)
        try:
            started = time.monotonic()
            waiting = executor.submit(scope.acquire_provider_request, request)
            wait_until(lambda: scope.provider_endpoint_counts(request) == (0, 1))
            assert shared.counts()["active"] == 1
            with pytest.raises(ProviderTimeoutError) as timed_out:
                waiting.result(timeout=3)
            assert timed_out.value.stage == "wall_clock"
            record_property("gateway_capacity_wait_ms", round((time.monotonic() - started) * 1000))
            record_property("partial_endpoint_active", scope.provider_endpoint_counts(request)[0])
            assert scope.provider_endpoint_counts(request) == (0, 0)
            assert shared.counts()["active"] == 1
        finally:
            held.release()


@contextmanager
def _server(observe):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            observe()
            payload = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener:
        thread = threading.Thread(target=listener.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{listener.server_port}"
        finally:
            listener.shutdown()
            thread.join(3)


def test_real_endpoint_wait_does_not_prevent_another_endpoint_from_using_global_slot(tmp_path, record_property):
    blocked, release = threading.Event(), threading.Event()
    physical = []
    active_guard = threading.Lock()
    a_calls = 0

    def held_handler():
        nonlocal a_calls
        with active_guard:
            a_calls += 1
            first = a_calls == 1
            physical.append(shared.counts()["active"])
        if first:
            blocked.set()
            assert release.wait(5)

    def independent_handler():
        with active_guard:
            physical.append(shared.counts()["active"])

    def request(address):
        return http.GatewayRequest(api_base=address, path="/observe", api_key="fixture", headers={},
                                   payload={}, timeout=8, provider_max_concurrent_requests=1)

    with (_server(held_handler) as a, _server(independent_handler) as b,
          shared.gateway_transport_binding(tmp_path, 2), ThreadPoolExecutor(max_workers=3) as executor):
        first_request = request(a)
        first = executor.submit(http.post_json, first_request)
        try:
            assert blocked.wait(4)
            endpoint_wait_started = time.monotonic()
            second = executor.submit(http.post_json, request(a))
            wait_until(lambda: scope.provider_endpoint_counts(first_request) == (1, 1))
            assert shared.counts()["active"] == 1
            third = executor.submit(http.post_json, request(b))
            assert third.result(timeout=5) == {"ok": True}
            assert not second.done()
            record_property("endpoint_wait_observed_lower_bound_ms", round((time.monotonic() - endpoint_wait_started) * 1000))
        finally:
            release.set()
        assert first.result(timeout=5) == second.result(timeout=5) == {"ok": True}
        assert max(physical) == 2
        record_property("gateway_physical_peak", max(physical))
        assert shared.counts()["active"] == 0
        assert scope.provider_endpoint_counts(first_request) == (0, 0)


def test_fair_joint_head_preserves_owner_rotation_and_fifo(tmp_path):
    request = SimpleNamespace(api_base="http://fair.invalid", provider_max_concurrent_requests=1)
    grants = []

    def acquire(label, owner):
        with scope.provider_owner_scope(owner):
            lease = scope.acquire_provider_request(request)
        try:
            grants.append(label)
        finally:
            lease.release()

    with shared.gateway_transport_binding(tmp_path, 1), ThreadPoolExecutor(max_workers=3) as executor:
        with scope.provider_owner_scope("owner-a"):
            first = scope.acquire_provider_request(request)
        try:
            a1 = executor.submit(acquire, "a1", "owner-a")
            wait_until(lambda: scope.provider_endpoint_counts(request) == (1, 1))
            a2 = executor.submit(acquire, "a2", "owner-a")
            wait_until(lambda: scope.provider_endpoint_counts(request) == (1, 2))
            b1 = executor.submit(acquire, "b1", "owner-b")
            wait_until(lambda: scope.provider_endpoint_counts(request) == (1, 3))
            assert shared.counts()["active"] == 1
        finally:
            first.release()
        for worker in (a1, a2, b1):
            worker.result(timeout=5)
        assert grants == ["b1", "a1", "a2"]
        assert shared.counts()["active"] == 0


def test_provisional_gateway_grant_is_returned_when_endpoint_cap_tightens(tmp_path, monkeypatch):
    request = SimpleNamespace(api_base="http://provisional.invalid", provider_max_concurrent_requests=2)
    tighter = SimpleNamespace(api_base=request.api_base, provider_max_concurrent_requests=1)
    got_provisional, finish_probe = threading.Event(), threading.Event()
    state = {}
    original = shared._try_slot

    def probe(root, cursor):
        lease = original(root, cursor)
        if lease and threading.get_ident() == state.get("probe_thread") and not got_provisional.is_set():
            got_provisional.set()
            assert finish_probe.wait(5)
        return lease

    def opener():
        state["probe_thread"] = threading.get_ident()
        return scope.acquire_provider_request(request)

    monkeypatch.setattr(shared, "_try_slot", probe)
    with shared.gateway_transport_binding(tmp_path, 2), ThreadPoolExecutor(max_workers=2) as executor:
        first = scope.acquire_provider_request(request)
        second = executor.submit(opener)
        try:
            assert got_provisional.wait(4)
            third = executor.submit(scope.acquire_provider_request, tighter)
            wait_until(lambda: scope.provider_endpoint_counts(request) == (1, 2))
            assert shared.counts()["active"] == 2
            finish_probe.set()
            wait_until(lambda: shared.counts()["active"] == 1)
            assert scope.provider_endpoint_counts(request) == (1, 2)
            other = shared.acquire(time.monotonic() + 3)
            other.release()
        finally:
            finish_probe.set()
            first.release()
        second.result(timeout=5).release()
        third.result(timeout=5).release()
        assert shared.counts()["active"] == 0
        assert scope.provider_endpoint_counts(request) == (0, 0)


def test_interruption_after_provisional_gateway_grant_releases_both(tmp_path, monkeypatch):
    from agent_py_agent.agent.concurrency import interrupt

    request = SimpleNamespace(api_base="http://cancel-grant.invalid", provider_max_concurrent_requests=1)
    cancelled = threading.Event()
    original = shared._try_slot

    def probe(root, cursor):
        lease = original(root, cursor)
        if lease:
            cancelled.set()
        return lease

    monkeypatch.setattr(shared, "_try_slot", probe)
    monkeypatch.setattr(interrupt, "is_interrupted", cancelled.is_set)
    with shared.gateway_transport_binding(tmp_path, 1):
        with pytest.raises(InterruptedError):
            scope.acquire_provider_request(request)
        assert shared.counts()["active"] == 0
        assert scope.provider_endpoint_counts(request) == (0, 0)
