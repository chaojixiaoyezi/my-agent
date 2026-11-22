"""验证原维护裁决、已认证 HTTP 控制和真实续约工位的资源标记。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextvars import ContextVar
from http.client import HTTPConnection
from types import SimpleNamespace

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.concurrency.lease_scheduler import try_submit_renewal
from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.tooling.tool_operation_coordinator import _ToolLeaseRenewal
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.cli import gateway_loops


def _capacity_class():
    return sqlite_pool._CAPACITY_CLASS.get()


def test_real_retention_refusal_is_logged_once_at_decision_epoch(tmp_path, capsys):
    home = ensure_my_agent_home(tmp_path / "owner")
    home.owner_retention_json.write_text("{broken", encoding="utf-8")
    now = time.time()
    fresh = maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
    state_path = home.owner_data_dir / "maintenance.json"
    previous = json.loads(state_path.read_text())
    assert fresh.ran and fresh.apply_outcome == "refused" and fresh.epoch > 0
    assert previous["retention_decision_epoch"] == previous["maintenance_epoch"] == fresh.epoch
    assert any(str(home.owner_retention_json) in reason for reason in fresh.reasons)

    # 强制原有续片入口执行一次真实 storage 维护，核持久写代与旧裁决代各自推进。
    with locked_json_path(state_path):
        carried = maintenance._run_quota_continuation_slice(
            state_path, home, previous, now + 1, quota_max_ms=25, quota_max_entries=4,
            include_global_indexes=False,
        )
    current = json.loads(state_path.read_text())
    assert carried.carried and carried.epoch == fresh.epoch and carried.reasons == fresh.reasons
    assert current["maintenance_epoch"] == fresh.epoch + 1
    assert current["retention_decision_epoch"] == fresh.epoch
    reports = [fresh, carried, fresh]
    summary = gateway_loops._maintenance_summary(reports, scanned=1)
    assert summary["refused"] == summary["failed"] == summary["carried_refused"] == 1
    gateway_loops._print_maintenance_refusals(reports)
    rows = [line for line in capsys.readouterr().out.splitlines()
            if line.startswith("[gateway-owner-maintenance-refused] ")]
    assert len(rows) == 1
    assert json.loads(rows[0].split(" ", 1)[1]) == {
        "epoch": fresh.epoch, "target": str(home.owner_home_dir), "reasons": list(fresh.reasons),
    }


def test_real_renewal_workers_use_reserve_inside_the_original_context(tmp_path):
    tag = ContextVar("test_renewal_owner_context")
    outcomes = []
    caller = threading.get_ident()

    def open_for_renewal(name):
        db_path = tmp_path / f"{name}.sqlite3"

        def open_db():
            outcomes.append((_capacity_class(), tag.get(), threading.get_ident()))
            return sqlite3.connect(db_path, check_same_thread=False, cached_statements=0)

        pool = sqlite_pool.PooledSqlite(db_path, verify_open=open_db, ensure_schema=lambda _db: None)
        with pool.checkout(write=True) as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)

    token = tag.set("original-owner")
    try:
        future = try_submit_renewal("gateway-owner", open_for_renewal, "ordinary-renewal")
        operation = _ToolLeaseRenewal(
            lambda **_: open_for_renewal("captured-renewal"),
            SimpleNamespace(
                lease_expires_at=time.time() + 10, operation_id="op",
                holder_id="holder", owner_id="tool-owner", run_id="run",
            ),
            None,
        )
    finally:
        tag.reset(token)
    assert future is not None and future.result(10) is None
    operation._submit()
    try:
        assert operation.active is not None and operation.active.result(10) is None
    finally:
        operation.stop()
    assert len(outcomes) == 2
    assert all(lane == "renewal" and context == "original-owner" and worker != caller
               for lane, context, worker in outcomes)
    assert _capacity_class() == "ordinary"


def test_authenticated_http_lifecycle_only_checks_out_control_reserve(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(
        my_agent_home=str(tmp_path / "owner"), model_backend="echo", enable_self_learning=False,
    ), tmp_path / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    auth = AuthMiddleware(AuthManager(admin_user_id="admin"), auth_token="private-capacity-wire")
    service = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth))
    actual = http_handlers.execute_gateway_control_operation
    observed = []

    def observe(*args, **kwargs):
        observed.append((_capacity_class(), threading.get_ident()))
        return actual(*args, **kwargs)

    monkeypatch.setattr(http_handlers, "execute_gateway_control_operation", observe)
    service.start()
    try:
        def post(route, payload, token):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-Gateway-Token"] = token
            client = HTTPConnection(*service.server.server_address, timeout=15)
            try:
                client.request("POST", route, json.dumps(payload), headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        body = {"command": "/new", "conversation_id": "control-chat", "metadata": {"message_id": "new-a"}}
        assert post("/control", body, "")[0] == 403 and not observed
        status, result = post("/control", body, "private-capacity-wire")
        assert status == 200 and result["ok"], result
        legacy_ask = {"goal": "/new", "conversation_id": "ask-chat", "metadata": {"message_id": "ordinary-new"}}
        status, result = post("/ask", legacy_ask, "private-capacity-wire")
        assert status == 200 and result["ok"], result
        assert [lane for lane, _worker in observed] == ["control", "ordinary"]
        assert all(worker != threading.get_ident() for _lane, worker in observed)
    finally:
        service.stop()
    assert _capacity_class() == "ordinary"
