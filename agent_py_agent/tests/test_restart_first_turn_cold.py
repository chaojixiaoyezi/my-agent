"""只在临时目录使用 Echo、合成供应商响应与受控目录；不启动网络或真实 MCP。"""
from __future__ import annotations

import json
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import model_request_selection
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_context, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.tooling import mcp_client
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.tests.test_b3_rework_provider_capability import _agent, _Provider, _snapshots


def test_echo_first_model_has_one_exact_additive_breakdown(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner"),
                                    enable_tools=True, enable_plugins=False), tmp_path)
    try:
        profile = "c4b39f30-cb97-4213-a822-c03baa521c7e"
        assert execute_model_profile_operation(agent, "add", {"profile_id": profile, "profile": {
            "model_backend": "echo", "model_name": "fixture", "transport": "offline", "capability": "agentic",
        }})["ok"]
        assert execute_model_profile_operation(agent, "set_default", {"profile_id": profile})["ok"]
        paths = gateway_paths(agent)
        paths.processing.mkdir(parents=True, exist_ok=True)
        request = {"id": "fixture", "kind": "ask", "prompt": "synthetic echo",
                   "status": "processing", "turn_phase": "open", "execution_attempt_id": "attempt",
                   "conversation": {"canonical_user_id": agent.home_paths.owner_id, "channel": "chat",
                                    "channel_conversation_id": "session", "channel_user_id": agent.home_paths.owner_id}}
        path = paths.processing / "fixture.json"
        path.write_text(json.dumps(request))
        stages = {"lane_queue_ms": 12345}
        context = request_context.GatewayAskRunContext(
            agent, request, path, paths.responses / path.name, request["id"], None, stages=stages,
        )
        request_execution._run_gateway_ask(context)
        steps = stages["first_model_steps_ms"]
        assert set(steps) == {"run_setup", "tools_prepare", "tools_snapshot", "protocol", "memory",
                              "context", "prompt", "preflight", "dispatch"}
        assert all(type(value) is int and value >= 0 for value in steps.values())
        assert sum(steps.values()) == stages["first_model_request_ms"] == stages["model_wait_segments_ms"][0]["started_ms"]
        assert stages["lane_queue_ms"] == 12345
        assert set(stages["first_model_detail"]) == {"mcp_dependencies"}
    finally:
        agent.tools.close_mcp_clients()


def test_probe_measurement_counts_physical_calls_even_when_schema_has_two_steps(tmp_path, monkeypatch):
    provider = _Provider()
    agent = _agent(tmp_path, "http://127.0.0.1:1/v1")
    monkeypatch.setattr(agent.backend, "request_json", lambda path, payload, headers, **kwargs: provider.reply(path, payload)[1])
    stages = {}
    try:
        with request_execution._ModelRequestStageTiming() as clock:
            clock.bind(agent, stages, request_id="run")
            with model_request_selection.model_request_selection_scope(SimpleNamespace(model_request_stage_timing=clock)):
                _snapshots(agent)
                _snapshots(agent)  # 缓存读取不是第二次物理探针。
                segment = clock.start(agent, "run")
                clock.finish(segment)
        assert provider.probes == ["native", "shallow", "off_list"]
        assert not provider.business
        details = stages["first_model_detail"]
        assert {key: item["count"] for key, item in details.items()} == {
            "probe_native": 1, "probe_shallow": 1, "probe_off_list": 1, "mcp_dependencies": 2,
        }
        assert all(set(item) == {"count", "ms"} and item["ms"] >= 0 for item in details.values())
    finally:
        agent.tools.close_mcp_clients()


def test_only_original_agent_request_before_first_segment_can_change_stage(monkeypatch):
    tick, agent, stages = [0], object(), {}
    monkeypatch.setattr(request_execution, "monotonic_ns", lambda: tick[0])
    with request_execution._ModelRequestStageTiming() as clock:
        clock.bind(agent, stages, request_id="request")
        tick[0] = 1_900_000
        clock.checkpoint(agent, "request", "run_setup")
        tick[0] = 2_100_000
        clock.checkpoint(object(), "request", "prompt")
        clock.checkpoint(agent, "different", "prompt")
        clock.checkpoint(agent, "request", "not-an-internal-name")
        tick[0] = 3_700_000
        clock.checkpoint(agent, "request", "run_setup")
        tick[0] = 4_200_000
        first = clock.start(agent, "request")
        tick[0] = 7_000_000
        clock.finish(first)
        clock.checkpoint(agent, "request", "protocol")
        clock.finish(clock.start(agent, "request"))
    clock.checkpoint(agent, "request", "prompt")
    assert stages["first_model_steps_ms"] == {"run_setup": 3, "dispatch": 1}
    assert stages["first_model_request_ms"] == 4


class _SyntheticTransport:
    def __init__(self):
        self.released = False
        self.confirm_revoke = True
        self.inbox = SimpleNamespace(tools_changed=False)
        self.trace = []

    def revoke(self):
        self.trace.append("revoke")
        return self.confirm_revoke

    def terminate(self, **kwargs):
        self.trace.append("terminate")
        limit = monotonic() + 6
        while not self.released and monotonic() < limit:
            sleep(0.002)
        return SimpleNamespace(confirmed=True)


@pytest.mark.parametrize("surface", ["tui", "feishu"])
@pytest.mark.parametrize("case", ["cold", "exact", "eager", "timeout", "prior", "other_transport", "revoking", "identity_live"])
def test_only_revoked_cold_optional_remote_refusal_detaches_cleanup(tmp_path, monkeypatch, surface, case):
    transport = _SyntheticTransport()
    transport.confirm_revoke = case != "revoking"
    server_config = {"command": "synthetic-not-launched", "connect_timeout": 3, "default_effect": "read_only"}
    if case == "eager":
        server_config["eager_surfaces"] = [surface]
    tools = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, operation_owner_id=("local/main" if surface == "tui" else "providers/feishu/users/mock"),
        max_chars=1000, max_entries=20, max_matches=10, web_max_chars=1000, http_timeout=10,
        catalog_limit=10, retrieval_limit=3, vector_search_enabled=False, mcp_servers={"fixture": server_config},
    ))
    starts = []

    def connect(server):
        starts.append(server)
        server._transport = transport if case != "other_transport" else None
        server._identity_lease = SimpleNamespace(
            transport=transport, revoke=lambda: transport.trace.append("retire_identity"), alive=lambda: case == "identity_live",
        )
        return transport

    def fail(server, *, transport):
        code = "MCP_TIMEOUT" if case == "timeout" else "MCP_REMOTE_ERROR"
        raise mcp_client.MCPError("synthetic", code=code, effect_outcome="not_started")

    monkeypatch.setattr(mcp_client._SharedMCPServer, "reconnect", connect)
    monkeypatch.setattr(mcp_client._SharedMCPServer, "list_tools", fail)
    try:
        tools.prepare_for_run()
        client, = tools._mcp_clients
        if case == "prior":
            client.published_catalog = object()
        grants = ["mcp__fixture__read"] if case == "exact" else None
        end = monotonic() + (1.0 if case == "cold" else 0.25)
        snapshot = tools.runtime_snapshot(allowed_tools=grants, surface=surface, mcp_deadline=end)
        elapsed_to_deadline = monotonic() - end
        assert transport.trace == ["retire_identity", "revoke", "terminate"]
        assert not any(name.startswith("mcp__fixture__") for name in snapshot.available_tool_names)
        pending = tools._mcp_connecting[id(client)]
        assert not pending.is_set() and starts[0].busy == 1 and starts[0].failure is None
        if case == "cold":
            assert elapsed_to_deadline < 0
            assert any(item[:2] == ("mcp:fixture", "MCP_DISCOVERY_UNAVAILABLE")
                       and "MCP_REMOTE_ERROR" in item[2] for item in snapshot.unavailable_tools)
            assert not client.discovery_denied_for(object())
            assert client.discovery_denied_for(pending)
            explicit_end = monotonic() + 0.08
            tools.runtime_snapshot(allowed_tools=["mcp__fixture__read"], surface=surface, mcp_deadline=explicit_end)
            assert monotonic() >= explicit_end
        else:
            assert elapsed_to_deadline >= 0
        transport.released = True
        assert pending.wait(3)
        assert starts[0].busy == 0 and starts[0].failure and starts[0].retry_at > monotonic()
        if case == "cold":
            assert not client.discovery_denied_for(pending)
        tools.runtime_snapshot(allowed_tools=grants, surface=surface)
        assert len(starts) == 1
    finally:
        transport.released = True
        for pending in tuple(tools._mcp_connecting.values()):
            pending.wait(3)
        tools.close_mcp_clients()
        for server in starts:
            server.stop()


def test_a_server_that_stays_away_makes_only_the_first_question_wait(tmp_path, monkeypatch):
    """服务一直不回应：第一次提问等满时限，之后的提问不等，它在后台重连；点名要它的工具才等；恢复后工具自动回来。"""
    def registry():
        return ToolRegistry(ToolRegistryParams(
            workspace_root=tmp_path, operation_owner_id="providers/feishu/users/mock", max_chars=1000, max_entries=20,
            max_matches=10, web_max_chars=1000, http_timeout=10, catalog_limit=10, retrieval_limit=3, vector_search_enabled=False,
            mcp_servers={"fixture": {"command": "synthetic-not-launched", "connect_timeout": 0.6, "default_effect": "read_only"}},
        ))

    healthy, starts = Event(), []

    def connect(server):
        starts.append(server)
        if healthy.wait(0.6):
            server._transport = SimpleNamespace(inbox=SimpleNamespace(tools_changed=False), alive=lambda: True)
            return server._transport
        raise mcp_client.MCPError("synthetic", code="MCP_TIMEOUT", effect_outcome="not_started")

    def ask(tools, allowed=None):
        tools.prepare_for_run()
        started = monotonic()
        snapshot = tools.runtime_snapshot(allowed_tools=allowed, surface="feishu")
        return monotonic() - started, snapshot

    monkeypatch.setattr(mcp_client._SharedMCPServer, "reconnect", connect)
    monkeypatch.setattr(mcp_client._SharedMCPServer, "disconnect", lambda server, transport=None: None)
    first, second = registry(), registry()
    try:
        assert ask(first)[0] > 0.4
        server, = starts
        for tools in (first, second):  # 第二份注册表是同一个人重建出来的，也不必先等一遍
            assert _until(lambda: server.failure and not server.busy)
            server.retry_at = 0.0
            waited, snapshot = ask(tools)
            assert waited < 0.3 and _until(lambda: len(starts) > 1)
            assert any(item[:2] == ("mcp:fixture", "MCP_DISCOVERY_UNAVAILABLE") for item in snapshot.unavailable_tools)
            starts[:] = starts[:1]
        assert _until(lambda: not server.busy)
        server.retry_at = 0.0
        assert ask(second, ["mcp__fixture__read"])[0] > 0.4
    finally:
        healthy.set()
        for tools in (first, second):
            tools.close_mcp_clients()


def _until(condition):
    limit = monotonic() + 5
    while not condition() and monotonic() < limit:
        sleep(0.01)
    return condition()
