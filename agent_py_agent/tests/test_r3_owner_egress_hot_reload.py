"""管理员 HTTP 提交后，常驻主代理的下一次工具授权与真实出站策略保持一致。"""

from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from threading import Event
from unittest.mock import patch

from agent_py_agent.agent.agent_core.runtime.loop_models import (
    RuntimeContextRequest,
    RuntimeLoopParams,
)
from agent_py_agent.agent.agent_core.runtime.loop_support import (
    _frozen_tool_snapshot,
    _tool_snapshots_for_run,
)
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.io import read_json_snapshot, write_json_file_atomic
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.tooling.web_fetch_runtime import RawResponseParts
from agent_py_agent.agent.user_space import owner_policy
from agent_py_agent.tests.test_gateway_admin_network_egress import _ROUTE, _get, _update
from agent_py_agent.tests.test_gateway_admin_network_egress import gateway as gateway

_WEB = {"web_fetch", "web_search"}


def _set_network(gateway, enabled):
    owner = gateway.main
    now = _get(gateway, owner)
    status, reply = gateway.request(
        f"{_ROUTE}/update", _update(owner, now["permissions_sha256"], enabled=enabled)
    )
    assert status == 200 and reply["effect_outcome"] == "committed", reply


def _resident(gateway, tmp_path, cleanup, *, enable_tools=True):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(gateway.root),
            enable_plugins=False,
            enable_tools=enable_tools,
        ),
        tmp_path / "workspace",
    )
    cleanup.addfinalizer(agent.tools.close_mcp_clients)
    return agent


def _snapshot(agent, label):
    agent.tools.prepare_for_run()
    return _frozen_tool_snapshot(
        agent, RuntimeContextRequest("复核工具", None, False, run_id=label)
    )


def _web_call(agent, snapshot, attempt, suffix="", *, direct=False):
    params = RuntimeLoopParams(
        "",
        "",
        [],
        [],
        None,
        "",
        run_id=snapshot.run_id,
        task_id=snapshot.run_id,
        attempt_id=attempt,
        write_boundary={"task_id": snapshot.run_id},
        tool_runtime_snapshot=snapshot,
    )
    spec = agent.tools.tools["web_fetch"].model_spec
    call = ToolCall(
        f"fetch-{snapshot.run_id}{suffix}",
        spec.name,
        {"url": "https://fixture.invalid/path"},
        "native",
        spec.schema_hash,
        snapshot.run_id,
        "turn",
        attempt,
    )
    return agent.tools.execute_tool(
        call,
        write_boundary=params.write_boundary
        if direct
        else write_boundary_with_runtime_ledger(agent, params, for_tool_dispatch=True),
        runtime_snapshot=snapshot,
    ).result


def _attempt(agent, run_id):
    return agent.subagents.runtime_db.record_run_creation(
        owner_id=agent.tools.operation_owner_id,
        run_id=run_id,
        conversation_task_id=run_id,
        thread_id="thread",
        role="main",
    )["attempt_id"]


def test_authenticated_http_changes_next_resident_snapshot_and_invocation(
    gateway, tmp_path, monkeypatch, request
):
    _set_network(gateway, False)
    resident = _resident(gateway, tmp_path, request)
    calls = []

    def isolated_transport(request, *, format_http_error, resolve_pin):
        assert resolve_pin(request.url).ip == "93.184.216.34"
        calls.append(request.url)
        headers = Message()
        headers["Content-Type"] = "text/plain; charset=utf-8"
        return RawResponseParts(200, headers, b"fixture receipt", request.url)

    fetch = resident.tools.tools["web_fetch"]
    monkeypatch.setattr(fetch, "resolver", lambda host: ("93.184.216.34",))
    monkeypatch.setattr(fetch, "raw_fetcher", isolated_transport)

    old = _snapshot(resident, "disabled")
    old_attempt = _attempt(resident, old.run_id)
    assert old.available_tool_names.isdisjoint(_WEB)
    assert _web_call(resident, old, old_attempt).error_code == "TOOL_NOT_IN_RUNTIME_SNAPSHOT"
    push = resident.tools.tools["remote_agent_push"]
    assert push.execute({}).error_code == "REMOTE_AGENT_PUSH_NETWORK_DISABLED"
    child = resident.subagents.create_run(goal="复核权限", thought="执行", plan=["检查"])
    assert child.effective_permissions["network_enabled"] is False
    _set_network(gateway, True)
    assert old.available_tool_names.isdisjoint(_WEB)
    assert _web_call(resident, old, old_attempt).error_code == "TOOL_NOT_IN_RUNTIME_SNAPSHOT"
    new_child = resident.subagents.create_run(goal="核实新授权", thought="执行", plan=["检查"])
    assert new_child.effective_permissions["network_enabled"] is True
    grandchild = resident.subagents.create_run(
        goal="复核继承上界", thought="执行", plan=["检查"], parent_id=child.id
    )
    assert grandchild.effective_permissions["network_enabled"] is False
    assert resident.subagents.load(child.id).effective_permissions["network_enabled"] is False

    issued, release = Event(), Event()

    def concurrent_run():
        active = _snapshot(resident, "enabled")
        try:
            assert active.available_tool_names >= _WEB
            attempt = _attempt(resident, active.run_id)
            result = _web_call(resident, active, attempt)
            assert result.ok and result.handler_executed, (result.error_code, result.output)
            assert push.execute({}).error_code == "REMOTE_PUSH_ENDPOINT_INVALID"
        finally:
            issued.set()
        assert release.wait(30)
        for suffix, direct in [("-revoked", False), ("-direct", True)]:
            with patch.object(
                owner_policy,
                "read_owner_network_authority",
                wraps=owner_policy.read_owner_network_authority,
            ) as reads:
                denied = _web_call(resident, active, attempt, suffix, direct=direct)
                reads.assert_called_once_with(resident.home_paths.root, gateway.main.owner_id)
            assert not denied.ok and not denied.handler_executed
            assert "NETWORK_ACCESS_DISABLED" in (denied.reported_error_code, denied.error_code), (
                denied
            )
        return active

    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(concurrent_run)
        try:
            assert issued.wait(30)
            if future.done():
                future.result()
            _set_network(gateway, False)
            next_run = _snapshot(resident, "disabled-again")
            assert next_run.available_tool_names.isdisjoint(_WEB)
            assert (
                _web_call(resident, next_run, _attempt(resident, next_run.run_id)).error_code
                == "TOOL_NOT_IN_RUNTIME_SNAPSHOT"
            )
            assert push.execute({}).error_code == "REMOTE_AGENT_PUSH_NETWORK_DISABLED"
        finally:
            release.set()
        assert future.result().available_tool_names >= _WEB
    _set_network(gateway, True)
    assert _snapshot(resident, "enabled-again").available_tool_names >= _WEB
    assert calls == ["https://fixture.invalid/path"]


def test_reenable_preserves_explicit_owner_exclusions_and_global_tool_switch(
    gateway, tmp_path, request
):
    _set_network(gateway, False)
    policy = gateway.main.tool_policy_json
    stored = read_json_snapshot(policy).payload
    write_json_file_atomic(policy, {**stored, "disabled_tools": ["web_search"]})
    resident = _resident(gateway, tmp_path, request)
    globally_off = _resident(gateway, tmp_path, request, enable_tools=False)
    _set_network(gateway, True)
    visible = _snapshot(resident, "explicit").available_tool_names
    assert "web_fetch" in visible and "web_search" not in visible
    assert (
        "web_fetch"
        not in resident.tools.runtime_snapshot(allowed_tools=["read_file"]).available_tool_names
    )

    run = RuntimeContextRequest("回执", None, False, run_id="global-disabled")
    snapshot, _ = _tool_snapshots_for_run(globally_off, run)
    assert not snapshot.available_tool_names
