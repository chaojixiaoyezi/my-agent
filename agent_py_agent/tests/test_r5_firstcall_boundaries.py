"""Synthetic pre-call checks: ordinary processing file, fake catalog, no server or transport."""
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_binding, request_context, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.tooling import registry
from agent_py_agent.agent.tooling.mcp_registration import MCPProxyTool
from agent_py_agent.agent.tooling.models import (
    EffectResolverPolicy,
    ToolModelSpec,
    ToolRuntimePolicy,
)


@pytest.mark.parametrize("owner", ["local/main", "feishu/user/mock"])
def test_explicit_thread_prepares_once_and_claim_is_durable_before_lane(tmp_path, monkeypatch, owner):
    paths = gateway_paths_from_root(tmp_path / "queue")
    ensure_gateway_folders(paths)
    path = paths.processing / "r.json"
    request = {"id": "r", "prompt": "one", "status": "processing", "lease_epoch": 2, "created_at": 1.0,
               "execution_attempt_id": "attempt", "conversation": {"thread_id": "t"}, "metadata": {"owner": owner}}
    path.write_text(json.dumps(request))
    agent = SimpleNamespace(conversation_store=object(), home_paths=SimpleNamespace(owner_id=owner))
    context = request_context.GatewayAskRunContext(agent, request, path, paths.responses / path.name, "r", None)
    reads, writes = [], []
    original = request_binding.update_json_file_atomic

    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        writes.append(json.loads(path.read_text()))
        return result

    def preflight(inputs):
        reads.append(inputs.request_id)
        return request_context.GatewayConversationContext(thread_id="t")

    class AtLane(Exception):
        pass

    def enter(lane):
        saved = json.loads(path.read_text())
        assert saved == request
        assert saved["conversation_claim"] == {"schema_version": "gateway_conversation_claim.v1", "request_id": "r",
                                               "thread_id": "t", "task_id": "gateway:r"}
        assert saved["request_stage_timing"]["lock_wait_started_at"] > 0
        assert saved["request_stage_timing"]["lease_epoch"] == 2
        assert saved["metadata"] == {"owner": owner}
        assert lane.thread_id == "t"
        raise AtLane

    monkeypatch.setattr(request_binding, "update_json_file_atomic", record)
    monkeypatch.setattr(request_context, "preflight_gateway_conversation", preflight)
    monkeypatch.setattr(request_execution, "selected_model_scope", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(request_binding, "conversation_run_lane", enter)
    with pytest.raises(AtLane):
        request_execution._run_gateway_ask(context)
    assert (len(reads), len(writes)) == (1, 1)


@pytest.mark.parametrize("live", [None, {}, {"execution_attempt_id": " r "}])
def test_claim_uses_transition_attempt_even_without_live_attempt(tmp_path, live):
    paths = gateway_paths_from_root(tmp_path / "queue")
    ensure_gateway_folders(paths)
    path = paths.processing / "r.json"
    payload = {"id": "r", "status": "processing", "execution_attempt_id": "r", "lease_epoch": 2}
    path.write_text(json.dumps(payload))
    request = None if live is None else {"id": "r", "lease_epoch": 2, **live}
    writer = request_binding.GatewayTaskBindingWriter(path, "r", request, "r")
    assert writer.bind_conversation_claim("t", wait_started_at=5.0)
    saved = json.loads(path.read_text())
    assert saved["conversation_claim"]["thread_id"] == "t"
    if request is None:
        assert "request_stage_timing" not in saved
    else:
        stage = saved["request_stage_timing"]
        assert stage == request["request_stage_timing"]
        assert (stage["execution_attempt_id"], stage["lease_epoch"], stage["lock_wait_started_at"]) == ("r", 2, 5.0)


@pytest.mark.parametrize("stale", [{"execution_attempt_id": "older"}, {"lease_epoch": 1}])
def test_coalesced_claim_keeps_attempt_and_epoch_checks(tmp_path, stale):
    paths = gateway_paths_from_root(tmp_path / "queue")
    ensure_gateway_folders(paths)
    path = paths.processing / "r.json"
    payload = {"id": "r", "status": "processing", "execution_attempt_id": "r", "lease_epoch": 2}
    path.write_text(json.dumps(payload))
    request = {**payload, **stale}
    writer = request_binding.GatewayTaskBindingWriter(path, "r", request, "r")
    with pytest.raises(request_binding.ConversationPersistenceError):
        writer.bind_conversation_claim("t", wait_started_at=5.0)
    assert json.loads(path.read_text()) == payload
    assert "conversation_claim" not in request and "request_stage_timing" not in request


def _registry():
    result = SimpleNamespace(_mcp_closed=SimpleNamespace(is_set=lambda: False), _mcp_borrow_released=False,
                             _tool_catalog_lock=nullcontext(), _plugin_projection_lock=nullcontext(),
                             _mcp_prepare_lock=nullcontext(), _mcp_connecting={}, _mcp_retry_state={},
                             _mcp_clients=[], tools={}, plugins_enabled=False,
                             current_disabled_tool_names=lambda: set())
    result._mcp_catalog_owner = result
    return result


@pytest.mark.parametrize(("eager", "allowed", "waits"), [
    (False, None, 1), (True, None, 1), (False, ["mcp__fake__read"], 1), (False, ["other"], 0),
])
def test_dynamic_catalog_joins_only_relevant_inflight_discovery(eager, allowed, waits):
    owner = _registry()
    config = SimpleNamespace(name="fake", connect_timeout=2, eager_surfaces=("chat",) if eager else ())
    client = SimpleNamespace(config=config, catalog_requested=True, refusal=("MCP_SERVER_START_FAILED", "fixture"))
    owner._mcp_clients.append(client)
    waited = []
    event = SimpleNamespace(is_set=lambda: bool(waited), wait=waited.append)
    owner._mcp_connecting[id(client)] = event
    registry._await_registry_mcp_dependencies(owner, allowed, None, "run", "chat")
    assert len(waited) == waits


def test_cold_discovery_waits_once_then_observes_retry_deadline(monkeypatch):
    owner = _registry()
    config = SimpleNamespace(name="fake", connect_timeout=2)
    client = SimpleNamespace(config=config, catalog_requested=True, is_running=lambda: False,
                             is_closed=lambda: False, in_backoff=lambda now: False)
    owner._mcp_clients.append(client)
    attempts, waits = [], []

    def fake_discovery(registry_owner, claims, *, asynchronous):
        assert registry_owner is owner and asynchronous
        for target, event, *_ in claims:
            attempts.append(target)

            def wait(delay):
                waits.append(delay)
                event.set()

            monkeypatch.setattr(event, "wait", wait)

    monkeypatch.setattr(registry, "_run_registry_connections", fake_discovery)
    registry._await_registry_mcp_dependencies(owner, None, None, "run", "")
    assert attempts == [client]
    assert len(waits) == 1 and 0 < waits[0] <= config.connect_timeout
    registry._finish_registry_connection(owner, client, owner._mcp_connecting[id(client)], (1, float("inf")))
    registry._await_registry_mcp_dependencies(owner, None, None, "run", "")
    assert attempts == [client]
    assert len(waits) == 1


@pytest.mark.parametrize("surface", ["tui", "feishu"])
@pytest.mark.parametrize("refresh", [False, True])
def test_snapshot_freezes_new_non_eager_catalog_before_return(monkeypatch, tmp_path, surface, refresh):
    owner = _registry()
    owner.owner_scope_root = "" if surface == "tui" else str(tmp_path / "feishu" / "mock")
    owner.owner_type, owner.path_access_mode = "main_agent", "normal"
    owner._construction_params = SimpleNamespace()
    owner.disabled_tool_names = owner.default_hidden_tool_names = frozenset()
    owner.catalog_deferred_categories, owner._live_tool_gates = (), {}
    config = SimpleNamespace(name="fake", connect_timeout=2, allowed_surfaces=(surface,))
    client = SimpleNamespace(config=config, catalog_requested=True, tools_changed=refresh, running=refresh,
                             is_running=lambda: client.running, is_closed=lambda: False)
    owner._mcp_clients.append(client)
    policy = ToolRuntimePolicy(EffectResolverPolicy("read_only"))

    def publish(label):
        spec = ToolModelSpec("mcp__fake__read", label, {"type": "object", "properties": {}})
        owner.tools[spec.name] = MCPProxyTool(client, "read", spec, policy)

    if refresh:
        publish("stale")

    # 只在本轮真正等待时完成假发现，避免靠线程时序碰巧赶上快照。
    def fake_discovery(registry_owner, claims, *, asynchronous):
        assert registry_owner is owner and asynchronous
        for target, event, *_ in claims:
            assert target is client

            def finish(delay):
                assert 0 < delay <= config.connect_timeout
                client.running, client.tools_changed = True, False
                publish("current")
                registry._finish_registry_connection(owner, client, event, None)

            monkeypatch.setattr(event, "wait", finish)

    monkeypatch.setattr(registry, "_run_registry_connections", fake_discovery)
    snapshot = registry.ToolRegistry.runtime_snapshot
    assert not snapshot(owner, surface="hidden").available_tool_names
    snapshot(owner, surface=surface, mcp_deadline=0)
    assert not owner._mcp_connecting and client.running == refresh and client.tools_changed == refresh
    result = snapshot(owner, surface=surface)
    assert result.available_tool_names == {"mcp__fake__read"}
    assert result.runtime("mcp__fake__read").model_spec.description == "current"
    assert not owner._mcp_connecting


def test_disabled_empty_plugin_shard_skips_projection_but_enabled_does_not(monkeypatch):
    owner = _registry()
    owner.tools["ordinary"] = object()
    staged = []
    original = registry._catalog_projection

    def record(source):
        staged.append(source.plugins_enabled)
        return original(source)

    monkeypatch.setattr(registry, "_catalog_projection", record)
    registry._project_registry_run_tools(owner, object())
    owner.plugins_enabled = True
    registry._project_registry_run_tools(owner, object())
    assert list(owner.tools) == ["ordinary"]
    assert staged == [True]


def test_shared_endpoint_backoff_works_for_another_facade_without_starting_transport(monkeypatch):
    from agent_py_agent.agent.tooling import mcp_client

    key = ("local/main", "fake", b"synthetic")
    server = SimpleNamespace(failure=("MCP_SERVER_START_FAILED", "synthetic"), retry_at=60, retiring=False, users=set())
    monkeypatch.setattr(mcp_client, "_SHARED_SERVERS", {key: server})
    clients = [object.__new__(mcp_client.RegistryMCPClient) for _ in range(2)]
    for client in clients:
        client.key = key
        client.publication = None
        assert client.in_backoff(59) and not client.in_backoff(60)
    assert server.users == set(clients)
