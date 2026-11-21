"""Gateway 实际后台车道与规范索引的联测。"""

from __future__ import annotations

import json
import threading
import time
from http.client import HTTPConnection
from types import SimpleNamespace

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.background_agents import background_agent_index
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.owner_scoped_pool import shared_active_owner_registry
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext


def _store(home, owner_id):
    owner = resolve_owner_home_location(home.root, owner_id)
    path = runtime_paths_for_agent(None, owner.owner_home_dir, owner)["conversation_workspace"]
    return ConversationStore(path)


def _session_task(store, prompt):
    return store.session_tasks.create(SessionTaskDraft("source", "target", prompt))


def _inventory(path):
    return sorted(str(entry.relative_to(path)) for entry in path.rglob("*"))


def _wait_for(predicate, label, timeout=25.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        remaining = deadline - time.monotonic()
        assert remaining > 0, label
        time.sleep(min(0.01, remaining))


def _status(server):
    port = server.server.server_address[1]
    conn = HTTPConnection("127.0.0.1", port, timeout=3.0)
    try:
        conn.request("GET", "/status")
        response = conn.getresponse()
        assert response.status == 200
        return json.load(response)
    finally:
        conn.close()


def test_gateway_maintenance_rotates_without_waiting_on_owner_writer(tmp_path):
    home = home_paths(tmp_path / "home")
    base = _store(home, OwnerIdentity.local_main())
    alice = OwnerIdentity.local_user("alice")
    bob = OwnerIdentity.local_user("bob")
    locked, cold = _store(home, alice), _store(home, bob)
    _session_task(locked, "blocked owner")
    expected = _session_task(cold, "discovered from disk")
    _session_task(base, "base")
    not_started = threading.Event()
    stop = threading.Event()
    # 本例度量公平绕过实锁；独立分页测试覆盖小预算续扫。
    agent = SimpleNamespace(home_paths=home, conversation_store=base,
                            config=SimpleNamespace(retention_scan_slice_ms=250))
    shared_active_owner_registry(agent).record(alice)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    context = GatewayRunContext(agent, paths, tmp_path / "config.yaml")
    object.__setattr__(context, "cold_start_ready_event", not_started)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams())
    server.start()
    worker = None
    try:
        # 监听已启动，禁止后台写期间真实 /status 和冷任务页不触发目录或投影写。
        before = _inventory(tmp_path)
        _status(server)
        assert cold.session_tasks.list_page(projection_only=True)["coverage"] == "initializing"
        assert _inventory(tmp_path) == before
        assert not (paths.root / "read_views").exists()
        held_index = locked.session_tasks._list_index()
        with locked_json_path(held_index.path):
            worker = gateway_loops._start_lock_sidecar_sweeper(context, paths, stop)
            assert worker is not None
            not_started.set()
            _wait_for(lambda: cold.session_tasks.list_page(projection_only=True)["coverage"] == "complete",
                      "cold owner task projection")
            assert locked.session_tasks.list_page(projection_only=True)["coverage"] == "initializing"
            assert cold.session_tasks.list_page(projection_only=True)["items"] == [expected]
            _wait_for(background_agent_index(cold).path.is_file, "cold owner roster projection")
            _wait_for(lambda: (paths.root / "read_views").is_dir(), "status export")
        _wait_for(lambda: locked.session_tasks.list_page(projection_only=True)["coverage"] == "complete",
                  "released owner task projection")

        # 外部写者直达规范记录，维护轮转发现新版本，无需再读取相应业务 scope。
        cold.session_tasks._path(expected.task_id).unlink()
        _wait_for(lambda: cold.session_tasks.list_page(projection_only=True)["coverage"] == "complete",
                  "external owner change reconciled")
        assert cold.session_tasks.list_page(projection_only=True)["items"] == []

        (paths.inbox / "external-writer.json").write_text("{}", encoding="utf-8")

        def exported_with_request():
            for view in (paths.root / "read_views" / "status_request_counts").glob("*.json"):
                if json.loads(view.read_text(encoding="utf-8"))["data"].get("pending") == 1:
                    return True
            return False

        _wait_for(exported_with_request, "external queue change exported without a reader")
        assert _status(server)["read_views"]["requests"]["coverage"] == "complete"
    finally:
        stop.set()
        if worker is not None:
            worker.join(3.0)
        server.stop()
    assert worker is not None and not worker.is_alive()


def test_coordinated_maintenance_uses_gateway_root_without_owner_side_effects(tmp_path, monkeypatch):
    home = home_paths(tmp_path / "home")
    base = _store(home, OwnerIdentity.local_main())
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    before = _inventory(home.root)
    context = SimpleNamespace(
        agent=SimpleNamespace(home_paths=home, conversation_store=base),
        control_plane=object(),
    )
    views = gateway_loops._GatewayViewMaintenance(context, paths)
    stop = threading.Event()
    views._next_tick = 0.0
    views.tick(stop)
    assert _inventory(home.root) == before
    assert not base.session_tasks._list_index().path.exists()

    def duplicate_publisher(*_args):
        raise AssertionError("协调模式 sidecar 线程不拥有读视图发布器")

    monkeypatch.setattr(gateway_loops, "_GatewayViewMaintenance", duplicate_publisher)
    worker = gateway_loops._start_lock_sidecar_sweeper(context, paths, stop)
    assert worker is not None
    stop.set()
    worker.join(3.0)
    assert not worker.is_alive()
