"""用真实 Gateway HTTP 往返复验读视图和写后自读。"""

import builtins
import contextlib
import hashlib
import http.client
import io
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import pytest
from test_mega_business_api_actions import (
    background_call,
    create_background,
)
from test_mega_business_api_actions import (
    background_http as background_http,
)

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation.background_agents import background_agent_index
from agent_py_agent.agent.gateway_parts import daemon_control, http_handlers
from agent_py_agent.agent.gateway_parts.http_lanes import HTTP_REQUEST_DEADLINE_SECONDS
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPServer
from agent_py_agent.agent.gateway_parts.io import write_gateway_request
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.read_views import ReadView, maintain_gateway_read_views
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


@pytest.fixture
def status_server(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.inbox.mkdir(parents=True)
    paths.processing.mkdir(parents=True)
    server = GatewayHTTPServer(0, paths)
    try:
        yield server
    finally:
        server.stop()


def _http(server, method="GET", path="/status"):
    conn = http.client.HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=2)
    try:
        conn.request(method, path, headers={"X-Gateway-Token": server._local_client_credential})
        response = conn.getresponse()
        return response.status, json.load(response)
    finally:
        conn.close()


def _status(server):
    code, body = _http(server)
    assert code == 200, body
    return body, body["read_views"]["requests"]


def _eventually(fetch, matches):
    limit = time.monotonic() + 5
    while True:
        value = fetch()
        if matches(value):
            return value
        assert time.monotonic() < limit, value
        time.sleep(0.025)


def _first_captured_status(server):
    # 监听与采集并行启动。首张实际采集必须仍在故障注入期间发布。
    return _eventually(
        lambda: _status(server),
        lambda result: result[0]["snapshot"]["version"] > 0 and result[0]["snapshot"]["captured_at"] is not None,
    )


class _ReadAudit:
    """跨 HTTP 与异步刷新线程观察测试根中的写入、侧锁及持久文件。"""

    def __init__(self, monkeypatch, root):
        self.events = []
        self.active = False
        self.root = os.fspath(root)
        descriptors = {}
        capabilities = {name: getattr(os, name).copy() for name in (
            "supports_dir_fd", "supports_fd", "supports_effective_ids", "supports_follow_symlinks",
        )}

        def observe_os(name, wrapper):
            original = getattr(os, name)
            monkeypatch.setattr(os, name, wrapper)
            # 保留 os 原生能力检测，包装观测函数不应改变安全路径的选择。
            for supported in capabilities.values():
                if original in supported:
                    supported.add(wrapper)

        def path_of(path, dir_fd=None):
            if isinstance(path, int):
                return descriptors.get(path, "")
            name = os.fsdecode(path)
            parent = descriptors.get(dir_fd)
            return os.path.abspath(os.path.join(parent, name) if parent is not None else name)

        def record(op, path, dir_fd=None):
            name = path_of(path, dir_fd)
            if self.active and (name == self.root or name.startswith(self.root + os.sep)):
                self.events.append((op, name))

        def mutation(name):
            original = getattr(os, name)

            def observed(path, *args, **kwargs):
                if name in {"rename", "replace"}:
                    record(name, path, kwargs.get("src_dir_fd"))
                    record(name, args[0], kwargs.get("dst_dir_fd"))
                else:
                    record(name, path, kwargs.get("dir_fd"))
                return original(path, *args, **kwargs)

            observe_os(name, observed)

        for operation in ("mkdir", "rename", "replace", "unlink", "rmdir", "chmod"):
            mutation(operation)
        original_open = os.open
        original_close = os.close
        original_connect = sqlite3.connect

        def observed_open(path, flags, *args, **kwargs):
            name = path_of(path, kwargs.get("dir_fd"))
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                record("os.open(write)", name)
            descriptor = original_open(path, flags, *args, **kwargs)
            descriptors[descriptor] = name
            return descriptor

        def observed_close(descriptor):
            descriptors.pop(descriptor, None)
            return original_close(descriptor)

        def stream_opener(original):
            def observed(file, mode="r", *args, **kwargs):
                if any(flag in mode for flag in "wax+"):
                    record("open(write)", file)
                return original(file, mode, *args, **kwargs)
            return observed

        def observed_connect(database, *args, **kwargs):
            name = os.fsdecode(database)
            db_path, _, query = name.removeprefix("file:").partition("?")
            if not kwargs.get("uri") or not {"mode=ro", "immutable=1"}.intersection(query.split("&")):
                record("sqlite3.connect(write)", unquote(db_path))
            return original_connect(database, *args, **kwargs)

        observe_os("open", observed_open)
        observe_os("close", observed_close)
        for name, supported in capabilities.items():
            monkeypatch.setattr(os, name, supported)
        monkeypatch.setattr(io, "open", stream_opener(io.open))
        monkeypatch.setattr(builtins, "open", stream_opener(builtins.open))
        monkeypatch.setattr(sqlite3, "connect", observed_connect)
        try:
            import fcntl
        except ImportError:
            return
        original_flock = fcntl.flock

        def observed_flock(descriptor, operation):
            path = descriptors.get(descriptor)
            if operation & fcntl.LOCK_EX and path is not None:
                record("flock(exclusive)", path)
            return original_flock(descriptor, operation)

        monkeypatch.setattr(fcntl, "flock", observed_flock)

    def inventory(self):
        inventory = {}
        for directory, children, files in os.walk(self.root):
            folder = Path(directory)
            for name in (*children, *files):
                path = folder / name
                stat = path.lstat()
                inventory[path] = (stat.st_dev, stat.st_ino, stat.st_size,
                                   None if name.endswith("-shm") else stat.st_mtime_ns)
        return inventory

    @contextlib.contextmanager
    def observe(self):
        before = self.inventory()
        self.events.clear()
        self.active = True
        try:
            yield
        finally:
            self.active = False
        assert self.events == []
        assert self.inventory() == before


def test_status_cold_refresh_stop_and_hot_read_stay_pure(status_server, monkeypatch):
    server = status_server
    paths = server.paths
    daemon_control.write_pid_record(paths.pid)
    paths.state.write_text(json.dumps({
        "pid": os.getpid(), "status": "running", "started_at": time.time() - 1,
        "process_identity": daemon_control.gateway_process_identity(paths.pid),
    }), encoding="utf-8")
    started = threading.Event()
    release = threading.Event()
    original = http_handlers.gateway_request_counts

    def held_counts(source, *args, **kwargs):
        if source.root == paths.root:
            started.set()
            assert release.wait(8), "计数刷新等待测试释放超时"
        return original(source, *args, **kwargs)

    monkeypatch.setattr(http_handlers, "gateway_request_counts", held_counts)
    audit = _ReadAudit(monkeypatch, paths.root)
    try:
        server.start()
        with audit.observe():
            cold, meta = _first_captured_status(server)
            assert started.wait(2) and not release.is_set()
            assert cold["status"] == "running"
            assert meta["state"] in {"initializing", "unavailable"}, cold
            assert meta["coverage"] != "complete", cold
        code, stop = _http(server, "POST", "/stop")
        assert code == 200, stop
        with audit.observe():
            stopped, view = _status(server)
            assert stopped["status"] == "stopping", stopped
            assert view["state"] != "ready", stopped
            assert not release.is_set()
    finally:
        release.set()
    _eventually(
        lambda: _status(server),
        lambda result: result[0]["snapshot"]["version"] > stopped["snapshot"]["version"]
        and result[1]["state"] == "ready",
    )
    with audit.observe():
        warm, meta = _status(server)
        assert warm["status"] == "stopping"
        assert meta["state"] == "ready" and meta["coverage"] == "complete"
        assert meta["generation"] > 0 and meta["published_at"] > 0


def test_status_corrupt_export_missing_source_never_claims_complete(status_server, monkeypatch):
    server = status_server
    paths = server.paths
    export_dir = paths.root / "read_views" / "status_request_counts"
    export_dir.mkdir(parents=True, exist_ok=True)
    scope_key = hashlib.sha256(str(paths.root).encode()).hexdigest()[:24]
    damaged = export_dir / f"{scope_key}.json"
    damaged.write_bytes(b'{"schema":')
    unavailable = paths.processing.with_name("processing-deliberately-unavailable")
    paths.processing.rename(unavailable)
    audit = _ReadAudit(monkeypatch, paths.root)
    server.start()

    with audit.observe():
        body, meta = _first_captured_status(server)
        assert meta["state"] != "ready", body
        assert meta["coverage"] != "complete", body
        assert not paths.processing.exists()
        assert damaged.read_bytes() == b'{"schema":'


def _roster(server, *, user="business-alice"):
    code, envelope = background_call(server, "background_agents.list", user=user)
    assert code == 200, json.dumps(envelope, ensure_ascii=False)
    return envelope["data"]


def _get_agent(server, identifier, *, user="business-alice"):
    return background_call(server, "background_agents.get", {"agent_id": identifier}, user=user)


def _owner_store(server, user):
    [services] = [service for service in server._business_services.values()
                  if service.owner_id.endswith("/" + user)]
    return services.host.conversation_store


def _publish_indexes(store):
    def budget():
        return RetentionScanBudget(128, 8 * 1024 * 1024, time.monotonic() + 5)

    index = background_agent_index(store)
    assert index.refresh_page(budget=budget())["coverage"] == "complete"
    assert store.session_tasks.refresh_list_index(budget=budget())["coverage"] == "complete"
    return index


def test_business_roster_and_get_recheck_owner_and_do_not_repair(background_http, monkeypatch):
    server, base = background_http
    _, alice = create_background(background_http)
    _, bob = create_background(background_http, user="business-bob")
    identifier = alice["agent_id"]
    for user in ("business-alice", "business-bob"):
        _publish_indexes(_owner_store(server, user))
    audit = _ReadAudit(monkeypatch, base.home_paths.root)

    with audit.observe():
        roster = _eventually(lambda: _roster(background_http),
                             lambda data: data["read_view"]["state"] == "ready")
        assert roster["read_view"]["coverage"] == "complete"
        assert [row["agent_id"] for row in roster["items"]] == [identifier]
        code, envelope = _eventually(lambda: _get_agent(background_http, identifier),
                                     lambda result: result[0] == 200)
        assert envelope["data"]["agent"]["agent_id"] == identifier
        detail = envelope["data"]
        meta = detail["read_view"]
        assert meta["state"] in {"ready", "stale"}, detail
        assert meta["coverage"] == detail["scheduling"]["coverage"], detail
        if meta["state"] == "ready":
            assert meta["coverage"] == "complete", detail
        bob_roster = _eventually(lambda: _roster(background_http, user="business-bob"),
                                 lambda data: data["read_view"]["state"] == "ready")
        assert [row["agent_id"] for row in bob_roster["items"]] == [bob["agent_id"]]
        code, denied = _get_agent(background_http, identifier, user="business-bob")
        assert code == 404 and identifier not in json.dumps(denied), denied

    alice_root = base.home_paths.root / "owners" / "providers" / "feishu" / "users" / "business-alice"
    (alice_root / "owner_status.json").write_text(
        json.dumps({"status": "disabled", "revision": 2}), encoding="utf-8")
    with audit.observe():
        code, denied = _get_agent(background_http, identifier)
        assert code == 403 and identifier not in json.dumps(denied), denied
        code, denied = background_call(background_http, "background_agents.list")
        assert code == 403 and identifier not in json.dumps(denied), denied

    alice_root.rename(alice_root.with_name("alice-deliberately-unavailable"))
    with audit.observe():
        code, denied = background_call(background_http, "background_agents.list")
        assert code == 404 and identifier not in json.dumps(denied), denied
        code, denied = _get_agent(background_http, identifier)
        assert code == 404 and identifier not in json.dumps(denied), denied
        assert not alice_root.exists()


def test_status_reopened_exports_stay_stale_until_real_builder_runs(status_server, monkeypatch):
    server = status_server
    write_gateway_request(server.paths, {"id": "exported-count"})
    server.start()
    original, meta = _eventually(lambda: _status(server), lambda result: result[1]["state"] == "ready")
    assert original["requests"]["pending"] == 1
    export_dir = server.paths.root / "read_views" / "status_request_counts"
    assert not export_dir.exists()
    maintain_gateway_read_views(server.paths)
    _eventually(lambda: list(export_dir.glob("*.json")), bool)

    started, release = threading.Event(), threading.Event()
    count = http_handlers.gateway_request_counts

    def held_counts(source, *args, **kwargs):
        started.set()
        assert release.wait(8), "计数刷新等待测试释放超时"
        return count(source, *args, **kwargs)

    monkeypatch.setattr(http_handlers, "gateway_request_counts", held_counts)
    replacement = GatewayHTTPServer(0, server.paths)
    server.stop()
    audit = _ReadAudit(monkeypatch, server.paths.root)
    try:
        replacement.start()
        with audit.observe():
            body, reopened = _first_captured_status(replacement)
            assert reopened["state"] == "stale", body
            assert started.wait(2) and not release.is_set()
            assert reopened["published_at"] == meta["published_at"]
            assert body["requests"] == original["requests"]
    finally:
        release.set()
        replacement.stop()


@pytest.mark.parametrize("fault", ["held_writer", "db_unavailable"])
def test_cold_roster_under_storage_fault_never_repairs(background_http, monkeypatch, fault):
    server, base = background_http
    _, created = create_background(background_http)
    index = _publish_indexes(_owner_store(server, "business-alice"))
    if fault == "db_unavailable":
        index.path.rename(index.path.with_name(index.path.name + ".held-original"))
        index.path.write_bytes(b"damaged sqlite projection")
    refreshed = threading.Event()
    build = ReadView._build_and_publish

    def record_refresh(view, entry, *args, **kwargs):
        result = build(view, entry, *args, **kwargs)
        if view.name == "business_roster":
            refreshed.set()
        return result

    monkeypatch.setattr(ReadView, "_build_and_publish", record_refresh)
    audit = _ReadAudit(monkeypatch, base.home_paths.root)

    with contextlib.ExitStack() as held:
        if fault == "held_writer":
            held.enter_context(locked_json_path(index.path))
            conn = held.enter_context(contextlib.closing(sqlite3.connect(index.path)))
            conn.execute("BEGIN EXCLUSIVE")
        with audit.observe():
            start = time.monotonic()
            first = _roster(background_http)
            assert time.monotonic() - start < 2, first
            assert refreshed.wait(2), "名册刷新卡在持有的 SQLite 写事务或侧锁"
            result = _roster(background_http)
            view = result["read_view"]
            # 已发布数据若可无锁读取，可完整；没有行时不能声称完整。
            if view["state"] == "ready":
                assert fault == "held_writer"
                assert [row["agent_id"] for row in result["items"]] == [created["agent_id"]]
            else:
                assert view["state"] in {"initializing", "stale", "unavailable"}, result
                assert view["coverage"] != "complete", result
            if fault == "db_unavailable":
                assert index.path.read_bytes() == b"damaged sqlite projection"


def test_create_then_same_actor_lists_committed_identity_within_deadline(background_http, monkeypatch):
    server, base = background_http
    params, initial = create_background(background_http)
    _publish_indexes(_owner_store(server, "business-alice"))
    old = _eventually(lambda: _roster(background_http),
                      lambda data: data["read_view"]["state"] == "ready")
    started, release, published = threading.Event(), threading.Event(), threading.Event()
    build = ReadView._build_and_publish

    def held_build(view, entry, *args, **kwargs):
        if view.name != "business_roster":
            return build(view, entry, *args, **kwargs)
        started.set()
        assert release.wait(3 * HTTP_REQUEST_DEADLINE_SECONDS), "名册刷新等待测试释放超时"
        result = build(view, entry, *args, **kwargs)
        published.set()
        return result

    monkeypatch.setattr(ReadView, "_build_and_publish", held_build)
    code, result = background_call(background_http, "background_agents.create",
                                   {**params, "name": "刚提交的身份"}, idempotency_key="ryw")
    assert code == 200, result
    identifier = result["data"]["agent"]["agent_id"]
    audit = _ReadAudit(monkeypatch, base.home_paths.root)
    try:
        with audit.observe():
            began = time.monotonic()
            latest = _roster(background_http)
            assert time.monotonic() - began < HTTP_REQUEST_DEADLINE_SECONDS, latest
            assert started.wait(2) and not release.is_set()
            assert {row["agent_id"] for row in latest["items"]} == {initial["agent_id"], identifier}
            assert latest["read_view"]["state"] == "stale", latest
            assert latest["read_view"]["applied_seq"] == old["read_view"]["applied_seq"], latest
            assert latest["coverage"] == "partial" and latest["next_cursor"] is None

        # 独立维护先完成覆盖，再释放读取构建器。否则构建器可如实读到维护中的不完整页。
        _publish_indexes(_owner_store(server, "business-alice"))
    finally:
        release.set()

    with audit.observe():
        assert published.wait(HTTP_REQUEST_DEADLINE_SECONDS), "维护后名册没有发布"
        covered = _eventually(lambda: _roster(background_http), lambda data: (
            data["read_view"]["coverage"] == "complete"
            and data["read_view"]["applied_seq"] > old["read_view"]["applied_seq"]
        ))
        assert {row["agent_id"] for row in covered["items"]} == {initial["agent_id"], identifier}
