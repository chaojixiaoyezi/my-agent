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
        publisher._wake.set()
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
            server.status_publisher._wake.set()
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


@pytest.mark.parametrize("finished_before_stop", [True, False])
def test_status_counts_wake_once_for_new_complete_frame_without_maintenance(tmp_path, monkeypatch, finished_before_stop):
    import os
    from queue import Queue
    from threading import Event, current_thread
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import http_handlers, read_views
    from agent_py_agent.agent.gateway_parts.io import write_gateway_request
    from agent_py_agent.agent.gateway_parts.read_views import ReadView
    from agent_py_agent.tests.test_gateway_identity_trust import _server
    from agent_py_agent.tests.test_v13_w2_status_result_contract import _wire

    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        server = _server(tmp_path)
        paths = server.paths
        write_gateway_request(paths, {"id": "a"})
        jobs, builds, parked, wakes = Queue(), Queue(), Queue(), Queue()
        count = http_handlers.gateway_request_counts
        build = ReadView._build_and_publish
        init = GatewayStatusPublisher.__init__
        scandir = os.scandir
        deny = Event()

        def observe_publisher(publisher, *args):
            init(publisher, *args)
            event = publisher._wake

            def wait(interval):
                # 隔离周期超时；显式 tick 与实际发布通知仍走原 Event。
                parked.put(interval)
                event.wait()

            def set_wake():
                wakes.put(None)
                event.set()

            publisher._wake = SimpleNamespace(wait=wait, set=set_wake, clear=event.clear)

        def scan(path):
            if deny.is_set() and path == paths.inbox and current_thread().name == "read-view-status_request_counts":
                raise PermissionError("test inbox scandir refused")
            return scandir(path)

        def controlled_counts(*args, **kwargs):
            job = jobs.get(timeout=5)
            early = count(*args, **kwargs) if job.freeze_counts else None
            job.entered.set()
            assert job.release.wait(5)
            return early if job.freeze_counts else count(*args, **kwargs)

        def observed_build(view, entry, **kwargs):
            frame = build(view, entry, **kwargs)
            if view.name == "status_request_counts":
                builds.put((frame, entry.last_error))
            return frame

        def read():
            code, body = _wire(server, "/status", credential="")
            assert code == 200
            return body["read_views"]["requests"]["state"], body["requests"].get("pending")

        def plan(*, freeze_counts=False):
            job = SimpleNamespace(entered=Event(), release=Event(), freeze_counts=freeze_counts)
            jobs.put(job)
            releases.append(job.release)
            return job

        def tick():
            publisher._wake.set()
            wakes.get(timeout=5)

        def wait_parked():
            assert parked.get(timeout=5) == http_handlers._STATUS_COUNTS_REFRESH_SECONDS

        releases = []
        clock_offset = [0.0]
        real_time = read_views.time
        monkeypatch.setattr(
            read_views,
            "time",
            SimpleNamespace(monotonic=lambda: real_time.monotonic() + clock_offset[0], time=real_time.time, sleep=real_time.sleep),
        )
        monkeypatch.setattr(GatewayStatusPublisher, "__init__", observe_publisher)
        monkeypatch.setattr(http_handlers, "gateway_request_counts", controlled_counts)
        monkeypatch.setattr(ReadView, "_build_and_publish", observed_build)
        monkeypatch.setattr(os, "scandir", scan)
        cold = plan()
        server.start()
        publisher = server.status_publisher
        try:
            assert cold.entered.wait(5)
            wait_parked()
            assert read() == ("initializing", None)
            # 构建在连续两次采样后仍未结束，最后一次订阅仍能接到发布。
            tick()
            wait_parked()
            assert read() == ("initializing", None)
            cold.release.set()
            frame, error = builds.get(timeout=5)
            assert frame.coverage == "complete" and not error
            wakes.get(timeout=5)
            wait_parked()
            assert read() == ("ready", 1)
            assert wakes.empty()

            for request_id, previous, pending in (("b", 1, 2), ("c", 2, 3), ("c", 3, 3)):
                previous_frame = frame
                job = plan()
                write_gateway_request(paths, {"id": request_id})
                tick()
                assert job.entered.wait(5)
                wait_parked()
                assert read() == ("stale", previous)
                job.release.set()
                frame, error = builds.get(timeout=5)
                assert frame.coverage == "complete" and not error
                if pending == previous:
                    assert frame is not previous_frame and frame.generation == previous_frame.generation
                wakes.get(timeout=5)
                wait_parked()
                assert read() == ("ready", pending)
                assert wakes.empty()

            partial = plan(freeze_counts=True)
            write_gateway_request(paths, {"id": "d"})
            tick()
            assert partial.entered.wait(5)
            wait_parked()
            write_gateway_request(paths, {"id": "e"})
            partial.release.set()
            frame, error = builds.get(timeout=5)
            assert frame.coverage == "partial" and not error
            assert wakes.empty()
            assert read() == ("stale", 3)

            bad = plan()
            deny.set()
            tick()
            assert bad.entered.wait(5)
            wait_parked()
            assert read()[0] == "stale"
            bad.release.set()
            _, error = builds.get(timeout=5)
            assert error == "PermissionError"
            assert wakes.empty()
            deny.clear()
            clock_offset[0] += max(read_views.READ_VIEW_WRITE_WAIT_SECONDS, http_handlers._STATUS_COUNTS_REFRESH_SECONDS) + 0.5

            paths.processing.rmdir()
            tick()
            frame, error = builds.get(timeout=5)
            assert frame.coverage == "unavailable" and not error
            wait_parked()
            assert wakes.empty()
            # 即使首次采集超出等待预算，完成后的下一拍也必须报告不可用。
            tick()
            wait_parked()
            assert read() == ("unavailable", 3)  # 标注不可用，仍保留上个完整快照的数值。
            assert wakes.empty()

            paths.processing.mkdir()
            # 停机前已数完和停机时仍未数完都不能唤醒或替换最终发布值。
            late = plan(freeze_counts=finished_before_stop)
            tick()
            assert late.entered.wait(5)
            wait_parked()
            last = publisher.current
            server.stop()
            wakes.get(timeout=5)  # 停止信号
            late.release.set()
            frame, error = builds.get(timeout=5)
            expected = ("complete", 5) if finished_before_stop else ("unavailable", 3)
            assert not error and (frame.coverage, frame.data["pending"]) == expected
            assert publisher.current is last and wakes.empty()
        finally:
            for release in releases:
                release.set()
            if publisher._thread.is_alive():
                server.stop()
        assert not publisher._thread.is_alive()
