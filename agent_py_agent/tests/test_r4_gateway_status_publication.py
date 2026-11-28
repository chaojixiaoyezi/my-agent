"""真实发布线程与持久化边界的确定性交错；权限和车道另经真实 HTTP 测试。"""
from __future__ import annotations

import json
import time
from queue import Queue

import pytest

from agent_py_agent.agent.gateway_parts import status_publication
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.status_publication import GatewayStatusPublisher


def _value(pending):
    return {"status": "running", "requests": {"pending": pending}, "read_views": {"requests": {"coverage": "complete"}},
            "default_model": "owner-private", "model_configured": True}


@pytest.fixture
def publication():
    entered, samples = Queue(), Queue()

    def collect():
        entered.put(None)
        sample = samples.get(timeout=5)
        if isinstance(sample, BaseException):
            raise sample
        return sample

    # 测试由 Event 的显式刷新驱动；不依赖调度延迟推断是否完成发布。
    publisher = GatewayStatusPublisher(collect, 60)
    publisher.start()
    entered.get(timeout=5)

    def publish(value):
        publisher.request_refresh()
        samples.put(value)
        entered.get(timeout=5)
        return publisher.current

    try:
        yield publisher, publish
    finally:
        publisher.stop()
        samples.put(_value(0))
        publisher.join(5)
        assert not publisher._thread.is_alive()


def test_unrequested_cold_snapshot_recovers_from_failed_refresh(publication):
    publisher, publish = publication
    cold = json.loads(publisher.current.public)
    assert cold["status"] == "unknown" and cold["requests"] == {}
    assert cold["snapshot"]["version"] == 0 and cold["snapshot"]["captured_at"] is None
    assert cold["snapshot"]["coverage"] == "warming"

    missing = publish(OSError("private-source-name"))
    body = json.loads(missing.public)
    assert (body["snapshot"]["coverage"], body["snapshot"]["error_type"]) == ("unavailable", "OSError")
    assert missing.captured_at is None and b"private-source-name" not in missing.public

    live = publish(_value(1))
    trusted, public = json.loads(live.trusted), json.loads(live.public)
    assert trusted["default_model"] == "owner-private" and public["default_model"] == ""
    assert trusted["snapshot"] == public["snapshot"] and public["snapshot"]["coverage"] == "complete"

    failed = publish(OSError("private-source-name"))
    body = json.loads(failed.public)
    assert failed.version > live.version and failed.captured_at == live.captured_at
    assert body["requests"] == {"pending": 1} and body["snapshot"]["coverage"] == "stale"
    assert b"owner-private" not in failed.public and b"private-source-name" not in failed.public

    recovered = publish(_value(2))
    body = json.loads(recovered.public)
    assert recovered.version > failed.version and recovered.captured_at >= live.captured_at
    assert "error_type" not in body["snapshot"]
    assert body["requests"] == {"pending": 2} and body["snapshot"]["coverage"] == "complete"


@pytest.mark.parametrize("source", ["requests", "health"])
def test_complete_counts_do_not_hide_older_source_samples(publication, source):
    _, publish = publication
    value = _value(2)
    if source == "requests":
        value["read_views"]["requests"]["state"] = "stale"
    else:
        value["health"] = {"sampled": {"state": "initializing", "published_at": None}}
    body = json.loads(publish(value).public)
    assert body["requests"] == {"pending": 2}
    assert body["snapshot"]["coverage"] == "partial"


def test_acknowledged_same_process_stop_survives_older_collector(publication):
    publisher, publish = publication
    live = publish(_value(1))
    identity = build_process_identity()
    marker = {"target_process": identity, "requested_at": time.time()}
    publisher.note_stopping({"requested_at": marker["requested_at"]})
    assert publisher.current is live
    for other in ({"pid": identity["pid"] + 1}, {"host_id": "another-host"}):
        publisher.note_stopping({**marker, "target_process": {**identity, **other}})
        assert publisher.current is live
    if identity["start_time"] is not None:
        publisher.note_stopping({**marker, "target_process": {**identity, "start_time": "old-generation"}})
        assert publisher.current is live

    publisher.note_stopping(marker)
    ack = publisher.current
    assert ack.version == live.version + 1
    for body in (ack.public, ack.trusted):
        assert json.loads(body)["status"] == "stopping"
    returned = publish(_value(2))
    assert json.loads(returned.trusted)["status"] == "stopping" and json.loads(returned.public)["requests"] == {"pending": 2}
    publisher.note_stopping(marker)
    assert publisher.current is returned

def test_unstarted_and_repeated_start_keep_one_publisher_thread(publication):
    dormant = GatewayStatusPublisher(lambda: _value(0), 60)
    assert dormant._thread is None
    dormant.stop()
    dormant.join(0)
    dormant.start()
    assert dormant._thread is None

    live, _ = publication
    worker = live._thread
    assert worker.is_alive()
    live.start()
    assert live._thread is worker


def test_publisher_start_failure_closes_real_listener(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_gateway_identity_trust import _server

    server = _server(tmp_path)
    failure = RuntimeError("test thread start unavailable")
    handles = []

    def fail_start(*args):
        handles.extend((server.server, server._thread))
        raise failure

    monkeypatch.setattr(status_publication, "start_gateway_loop_thread", fail_start)
    with pytest.raises(RuntimeError) as exc:
        server.start()
    assert exc.value is failure
    listener, service_thread = handles
    assert listener.fileno() == -1 and not service_thread.is_alive()
    assert server.server is None and server.status_publisher._thread is None


def test_concurrent_status_clients_read_one_frame_while_state_writer_holds_lock(tmp_path, monkeypatch):
    import sqlite3
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.gateway_parts import http_handlers
    from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
    from agent_py_agent.tests._gateway_status_sampling import wait_status_wire
    from agent_py_agent.tests.test_gateway_identity_trust import _TOKEN, _server
    from agent_py_agent.tests.test_v13_w2_status_result_contract import _wire

    server = _server(tmp_path)
    state = server.paths.state
    state.write_text('{"status":"starting"}')
    entered, workers = Event(), 6
    ready = Barrier(workers)
    observed = []

    # 探针只在实际 HTTP 工作线程执行原路由时生效，客户端、持锁写者和后台采集不参与计数。
    dispatch = GatewayHTTPHandler._dispatch_gateway_route

    def audited(handler, method):
        calls = []

        def observe(_frame, event, fn):
            if event == "c_call" and (
                (fn.__module__ in {"posix", "nt", "os", "_io", "io", "builtins"} and fn.__name__ in
                 {"open", "open_code", "stat", "lstat", "fstat", "read", "pread", "listdir", "scandir", "readlink"})
                or (fn.__module__ in {"fcntl", "msvcrt"} and fn.__name__ in {"flock", "lockf", "locking"})
                or (fn.__module__ in {"sqlite3", "_sqlite3"} and fn.__name__ == "connect")
                or isinstance(getattr(fn, "__self__", None), (sqlite3.Connection, sqlite3.Cursor))
            ):
                calls.append(fn.__name__)

        previous = sys.getprofile()
        sys.setprofile(observe)
        try:
            return dispatch(handler, method)
        finally:
            sys.setprofile(previous)
            observed.append(calls)

    def read():
        return _wire(server, "/status", credential="")

    def client(index):
        ready.wait(timeout=5)
        return _wire(server, "/status", credential=_TOKEN if index % 2 else "")

    original = http_handlers._read_state_report

    def read_after_writer(path):
        entered.set()
        with locked_json_path(path):
            return original(path)

    server.start()
    try:
        wait_status_wire(read, lambda reply: reply[1]["status"] == "starting", server.status_publisher)
        with locked_json_path(state):
            monkeypatch.setattr(http_handlers, "_read_state_report", read_after_writer)
            server.status_publisher.request_refresh()
            assert entered.wait(5)
            state.write_text('{"status":"running"}')
            code, frozen = read()
            assert code == 200 and frozen["status"] == "starting" and frozen["snapshot"]["version"] > 0
            with monkeypatch.context() as patch, ThreadPoolExecutor(workers) as clients:
                patch.setattr(GatewayHTTPHandler, "_dispatch_gateway_route", audited)
                replies = list(clients.map(client, range(workers)))
            assert observed == [[] for _ in range(workers)]
            assert all(code == 200 and body["snapshot"] == frozen["snapshot"] and body["status"] == "starting"
                       for code, body in replies)
        _, fresh = wait_status_wire(read, lambda reply: reply[1]["status"] == "running", server.status_publisher)
        assert fresh["snapshot"]["version"] > frozen["snapshot"]["version"]
    finally:
        server.stop()
