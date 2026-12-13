"""Synthetic pre-call checks: ordinary processing file, fake catalog, no server or transport."""
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_binding, request_context, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.tooling import registry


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


def _registry():
    result = SimpleNamespace(_mcp_closed=SimpleNamespace(is_set=lambda: False), _mcp_borrow_released=False,
                             _tool_catalog_lock=nullcontext(), _plugin_projection_lock=nullcontext(),
                             _mcp_prepare_lock=nullcontext(), _mcp_connecting={}, _mcp_retry_state={},
                             _mcp_clients=[], tools={}, plugins_enabled=False,
                             current_disabled_tool_names=lambda: set())
    result._mcp_catalog_owner = result
    return result


@pytest.mark.parametrize(("eager", "allowed", "waits"), [
    (False, None, 0), (True, None, 1), (False, ["mcp__fake__read"], 1), (False, ["other"], 0),
])
def test_dynamic_catalog_uses_background_for_optional_dependencies(eager, allowed, waits):
    owner = _registry()
    config = SimpleNamespace(name="fake", connect_timeout=2, eager_surfaces=("chat",) if eager else ())
    client = SimpleNamespace(config=config, catalog_requested=True, refusal=("MCP_SERVER_START_FAILED", "fixture"))
    owner._mcp_clients.append(client)
    waited = []
    event = SimpleNamespace(is_set=lambda: bool(waited), wait=waited.append)
    owner._mcp_connecting[id(client)] = event
    registry._await_registry_mcp_dependencies(owner, allowed, None, "run", "chat")
    assert len(waited) == waits


def test_optional_cold_discovery_starts_but_does_not_join(monkeypatch):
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
    assert not waits
    registry._finish_registry_connection(owner, client, owner._mcp_connecting[id(client)], (1, float("inf")))
    registry._await_registry_mcp_dependencies(owner, None, None, "run", "")
    assert attempts == [client]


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
