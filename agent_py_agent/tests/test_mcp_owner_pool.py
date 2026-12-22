"""独立主注册表通过真实 stdio 往返，服务只记录合成请求。"""
import json
import logging
import sys
import time
from contextlib import ExitStack
from threading import Thread

import pytest

from agent_py_agent.agent.tooling.mcp_declarations import MCPServerWithCatalog
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

NAME = "mcp__sample__echo"
CATALOG = [{"name": "echo", "description": "echo", "inputSchema": {
    "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}}]
SERVER = r"""
import json, os, sys
from pathlib import Path
root = Path(sys.argv[1])
catalog = json.loads(sys.argv[2])
def send(i, **data):
    print(json.dumps(dict(jsonrpc='2.0', id=i, **data)), flush=True)
def record(kind):
    with (root / kind).open('a') as f:
        print(os.getpid(), file=f)
record('starts')
pending = []
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    i, method = msg['id'], msg['method']
    if method == 'initialize':
        send(i, result=dict(protocolVersion=msg['params']['protocolVersion'], capabilities={'tools': {}},
                            serverInfo=dict(name='sample', version='1')))
    elif method == 'tools/list':
        record('lists')
        if (root / 'refuse').exists():
            send(i, error=dict(code=-32001, message='门户尚未初始化'))
        else:
            send(i, result=dict(tools=catalog))
    else:
        value = msg['params']['arguments']['value']
        record('calls')
        pending.append((i, value))
        if value.startswith('reverse') and len(pending) < 2:
            continue
        while pending:
            rid, text = pending.pop()
            send(rid, result={'content': [{'type': 'text', 'text': text}]})
"""


def registry(root, channel, *, declared=False, idle=600, revision="a"):
    identity = OwnerIdentity.local_main() if channel == "tui" else OwnerIdentity.provider_user("feishu", channel)
    owner = resolve_owner_home(root, identity)
    server = {"command": sys.executable, "args": ["-S", "-c", SERVER, str(root), json.dumps(CATALOG), revision],
              "default_effect": "read_only", "connect_timeout": 10, "timeout": 3}
    return ToolRegistry(ToolRegistryParams(
        workspace_root=root, operation_owner_id=owner.owner_id, plugin_owner=owner,
        owner_scope_root="" if channel == "tui" else str(owner.home_dir),
        max_chars=1000, max_entries=20, max_matches=10, web_max_chars=1000, http_timeout=10,
        catalog_limit=10, retrieval_limit=3, vector_search_enabled=False, capability_pack_mcp_idle_stop_seconds=idle,
        mcp_servers={"sample": MCPServerWithCatalog(server, CATALOG) if declared else server}))


@pytest.fixture(params=["tui", "feishu"])
def make(tmp_path, request):
    with ExitStack() as stack:
        def build(**options):
            tools = registry(tmp_path, request.param, **options)
            stack.callback(tools.close_mcp_clients)
            return tools
        yield build


def invoke(tools, value):
    tools.prepare_for_run()
    snapshot = tools.runtime_snapshot(allowed_tools=[NAME], run_id=value)
    assert NAME in snapshot.available_tool_names
    result = tools.tools[NAME].execute({"value": value})
    assert result.ok and json.loads(result.output)["result"] == value, result
    return tools._mcp_clients[0].connection().binding.process


@pytest.mark.parametrize("declared", [True, False])
def test_idle_preparation_and_unrelated_grant_do_not_spawn(tmp_path, make, declared):
    tools = make(declared=declared)
    tools.prepare_for_run()
    tools.runtime_snapshot(allowed_tools=["read_file"])
    if declared:
        assert NAME in tools.runtime_snapshot().available_tool_names
    for pending in tuple(tools._mcp_connecting.values()):
        pending.wait(3)
    assert not (tmp_path / "starts").exists()
    assert invoke(tools, "first").returncode is None


@pytest.mark.parametrize("declared", [True, False])
def test_main_runs_share_catalog_and_process(tmp_path, make, declared):
    runs = [make(declared=declared) for _ in range(6)]
    replies = {}
    def run(index):
        replies[index] = invoke(runs[index], f"run{index}")
    threads = [Thread(target=run, args=(index,)) for index in range(len(runs))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert len(replies) == len(runs)
    assert len(set(replies.values())) == 1
    assert len((tmp_path / "lists").read_text().splitlines()) == 1
    stale = runs[0].tools[NAME]
    runs[0].close_mcp_clients()
    assert not stale.execute({"value": "retired"}).ok
    assert invoke(runs[1], "still-live") is replies[0]
    assert len((tmp_path / "calls").read_text().splitlines()) == len(runs) + 1


def test_reverse_replies_isolated(make):
    first, second = make(), make()
    assert invoke(first, "a") is invoke(second, "b")
    replies = []
    thread = Thread(target=lambda: replies.append(invoke(first, "reverse1")))
    thread.start()
    process = invoke(second, "reverse2")
    thread.join(5)
    assert replies == [process]


def test_owner_and_configuration_fence(tmp_path, make):
    first = make()
    old = invoke(first, "a")
    other = registry(tmp_path, "another")
    try:
        assert invoke(other, "b").pid != old.pid
        first._construction_params.mcp_servers["sample"]["args"][-1] = "next"
        assert invoke(first, "c").pid != old.pid
        assert old.returncode is not None
    finally:
        other.close_mcp_clients()


def test_idle_reap_and_fresh_discovery(tmp_path, make, caplog):
    caplog.set_level(logging.INFO)
    tools = make(idle=1)
    process = invoke(tools, "one")
    # 日志先写、进程随后才收走；慢机器上两步隔得久，所以两件事都等到。
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and (process.returncode is None or "MCP_IDLE" not in caplog.text):
        time.sleep(0.025)
    assert process.returncode is not None and "MCP_IDLE" in caplog.text
    assert invoke(tools, "two").pid != process.pid
    assert len((tmp_path / "lists").read_text().splitlines()) == 2


def test_refused_owner_backs_off_across_registry_close_and_recovers(tmp_path, make):
    (tmp_path / "refuse").touch()
    for _ in range(3):
        tools = make()
        tools.prepare_for_run()
        snapshot = tools.runtime_snapshot(allowed_tools=[NAME])
        text = tools.render_catalog_section(runtime_snapshot=snapshot)
        tools.close_mcp_clients()
    assert len((tmp_path / "starts").read_text().splitlines()) == 1
    assert all(word in text for word in ("sample", "门户尚未初始化", "其他", "稍后"))
    (tmp_path / "refuse").unlink()
    time.sleep(1.1)
    assert invoke(make(), "healed").returncode is None


@pytest.mark.parametrize("cancel", [False, True])
def test_late_reply_after_timeout_or_cancel_cannot_satisfy_next_run(tmp_path, make, cancel):
    from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token

    first, second = make(), make()
    process = invoke(first, "a")
    assert invoke(second, "b") is process
    token = CancellationToken()
    outcomes = []

    def send():
        with bind_cancellation_token(token):
            outcomes.append(first.tools[NAME].execute({"value": "reverse-late"}))

    thread = Thread(target=send)
    thread.start()
    deadline = time.monotonic() + 2
    while len((tmp_path / "calls").read_text().splitlines()) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len((tmp_path / "calls").read_text().splitlines()) == 3
    if cancel:
        token.cancel()
    thread.join(5)
    assert outcomes[0].reported_error_code == ("MCP_CANCELLED" if cancel else "MCP_TIMEOUT")
    assert invoke(second, "next") is process
    assert invoke(first, "final") is process


def test_connection_generation_invalidates_all_old_proxies(tmp_path, make):
    first, second = make(), make()
    original = invoke(first, "one")
    assert invoke(second, "two") is original
    stale = second.tools[NAME]
    original.terminate()
    assert stale.transport.inbox.closed.wait(5)
    replacement = invoke(first, "new")
    assert replacement.pid != original.pid
    assert not stale.execute({"value": "old"}).ok
    assert invoke(second, "fresh") is replacement
    assert len((tmp_path / "lists").read_text().splitlines()) == 2


def test_gateway_drain_closes_live_and_unstarted_registries(make):
    from agent_py_agent.agent.gateway_parts.background_resource_report import (
        begin_gateway_mcp_drain,
        open_gateway_mcp_pool,
    )

    first, second, lazy = make(), make(), make(declared=True)
    process = invoke(first, "one")
    assert invoke(second, "two") is process
    lazy.prepare_for_run()
    try:
        finish = begin_gateway_mcp_drain()
        assert finish(2) == 0
        assert process.returncode is not None
        assert not lazy.tools[NAME].execute({"value": "late"}).ok
        assert not first.tools[NAME].execute({"value": "late"}).ok
    finally:
        open_gateway_mcp_pool()


def test_different_grants_and_revoked_authority_cannot_borrow_other_runs(tmp_path, make):
    from agent_py_agent.agent.tooling.mcp_client import MCPError

    first, second = make(), make()
    process = invoke(first, "initial")
    second.prepare_for_run()
    assert NAME not in second.runtime_snapshot(allowed_tools=["read_file"]).available_tool_names
    assert NAME in second.runtime_snapshot(allowed_tools=[NAME]).available_tool_names

    def revoked():
        raise PermissionError

    with pytest.raises(MCPError) as error:
        second._mcp_clients[0].call_tool("echo", {"value": "forbidden"}, authority_check=revoked)
    assert error.value.effect_outcome == "not_started"
    assert len((tmp_path / "calls").read_text().splitlines()) == 1
    assert invoke(first, "valid") is process


def test_server_selection_respects_surface_and_uses_full_catalog_on_demand(tmp_path, make):
    tools = make()
    servers = tools._construction_params.mcp_servers
    servers["other"] = dict(servers["sample"], allowed_surfaces=["private"])
    assert invoke(tools, "only-sample").returncode is None
    assert NAME in tools.runtime_snapshot(surface="public").available_tool_names
    assert len((tmp_path / "starts").read_text().splitlines()) == 1
    assert {NAME, "mcp__other__echo"} <= tools.runtime_snapshot(surface="private").available_tool_names
    assert len((tmp_path / "starts").read_text().splitlines()) == 2


def test_backoff_reuses_refusal_without_connecting_and_is_owner_local(tmp_path, make, monkeypatch):
    from agent_py_agent.agent.tooling.mcp_client import RegistryMCPClient

    (tmp_path / "refuse").touch()
    denied = make()
    denied.prepare_for_run()
    assert NAME not in denied.runtime_snapshot(allowed_tools=[NAME]).available_tool_names
    (tmp_path / "refuse").unlink()
    another = registry(tmp_path, "other-owner")
    try:
        assert invoke(another, "ok").returncode is None
    finally:
        another.close_mcp_clients()
    again = make()
    again.prepare_for_run()
    monkeypatch.setattr(RegistryMCPClient, "reconnect", lambda _: pytest.fail("退避期不应触发连接"))
    snapshot = again.runtime_snapshot(allowed_tools=[NAME])
    assert "门户尚未初始化" in again.render_catalog_section(runtime_snapshot=snapshot)
    hidden = again.runtime_snapshot(allowed_tools=["read_file"])
    assert "门户尚未初始化" not in again.render_catalog_section(runtime_snapshot=hidden)
    assert len((tmp_path / "starts").read_text().splitlines()) == 2


def test_refresh_changes_all_facades_without_restarting_server(tmp_path, make):
    first, second = make(), make()
    process = invoke(first, "initial")
    assert invoke(second, "peer") is process
    client = first._mcp_clients[0]
    client.connection().inbox.tools_changed = True
    first.prepare_for_run_and_wait()
    assert not second.tools[NAME].availability().available
    assert invoke(second, "refreshed") is process
    assert len((tmp_path / "lists").read_text().splitlines()) == 2


def test_release_during_authority_check_prevents_send(tmp_path, make):
    from agent_py_agent.agent.tooling.mcp_client import MCPError

    first, second = make(), make()
    process = invoke(first, "one")
    assert invoke(second, "two") is process
    with pytest.raises(MCPError) as error:
        first._mcp_clients[0].call_tool("echo", {"value": "late"}, authority_check=first.close_mcp_clients)
    assert error.value.effect_outcome == "not_started"
    assert invoke(second, "three") is process
    assert len((tmp_path / "calls").read_text().splitlines()) == 3


def test_in_place_change_does_not_reauthorize_frozen_proxy(make):
    tools = make()
    process = invoke(tools, "initial")
    old = tools.tools[NAME]
    old.transport.inbox.tools_changed = True
    tools.prepare_for_run_and_wait()
    assert not old.execute({"value": "obsolete"}).ok
    assert invoke(tools, "fresh") is process


def test_gateway_cleanup_drains_both_catalog_types_on_original_deadline(make, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.background_resource_report import open_gateway_mcp_pool
    from agent_py_agent.cli.gateway_process import _cmd_gateway_run_cleanup
    from agent_py_agent.tests.test_gateway_model_call_shutdown_settlement import _cleanup_request

    dynamic, declared = make(), make(declared=True, revision="declared")
    processes = [invoke(dynamic, "one"), invoke(declared, "two")]
    assert invoke(declared, "again") is processes[1]
    request, _ = _cleanup_request(monkeypatch, [], SimpleNamespace())
    try:
        report = _cmd_gateway_run_cleanup(request)
        assert report["drain_complete"], report["unresolved_operation_refs"]
        assert all(process.returncode is not None for process in processes)
    finally:
        open_gateway_mcp_pool()
