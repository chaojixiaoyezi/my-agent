"""Wave U2：双 owner 名册的读取边界，以及通用读视图的失败恢复合同。"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.conversation.background_agents import background_agent_index
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import business_api, read_views
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.read_views import ReadView
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.gateway_projections import publish_inline

_OWNERS = ("local/main", "providers/feishu/users/ou_wave_u2")


@pytest.fixture(params=_OWNERS, ids=["tui", "feishu"])
def native_roster(request, tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "app-home"))
    config = AgentConfig(model_backend="echo", enable_tools=False, business_spaces_enabled=True,
                         memory_path="memory.jsonl")
    agent = SimpleAgent(config, tmp_path / "workspace")
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / "gateway"),
                               params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        owner = request.param
        auth = AuthMiddleware(AuthManager())
        credential = "wave-u2-isolated-credential"
        auth.set_local_client_credential(credential)
        headers = {"X-Gateway-Token": credential}
        if owner != "local/main":
            headers.update({"X-User-Id": "ou_wave_u2", "X-Channel": "feishu"})
        handler = SimpleNamespace(_auth_middleware=auth, headers=headers, client_address=("127.0.0.1", 0))
        context, services = business_api.native_business_context(handler, server)
        assert context.owner_id == owner
        # 创建会话边界由原生入口绑定；名册读取本身不能新建来源线程。
        context.actor_factory("background_agents.create")

        def invoke(action, params, **options):
            return business_api.execute_business(
                {"request_id": "wave-u2-" + action, "action": action, "params": params, **options},
                context, services)

        yield invoke, services
    finally:
        server.stop()


def _complete_roster(invoke, **params):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, body = invoke("background_agents.list", params)
        assert status == 200, body
        data = body["data"]
        if data["coverage"] == "complete" and data["read_view"]["state"] == "ready":
            return data["items"]
        time.sleep(0.005)
    pytest.fail(f"名册没有发布完整快照，最后响应为 {body!r}")


def _create_roster_entry(invoke, name):
    status, body = invoke("spaces.create", {"name": name}, idempotency_key=f"wave-u2-test-space-{name}")
    assert status == 200, body
    space_id = body["data"]["space_id"]
    status, body = invoke("background_agents.create", {"name": name, "space_id": space_id},
                          idempotency_key=f"wave-u2-test-agent-{name}")
    assert status == 200, body
    return space_id, body["data"]["agent"]["agent_id"]


def _refresh_roster_index(services):
    budget = RetentionScanBudget(128, 8 * 1024 * 1024, time.monotonic() + 5)
    assert background_agent_index(services.host.conversation_store).refresh_page(budget=budget)["coverage"] == "complete"


@pytest.mark.parametrize("state,error_code", [("archived", "RESOURCE_NOT_FOUND"), ("missing", "SPACE_NOT_FOUND")])
def test_roster_fences_only_non_live_spaces_and_keeps_valid_rows(native_roster, state, error_code, caplog):
    invoke, services = native_roster
    path = services.spaces.state_path
    assert not path.exists()
    _refresh_roster_index(services)
    assert _complete_roster(invoke) == []
    assert not path.exists()

    hidden_space, hidden_agent = _create_roster_entry(invoke, "Hidden")
    live_space, live_agent = _create_roster_entry(invoke, "Active")
    _refresh_roster_index(services)
    assert {row["agent_id"] for row in _complete_roster(invoke)} == {hidden_agent, live_agent}

    catalog = json.loads(path.read_text(encoding="utf-8"))
    if state == "archived":
        catalog["spaces"][hidden_space]["state"] = "archived"
    else:
        del catalog["spaces"][hidden_space]
    path.write_text(json.dumps(catalog), encoding="utf-8")
    stored_catalog = path.read_bytes()

    # 刷新之前的快照也必须遵守当前空间归属。
    status, body = invoke("background_agents.list", {})
    assert status == 200, body
    assert [row["agent_id"] for row in body["data"]["items"]] == [live_agent]
    assert [row["agent_id"] for row in _complete_roster(invoke)] == [live_agent]

    view = services.host.business_read_view
    with view._lock:
        scopes = set(view._scopes)
    status, body = invoke("background_agents.list", {"space_id": hidden_space})
    assert status == 404 and body["error"]["code"] == error_code
    with view._lock:
        assert set(view._scopes) == scopes
    assert [row["agent_id"] for row in _complete_roster(invoke, space_id=live_space)] == [live_agent]
    assert path.read_bytes() == stored_catalog
    assert not _warnings(caplog, view)


def test_corrupt_roster_catalog_remains_an_observable_failure(native_roster, monkeypatch, caplog):
    invoke, services = native_roster
    space_id, _ = _create_roster_entry(invoke, "Existing")
    _refresh_roster_index(services)
    path = services.spaces.state_path
    corrupt_content = b"invalid catalog sensitive-content"
    path.write_bytes(corrupt_content)
    attempts = []
    original = business_api._BusinessRosterProjection.read

    def trace(projection, action, params, projection_only):
        try:
            return original(projection, action, params, projection_only)
        except BusinessError as error:
            attempts.append(error.code)
            raise

    monkeypatch.setattr(business_api._BusinessRosterProjection, "read", trace)
    view = services.host.business_read_view
    # 自己写入的最近引用也必须遵守当前目录。主读口可能先观察到损坏。
    status, body = invoke("background_agents.list", {})
    if status == 503:
        assert body["error"]["code"] == "STORE_UNAVAILABLE"
    else:
        assert status == 200 and body["data"]["read_view"]["state"] != "ready"
    with view._lock:
        scope, = view._scopes
    entry = _wait_attempt(view, scope, 1)
    assert attempts == ["STORE_UNAVAILABLE"] and entry.snapshot is None
    assert entry.failure.code == "BusinessError"

    status, body = invoke("background_agents.list", {"space_id": space_id})
    assert status == 503 and body["error"]["code"] == "STORE_UNAVAILABLE"
    with view._lock:
        assert set(view._scopes) == {scope}
    assert path.read_bytes() == corrupt_content
    assert len(_warnings(caplog, view)) == 1
    assert "sensitive-content" not in caplog.text and str(path) not in caplog.text


def test_explicit_roster_rechecks_scope_access_after_read(native_roster, monkeypatch):
    invoke, services = native_roster
    space_id, agent_id = _create_roster_entry(invoke, "Permission")
    _refresh_roster_index(services)
    assert [row["agent_id"] for row in _complete_roster(invoke, space_id=space_id)] == [agent_id]

    view = services.host.business_read_view
    revoked = threading.Event()
    read, check = view.read, services.spaces.require_active_space_access

    def read_then_revoke(*args, **kwargs):
        published = read(*args, **kwargs)
        revoked.set()
        return published

    def check_access(space_id, *, actor):
        if revoked.is_set():
            raise BusinessError("BUSINESS_ACCESS_DENIED")
        return check(space_id, actor=actor)

    monkeypatch.setattr(view, "read", read_then_revoke)
    monkeypatch.setattr(services.spaces, "require_active_space_access", check_access)
    status, body = invoke("background_agents.list", {"space_id": space_id})
    assert revoked.is_set()
    assert status == 403 and body["error"]["code"] == "BUSINESS_ACCESS_DENIED"
    assert body["data"] == {}


class _ViewClock:
    def __init__(self):
        self.now = time.monotonic()

    def monotonic(self):
        return self.now

    @staticmethod
    def time():
        return time.time()


def _wait_attempt(view, scope, count):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        with view._lock:
            entry = view._scopes[scope]
            if entry.attempts >= count and not (entry.building or entry.queued):
                return entry
        time.sleep(0.002)
    pytest.fail(f"视图没有完成第 {count} 次构建")


def _warnings(caplog, view):
    return [record.getMessage() for record in caplog.records
            if f"READ_VIEW_BUILD_FAILED view={view.name} " in record.getMessage()]


@pytest.mark.parametrize("owner", _OWNERS, ids=["tui", "feishu"])
def test_failed_scope_cools_down_under_polling_and_republishes_after_recovery(monkeypatch, caplog, owner):
    clock = _ViewClock()
    monkeypatch.setattr(read_views, "time", clock)
    view = ReadView("wave-u2-backoff", refresh_interval_seconds=2)
    scope = owner + "/sensitive-scope"
    peer = next(candidate for candidate in _OWNERS if candidate != owner)
    state = {"fails": True}
    calls = []

    def build():
        calls.append(clock.now)
        if state["fails"]:
            raise RuntimeError("Bearer synthetic-sensitive-diagnostic")
        return {"items": ["recovered"], "coverage": "complete"}, "complete"

    view.read(scope, build, owner=owner, wait_first=False)
    entry = _wait_attempt(view, scope, 1)
    assert entry.failure.delay == view.refresh_interval_seconds
    published = threading.Event()
    unsubscribe = view.watch_complete_after(scope, None, published.set)
    try:
        view.note_scope_write(scope, owner=owner, reference="confirmed-write")
        required = view.scope_write_watermark(scope, owner=owner)
        for _ in range(401):
            snapshot, meta = view.read(scope, build, owner=owner, wait_first=False)
            assert snapshot is None and meta["state"] == "unavailable"
            assert meta["error"] == "RuntimeError"
            view.request_published(scope, build, owner=owner, stamp=None, requested_after=clock.now)
            view.maintain(limit=2)
        assert calls == [clock.now]
        assert len(_warnings(caplog, view)) == 1
        assert not published.is_set()

        view.read("healthy-peer", lambda: ({"healthy": True}, "complete"), owner=peer, wait_first=False)
        _wait_attempt(view, "healthy-peer", 1)
        assert view.peek_published("healthy-peer").data == {"healthy": True}

        for next_attempt in range(2, 6):
            prior_delay = entry.failure.delay
            clock.now = entry.retry_at
            view.maintain(limit=2)
            entry = _wait_attempt(view, scope, next_attempt)
            assert entry.failure.delay == min(2 * prior_delay, read_views.READ_VIEW_IDLE_WAKE_SECONDS)
        assert entry.failure.delay == read_views.READ_VIEW_IDLE_WAKE_SECONDS
        assert len(calls) == len(_warnings(caplog, view)) == 5

        state["fails"] = False
        clock.now = entry.retry_at
        view.maintain(limit=2)
        assert published.wait(4)
        entry = _wait_attempt(view, scope, 6)
        snapshot, meta = view.read(scope, build, owner=owner, wait_first=False)
        assert snapshot.data["items"] == ["recovered"]
        assert snapshot.applied_seq >= required
        assert meta["coverage"] == "complete" and meta["state"] == "ready" and "error" not in meta
        assert entry.failure is None
        assert "sensitive-scope" not in caplog.text and "synthetic-sensitive-diagnostic" not in caplog.text

        # 恢复后再次失败从初始间隔继续，仍可按 stale 提供已有快照。
        state["fails"] = True
        view.note_scope_write(scope, owner=owner, reference="next-confirmed-write")
        view.maintain(limit=2)
        entry = _wait_attempt(view, scope, 7)
        stale, meta = view.read(scope, build, owner=owner, reader=scope, wait_first=False)
        assert stale is snapshot and meta["state"] == "stale"
        assert entry.failure.delay == view.refresh_interval_seconds
    finally:
        unsubscribe()


def test_evicted_scope_reuses_unexpired_failure_cooldown(monkeypatch, caplog):
    clock = _ViewClock()
    monkeypatch.setattr(read_views, "time", clock)
    monkeypatch.setattr(read_views, "READ_VIEW_SCOPE_MAX_ENTRIES", 1)
    view = ReadView("wave-u2-eviction", refresh_interval_seconds=2)

    def fail():
        raise OSError("private source")

    view.read("bad", fail, owner=_OWNERS[1], wait_first=False)
    original = _wait_attempt(view, "bad", 1)
    publish_inline(view, "peer", lambda: ([], "complete"))
    assert "bad" not in view._scopes
    snapshot, meta = view.read("bad", fail, owner=_OWNERS[1], wait_first=False)
    entry = view._scopes["bad"]
    assert snapshot is None and meta["state"] == "unavailable"
    assert entry is not original and entry.retry_at == original.retry_at
    assert not entry.queued and entry.attempts == 0
    assert len(_warnings(caplog, view)) == 1


def test_older_build_failure_cannot_mark_newer_publication_stale(caplog):
    view = ReadView("wave-u2-outcome-order", refresh_interval_seconds=60)
    entered, release = threading.Event(), threading.Event()

    def fail_late():
        entered.set()
        assert release.wait(4)
        raise OSError("earlier source failure")

    view.read("same", fail_late, owner=_OWNERS[0], wait_first=False)
    try:
        assert entered.wait(4)
        current = publish_inline(view, "same", lambda: ({"generation": "new"}, "complete"))
    finally:
        release.set()
    entry = _wait_attempt(view, "same", 2)
    snapshot, meta = view.read("same", fail_late, owner=_OWNERS[0], wait_first=False)
    assert snapshot is current and meta["state"] == "ready"
    assert entry.failure is None and not _warnings(caplog, view)
