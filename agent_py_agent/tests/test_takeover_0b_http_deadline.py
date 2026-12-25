"""L07 使用真实 Gateway handler、TCP 请求与原文件锁验证回执。"""
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.concurrency.lock_order import LockLevel
from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    control_operation_service,
    http_handlers,
    http_lanes,
    http_service,
    input_delivery_service,
    io,
)
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.business_stream_pool import BusinessStreamPool
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    gateway_control_operation_path,
)
from agent_py_agent.agent.gateway_parts.http_lanes import (
    HTTP_REQUEST_DEADLINE_SECONDS as PRODUCTION_REQUEST_DEADLINE_SECONDS,
)
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    gateway_input_receipt_path,
    reconcile_gateway_input_request,
)
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    locked_file_transition,
    try_locked_file_transition,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    ProjectionReadUnavailableError,
    RecoveryPendingIndex,
)
from agent_py_agent.agent.gateway_parts.request_worker import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.status_publication import GatewayStatusPublisher
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, kept_paths, kept_text


@pytest.fixture
def gateway_queue_seconds(request):
    return getattr(request, "param", None)


@pytest.fixture(params=[0, 2], ids=["shared-pool", "separate-lanes"])
def server(tmp_path, monkeypatch, request, gateway_queue_seconds):
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(http_lanes, "HTTP_STATUS_LANE_DEADLINE_SECONDS", 0.15)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    kept_files.enable_gateway_on_startup(paths.root)  # 真的网关一启动就换进库里，第一条消息不替它换
    service = http_service.GatewayHTTPServer(0, paths)
    # 控制状态读取只需存在本机宿主，争用发生在读取回执时。
    service.agent = object()
    service.auth_middleware = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True), auth_token="wire-test")
    service.status_publisher = GatewayStatusPublisher(
        lambda: http_handlers.collect_gateway_status(
            service, watch_counts=service.status_publisher.watch_refresh
        ),
        http_handlers._STATUS_COUNTS_REFRESH_SECONDS,
    )
    monkeypatch.setattr(http_service, "_server_instance", service)
    config = (None if gateway_queue_seconds is None else
              SimpleNamespace(gateway_http_queue_timeout_seconds=gateway_queue_seconds))
    listener = GatewayBoundedHTTPServer(
        ("127.0.0.1", 0), http_service.GatewayHTTPHandler, control_lane_workers=request.param, config=config,
    )
    thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        bound = (listener.server_address, paths)
        assert _request(bound, "GET", "/status")[0] == 200
        yield bound
    finally:
        listener.shutdown()
        listener.server_close()
        service.stop()
        thread.join(2)
        assert not thread.is_alive()


@contextmanager
def _hold_lock(lock, *, max_hold_seconds=4):
    ready, release = threading.Event(), threading.Event()

    def hold():
        with lock:
            ready.set()
            release.wait(max_hold_seconds)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    try:
        assert ready.wait(2)
        yield
    finally:
        release.set()
        thread.join(2)
        assert not thread.is_alive()


def _request(server, method, path, body=None, *, user=None):
    headers = {"X-Gateway-Token": "wire-test"}
    if user is not None:
        headers.update({"X-Channel": "feishu", "X-User-Id": user})
    client = HTTPConnection(*server[0], timeout=6)
    started = time.monotonic()
    try:
        client.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        response = client.getresponse()
        return response.status, response.headers, response.read(), time.monotonic() - started
    finally:
        client.close()


def _assert_prestart(response, *, head=False):
    status, headers, raw, elapsed = response
    assert status == 503
    assert headers["Retry-After"] == "1"
    assert elapsed < 1.2
    if head:
        assert not raw
        assert int(headers["Content-Length"]) > 0
    else:
        body = json.loads(raw)
        assert body["error_code"] == "GATEWAY_LOCK_BUSY"
        assert body["effect_outcome"] == "not_started"
        assert body["retryable"] is True


@pytest.mark.parametrize("route", ["ask-legacy", "ask", "ask-nested", "input-status", "control-status"])
def test_genuine_handler_reports_prestart_busy(server, route, monkeypatch):
    _, paths = server
    if route == "ask-legacy":
        request_id = "legacy-wire"
        monkeypatch.setattr(http_service, "_generate_request_id", lambda: request_id)
        http_service._server_instance.agent = None
        lock = kept_files.transaction(paths.root, scope="gateway")
        method, path, body = "POST", "/ask", {"goal": "check legacy transport"}
    elif route.startswith("ask"):
        request_id, _ = http_input_identity(user_id="admin", channel="chat", conversation_id="default", message_id="wire")
        if route == "ask-nested":
            http_service._server_instance.agent = None
            lock = kept_files.transaction(paths.root, scope="gateway")
        else:
            lock = gateway_turn_transition(paths, request_id)
        method, path = "POST", "/ask"
        body = {"goal": "check transport", "metadata": {"message_id": "wire"}}
    else:
        request_id = "gwctl-msg-" + "a" * 32 if route == "control-status" else "wire-held"
        record = {
            "input-status": lambda: gateway_input_receipt_path(paths, request_id),
            "control-status": lambda: gateway_control_operation_path(paths, request_id),
        }[route]()
        write_json_file_atomic(record, {"id": request_id})
        lock = locked_file_transition(record)
        method, path, body = "GET", f"/{route}/{request_id}", None
    with _hold_lock(lock):
        response = _request(server, method, path, body)
        if route == "input-status":
            status, headers, raw, elapsed = response
            diagnostic = json.loads(raw)
            assert status == 503 and elapsed < 1.2 and "Retry-After" not in headers
            assert diagnostic["error_code"] == "INPUT_STATUS_UNAVAILABLE"
            assert diagnostic["reason"] == "INPUT_RECEIPT_SCHEMA_UNSUPPORTED"
            assert diagnostic["effect_outcome"] == "not_started"
        else:
            _assert_prestart(response)
    if route.startswith("ask"):
        assert not kept_paths(paths.inbox, "*.json")
        assert not kept_exists(gateway_input_receipt_path(paths, request_id))



def test_result_pending_then_invalid_committed_terminal_without_waiting_for_sidecar(server):
    _, paths = server
    request_id = "wire-result-publication"
    write_json_file_atomic(paths.inbox / f"{request_id}.json", {"id": request_id})
    terminal = paths.terminal / f"{request_id}.json"
    response_path = paths.responses / terminal.name
    request = f"/result/{request_id}"
    with _hold_lock(locked_file_transition(terminal)):
        status, _, raw, _ = _request(server, "GET", request)
        assert status == 202
        assert json.loads(raw)["status"] == "queued"
        assert not terminal.exists() and not response_path.exists()

    write_json_file_atomic(terminal, {"id": request_id})
    original = terminal.read_bytes()
    with _hold_lock(locked_file_transition(terminal)):
        status, _, raw, _ = _request(server, "GET", request)
        body = json.loads(raw)
        assert status == 500 and body["request_id"] == request_id
        assert body["result_load_error"]["category"] == "data_corruption"
        assert body["result_load_error"]["context"] == "gateway.http_terminal_archive.read"
        assert terminal.read_bytes() == original and not response_path.exists()




def test_started_input_replies_before_unlock_and_original_recovery_materializes_once(server, monkeypatch):
    _, paths = server
    http_service._server_instance.agent = None
    request_id, _ = http_input_identity(
        user_id="owner-a", channel="feishu", conversation_id="default", message_id="cleanup",
    )
    queue_path = paths.inbox / f"{request_id}.json"
    receipt_path = gateway_input_receipt_path(paths, request_id)
    projection = RecoveryPendingIndex(paths.root)
    write_json_file_atomic(paths.inbox / "other-owner.json", {"id": "other-owner", "user_id": "owner-b"})
    ask = {"goal": "materialize once", "metadata": {"message_id": "cleanup"}}
    hold_started, release_hold = threading.Event(), threading.Event()

    def hold_gateway_write():
        with kept_files.transaction(paths.root, scope="gateway"):
            hold_started.set()
            release_hold.wait(4)

    holder = None

    def turn_is_gone(*_args, **_kwargs):
        nonlocal holder
        holder = threading.Thread(target=hold_gateway_write, daemon=True)
        holder.start()
        assert hold_started.wait(2)

    # 受理时看到有进行中的回合，回执先单独落盘；真去接话时回合已经结束，改排队又正好碰上库被占住。
    monkeypatch.setattr(http_handlers, "_active_turn_can_take", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(http_handlers, "_route_ask_to_active_turn", turn_is_gone)
    try:
        status, headers, data, elapsed = _request(server, "POST", "/ask", ask, user="owner-a")
        assert elapsed < 1.2
        assert status == 503 and headers.get("Retry-After") is None
        body = json.loads(data)
        assert body["effect_outcome"] == "unknown" and body["retryable"] is False
        assert body["request_id"] == request_id
        assert body["status_path"] == f"/input-status/{request_id}"
        assert body["reconciliation_owner"] == "gateway_input_reconcile"
        assert not kept_exists(queue_path)
        assert json.loads(kept_text(receipt_path))["state"] == "pending"
        assert [key for key, _ in projection.page("receipt")] == [request_id]
        status, _, data, _ = _request(server, "GET", body["status_path"], user="owner-a")
        assert status == 200 and json.loads(data)["input_state"] == "pending"
        assert _request(server, "GET", "/result/other-owner", user="owner-b")[0] == 202
        assert _request(server, "GET", "/status")[0] == 200
    finally:
        release_hold.set()
        if holder is not None:
            holder.join(2)
            assert not holder.is_alive()
    store = ConversationStore(paths.root / "conversation")
    assert reconcile_gateway_input_request(paths, request_id=request_id, conversation_store=store) == "queued"
    version = (kept_files.stat(queue_path).st_mtime_ns, kept_bytes(queue_path))
    assert reconcile_gateway_input_request(paths, request_id=request_id, conversation_store=store) == "queued"
    assert (kept_files.stat(queue_path).st_mtime_ns, kept_bytes(queue_path)) == version
    assert [item.stem for item in kept_paths(paths.inbox, f"{request_id}*.json")] == [request_id]


@pytest.mark.parametrize("user", [None, "owner-a"], ids=["local", "feishu"])
def test_input_receipt_finishes_after_published_inbox_crosses_http_deadline(server, monkeypatch, user):
    _, paths = server
    http_service._server_instance.agent = None
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", PRODUCTION_REQUEST_DEADLINE_SECONDS)
    request_id, _ = http_input_identity(
        user_id=user or "admin", channel="feishu" if user else "chat",
        conversation_id="default", message_id="late-inbox",
    )
    queue_path = paths.inbox / f"{request_id}.json"
    status_path = f"/input-status/{request_id}"
    ask = {"goal": "verify input receipt", "delivery_intent": "queue", "metadata": {"message_id": "late-inbox"}}
    published, finish = threading.Event(), threading.Event()
    real_monotonic = time.monotonic
    publisher_scope = None
    write = input_delivery_service.write_json_file_atomic

    def advance_only_original_post():
        now = real_monotonic()
        if publisher_scope is not None and io._gateway_request_deadline() is publisher_scope:
            return now + PRODUCTION_REQUEST_DEADLINE_SECONDS
        return now

    def pause_after_publication(path, payload, **kwargs):
        nonlocal publisher_scope
        write(path, payload, **kwargs)
        if path == queue_path:
            publisher_scope = io._gateway_request_deadline()
            published.set()
            assert finish.wait(4)

    monkeypatch.setattr(time, "monotonic", advance_only_original_post)
    monkeypatch.setattr(input_delivery_service, "write_json_file_atomic", pause_after_publication)
    with ThreadPoolExecutor(1) as pool:
        post = pool.submit(_request, server, "POST", "/ask", ask, user=user)
        try:
            assert published.wait(4)
            # 请求和回执是一笔提交：提交之前谁也看不到半份受理。
            assert _request(server, "GET", status_path, user=user)[0] == 404
            assert not kept_exists(queue_path)
        finally:
            finish.set()
        status, _, data, _ = post.result(timeout=4)
    assert kept_exists(queue_path)
    assert status == 202 and json.loads(data)["input_state"] == "queued"
    status, _, data, _ = _request(server, "GET", status_path, user=user)
    assert status == 200 and json.loads(data)["input_state"] == "queued"
    version = (kept_files.stat(queue_path).st_mtime_ns, kept_bytes(queue_path))
    status, _, data, _ = _request(server, "POST", "/ask", ask, user=user)
    assert status == 202 and json.loads(data)["request_id"] == request_id
    assert (kept_files.stat(queue_path).st_mtime_ns, kept_bytes(queue_path)) == version


def test_a_first_input_waits_for_the_gateway_database_no_longer_than_its_request(server):
    _, paths = server
    http_service._server_instance.agent = None
    ask = {"goal": "verify a busy database", "delivery_intent": "queue", "metadata": {"message_id": "busy-database"}}
    with closing(sqlite3.connect(paths.root / "gateway_state.sqlite3", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        _assert_prestart(_request(server, "POST", "/ask", ask))
    status, _, data, _ = _request(server, "POST", "/ask", ask)
    assert status == 202 and kept_exists(paths.inbox / f"{json.loads(data)['request_id']}.json")


@pytest.mark.parametrize("gateway_queue_seconds", [0.6], indirect=True)
def test_acceptance_that_expires_before_its_commit_leaves_nothing_and_may_be_sent_again(
    server, monkeypatch, gateway_queue_seconds,
):
    _, paths = server
    http_service._server_instance.agent = None
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", PRODUCTION_REQUEST_DEADLINE_SECONDS)
    request_id, _ = http_input_identity(
        user_id="admin", channel="chat", conversation_id="default", message_id="expired-commit",
    )
    queue_path = paths.inbox / f"{request_id}.json"
    receipt_path = gateway_input_receipt_path(paths, request_id)
    write = input_delivery_service.write_json_file_atomic
    real_monotonic = time.monotonic
    expired_scope = None
    expired_at = None

    def advance_only_expired_post():
        if expired_scope is not None and io._gateway_request_deadline() is expired_scope:
            return expired_at
        return real_monotonic()

    def expire_before_receipt_publish(path, payload, **kwargs):
        nonlocal expired_scope, expired_at
        if path == receipt_path and payload.get("state") == "queued":
            expired_at = kwargs["deadline"]
            assert kept_exists(queue_path) and expired_at > real_monotonic()  # 同一笔提交里自己看得到
            assert expired_at - real_monotonic() == pytest.approx(gateway_queue_seconds, abs=0.1)
            expired_scope = io._gateway_request_deadline()
        return write(path, payload, **kwargs)

    monkeypatch.setattr(time, "monotonic", advance_only_expired_post)
    monkeypatch.setattr(input_delivery_service, "write_json_file_atomic", expire_before_receipt_publish)
    ask = {"goal": "verify exhausted commit", "delivery_intent": "queue", "metadata": {"message_id": "expired-commit"}}
    _assert_prestart(_request(server, "POST", "/ask", ask))
    assert expired_scope is not None
    assert _request(server, "GET", f"/input-status/{request_id}")[0] == 404
    assert not kept_exists(queue_path) and not kept_exists(receipt_path)
    monkeypatch.setattr(input_delivery_service, "write_json_file_atomic", write)
    status, _, data, _ = _request(server, "POST", "/ask", ask)
    assert status == 202 and json.loads(data)["request_id"] == request_id
    store = ConversationStore(paths.root / "conversation")
    version = (kept_files.stat(queue_path).st_mtime_ns, kept_bytes(queue_path))
    assert reconcile_gateway_input_request(paths, request_id=request_id, conversation_store=store) == "queued"
    assert (kept_files.stat(queue_path).st_mtime_ns, kept_bytes(queue_path)) == version



def test_started_control_replies_before_unlock_and_status_closes_without_reexecution(server, tmp_path, monkeypatch):
    _, paths = server
    http_service._server_instance.agent = SimpleAgent(AgentConfig(model_backend="echo"), tmp_path / "control-agent")
    effects = []
    effect_path = paths.root / "control-effect.json"

    def apply_once(_agent, _paths, command, _scope):
        from agent_py_agent.agent.settings.thread_setting_write import setting_updater

        # 模拟设置事务通过 CAS 后的更新点，仍由生产回执逻辑发布 executing。
        setting_updater(lambda current: current)(SimpleNamespace(thread_id="control-cleanup"))
        effects.append(command.kind)
        write_json_file_atomic(effect_path, {"kind": command.kind, "effects": len(effects)})
        with gateway_turn_transition(paths, "control-cleanup"):
            return ConversationControlResult(command.kind, True, "已处理")

    monkeypatch.setattr(control_operation_service, "execute_gateway_conversation_control", apply_once)
    control = {"command": "/verbose on", "metadata": {"message_id": "control-cleanup"}}
    with _hold_lock(gateway_turn_transition(paths, "control-cleanup")):
        status, headers, data, elapsed = _request(server, "POST", "/control", control)
        assert elapsed < 1.2 and status == 503 and headers.get("Retry-After") is None
        body = json.loads(data)
        assert body["effect_outcome"] == "unknown" and body["retryable"] is False
        assert body["status_path"] == f"/control-status/{body['operation_id']}"
        assert body["reconciliation_owner"] == "gateway_control_status_reconcile"
        assert effects == ["verbose"]
        durable = gateway_control_operation_path(paths, body["operation_id"])
        receipt = json.loads(durable.read_text())
        assert receipt["state"] == "executing"
        assert receipt["conversation_thread_id"] == "control-cleanup"
        assert _request(server, "GET", "/status")[0] == 200
    status, _, data, _ = _request(server, "GET", body["status_path"])
    assert status == 200 and json.loads(data)["control_state"] == "terminal_unknown"
    version = (durable.stat().st_ino, durable.stat().st_mtime_ns, durable.read_bytes())
    assert _request(server, "GET", body["status_path"])[0] == 200
    assert (durable.stat().st_ino, durable.stat().st_mtime_ns, durable.read_bytes()) == version
    assert _request(server, "POST", "/control", control)[0] in {200, 202}
    assert effects == ["verbose"] and json.loads(effect_path.read_text())["effects"] == 1


def _read_sse_frame(response):
    frame = []
    while line := response.readline():
        if line == b"\n":
            return b"".join(frame)
        frame.append(line)
    return b"".join(frame)


@pytest.mark.parametrize("detached", [False, True], ids=["inline", "detached"])
@pytest.mark.parametrize("published", [False, True], ids=["pending", "published"])
def test_committed_sse_observes_terminal_publication_without_second_headers(server, detached, published):
    _, paths = server
    service = http_service._server_instance
    service.agent = None
    if detached:
        service.business_stream_pool = BusinessStreamPool(max_streams=2, per_owner_max=1, write_timeout_seconds=2)
        service.business_stream_pool.start()
    request_id = "held-stream"
    write_json_file_atomic(paths.inbox / f"{request_id}.json", {"id": request_id})
    terminal = paths.terminal / f"{request_id}.json"
    receipt = {
        "id": request_id, "schema_version": "gateway_terminal_request.v1",
        "terminal_response": {"id": request_id, "ok": True},
    }
    if published:
        write_json_file_atomic(terminal, receipt)
    client = HTTPConnection(*server[0], timeout=10)
    try:
        with _hold_lock(locked_file_transition(terminal), max_hold_seconds=25):
            client.request("GET", f"/client/requests/{request_id}/events", headers={"X-Gateway-Token": "wire-test"})
            response = client.getresponse()
            assert response.status == 200
            assert b"event: heartbeat" in _read_sse_frame(response)
            if not published:
                assert b"event: heartbeat" in _read_sse_frame(response)
            assert _request(server, "GET", "/status")[0] == 200
            if published:
                frame = _read_sse_frame(response)
                assert b"event: terminal" in frame and b"HTTP/" not in frame
                with try_locked_file_transition(terminal, create=False) as acquired:
                    assert not acquired, "读取终态时原写者必须仍持该 inode"
                assert not response.read()
                return
            with try_locked_file_transition(terminal, create=False) as acquired:
                assert not acquired, "等待公布时原写者必须仍持该 inode"
        write_json_file_atomic(terminal, receipt)
        while frame := _read_sse_frame(response):
            assert b"HTTP/" not in frame
            if b"event: terminal" in frame:
                break
        assert b"event: terminal" in frame
        assert not response.read()
    finally:
        client.close()




def test_contended_owner_does_not_block_unrelated_owner_or_status(server, monkeypatch):
    _, paths = server
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 0.65)
    request_id, _ = http_input_identity(
        user_id="owner-a", channel="feishu", conversation_id="default", message_id="held-by-a",
    )
    write_json_file_atomic(paths.inbox / "request-b.json", {"id": "request-b", "user_id": "owner-b"})
    receipt_path = gateway_input_receipt_path(paths, request_id)
    waiting = threading.Event()
    original = http_service.handle_ask

    def observe(handler, service, id_factory):
        waiting.set()
        return original(handler, service, id_factory)

    monkeypatch.setattr(http_service, "handle_ask", observe)
    body = {"goal": "check concurrent owner isolation", "metadata": {"message_id": "held-by-a"}}
    with ThreadPoolExecutor(1) as pool, _hold_lock(gateway_turn_transition(paths, request_id)):
        ask = pool.submit(_request, server, "POST", "/ask", body, user="owner-a")
        assert waiting.wait(1)
        status, _, response, _ = _request(server, "GET", "/result/request-b", user="owner-b")
        assert status == 202 and json.loads(response)["request_id"] == "request-b"
        assert _request(server, "GET", "/status")[0] == 200
        assert not ask.done()
        _assert_prestart(ask.result(timeout=2))
    assert not receipt_path.exists()
    assert _request(server, "GET", "/result/request-b", user="owner-a")[0] == 403



def test_first_input_shares_deadline_with_projection_lock(server, monkeypatch):
    _, paths = server
    # 无模型宿主的普通本地队列仍走同一 input receipt / canonical projection writer。
    http_service._server_instance.agent = None
    projection = RecoveryPendingIndex(paths.root)
    payload = {"goal": "check projection lock", "metadata": {"message_id": "projection"}}
    request_id, _ = http_input_identity(
        user_id="admin", channel="chat", conversation_id="default", message_id="projection",
    )
    with _hold_lock(kept_files.transaction(paths.root, scope="gateway")):
        _assert_prestart(_request(server, "POST", "/ask", payload))
        assert not kept_exists(gateway_input_receipt_path(paths, request_id))
        assert not kept_exists(paths.inbox / f"{request_id}.json")
    assert not projection.path.exists()
    assert not projection.page("receipt")
    assert not projection.path.exists()
    # 写锁阶段保留夹具的紧时限。正常随后用生产时限首次建库并核实同一请求受理。
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", PRODUCTION_REQUEST_DEADLINE_SECONDS)
    status, _, body, _ = _request(server, "POST", "/ask", payload)
    reply = json.loads(body)
    assert status == 202, reply
    assert reply["request_id"] == request_id
    assert [key for key, _ in projection.page("receipt")] == [request_id]
