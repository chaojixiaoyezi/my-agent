"""真实原生适配器的估算缓存与发送面回归。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model import context_pressure
from agent_py_agent.agent.backends.anthropic import AnthropicCompatibleBackend
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.provider_headers import provider_session_scope
from agent_py_agent.agent.backends.responses import OpenAIResponsesBackend
from agent_py_agent.agent.backends.tool_ir import UserTurn
from agent_py_agent.agent.common import hot_json
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolChoice,
    ToolProtocolSnapshot,
)
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    runtime_snapshot_for_model_specs,
)


def _specs():
    description = "读取指定资源的当前内容和状态。仅使用当前会话内已授权的资源引用。" * 3
    properties = {
        f"field_{index:02d}": {"type": "string", "description": description}
        for index in range(15)
    }
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    search = make_test_model_spec(
        "tool_search",
        input_schema={"type": "object", "properties": {"action": {"type": "string", "enum": ["search"]}}},
    )
    return search, *(make_test_model_spec(f"fixture_{index:02d}", input_schema=schema, category="fixtures")
                     for index in range(65))


def _case(tmp_path, backend_type=AnthropicCompatibleBackend):
    backend = backend_type(BackendOptions(
        api_base="https://provider.invalid/v1", api_key="synthetic", model_name="fixture",
        stream_enabled=False, prompt_cache_enabled=True, context_window_tokens=128_000,
    ))
    config = AgentConfig(auto_save_memory=False)
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=10_000, max_entries=100, max_matches=100,
        web_max_chars=10_000, http_timeout=4, catalog_limit=100, retrieval_limit=4,
        vector_search_enabled=False, live_config=config, defer_mcp_connect=True,
        catalog_deferred_categories=["fixtures"],
    ))
    agent = SimpleNamespace(config=config, tools=registry, backend=backend)
    capability = ProviderToolCapability(
        backend.name, backend._tool_endpoint(), backend.model_name, backend.stream_enabled,
        True, "offline-fixture", schema_dialect=backend.native_schema_dialect,
    )
    specs = _specs()
    ordered_names = [spec.name for spec in specs]
    snapshot = runtime_snapshot_for_model_specs(specs, run_id="wire-cache")
    params = ToolLoopExecuteParams(
        user_prompt="固定的测试请求", memories=[], runtime_injections=[], prompt_files=[],
        tool_catalog_section="", tool_recommendations_section="", tool_context=[],
        effective_on_chunk=None, allowed_tools=None, write_boundary=None, task_attributes={},
        request_id="wire-test", run_id="wire-cache", task_id="", one_shot_tool_calls=set(),
        executed_tools=[], archive_tool_calls=[], tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot("wire-cache", "native", capability),
        loaded_tool_names=ordered_names, tool_ir_history=[UserTurn("固定的测试请求")],
    )
    return agent, params


def _observe(monkeypatch, backend):
    seen = SimpleNamespace(projected=[], assembled=[], wire_bytes=[])
    name = "project_native_request_payload" if backend.native_schema_dialect == "responses" else "project_generate_payload"
    project = getattr(backend, name)
    payload_name = "_responses_payload" if backend.native_schema_dialect == "responses" else "_request_payload"
    assembly = getattr(backend, payload_name)

    def count_projection(*args, **kwargs):
        seen.projected.append(len(kwargs["tools"] or ()))
        payload = project(*args, **kwargs)
        if payload is not None:
            seen.wire_bytes.append(len(hot_json.dumps(payload.get("tools"), ensure_ascii=False, compact=True).encode()))
        return payload

    def count_payload(request):
        seen.assembled.append(len(request.tools or ()))
        return assembly(request)

    monkeypatch.setattr(backend, name, count_projection)
    monkeypatch.setattr(backend, payload_name, count_payload)
    return seen


@pytest.mark.parametrize("backend_type", [AnthropicCompatibleBackend, OpenAICompatibleBackend, OpenAIResponsesBackend])
def test_warm_native_estimate_skips_full_tool_projection(tmp_path, monkeypatch, backend_type):
    agent, params = _case(tmp_path, backend_type)
    seen = _observe(monkeypatch, agent.backend)
    cold = context_pressure.model_visible_context_snapshot(agent, params, params.user_prompt)
    assert cold.raw_estimated_tokens > 0 and cold.tool_schema_tokens > 0
    assert seen.projected and set(seen.projected) == {66}
    assert min(seen.wire_bytes) >= 300_000
    assert seen.projected == seen.assembled

    from agent_py_agent.agent.agent_core.native_tool_protocol import NativeToolSurface

    materializations = []
    original_materialize = NativeToolSurface.materialize

    def count_materialization(surface):
        materializations.append(len(surface.ordered_names))
        return original_materialize(surface)

    monkeypatch.setattr(NativeToolSurface, "materialize", count_materialization)
    seen.projected.clear()
    seen.assembled.clear()
    for _ in range(10):
        assert context_pressure.model_visible_context_snapshot(agent, params, params.user_prompt) == cold
        assert context_pressure._model_visible_surface_fingerprint(agent, params, params.user_prompt) == cold.context_surface_fingerprint
    assert seen.projected == seen.assembled == materializations == []

    live = context_pressure.project_live_native_request(agent, params, params.user_prompt)
    assert live.wire_view is not None
    assert context_pressure.request_projection_surface_fingerprint(agent, live) == cold.context_surface_fingerprint
    assert context_pressure.projected_model_context_components(live)[0] == cold.raw_estimated_tokens
    assert seen.projected == seen.assembled == materializations == [66]


def test_ordered_schema_keys_choice_and_messages_cache_tail_each_change_surface(tmp_path, monkeypatch):
    agent, params = _case(tmp_path)
    seen = _observe(monkeypatch, agent.backend)
    prompt = params.user_prompt
    initial = context_pressure.model_visible_context_snapshot(agent, params, prompt)
    initial_wire = context_pressure.project_live_native_request(agent, params, prompt).wire_view
    assert initial_wire is not None and initial_wire.tools[-1]["cache_control"] == {"type": "ephemeral"}

    original = params.tool_runtime_snapshot
    *other, tail = original.specs
    reordered_schema = {key: tail.input_schema[key] for key in reversed(tuple(tail.input_schema))}
    swapped = replace(tail, input_schema=reordered_schema)
    changed_snapshot = runtime_snapshot_for_model_specs((*other, swapped), run_id=params.run_id)
    assert swapped.input_schema == tail.input_schema
    assert list(swapped.input_schema) != list(tail.input_schema)
    reordered = replace(params, tool_runtime_snapshot=changed_snapshot)
    changed = context_pressure.model_visible_context_snapshot(agent, reordered, prompt)
    corrected_wire = context_pressure.project_live_native_request(agent, reordered, prompt).wire_view
    assert corrected_wire is not None and corrected_wire.tool_names == initial_wire.tool_names
    assert corrected_wire.tools_digest != initial_wire.tools_digest
    assert initial.context_surface_fingerprint != changed.context_surface_fingerprint

    seen.projected.clear()
    reordered.live_archive_state["tool_choice"] = ToolChoice.specific(corrected_wire.tool_names[-1])
    forced = context_pressure.model_visible_context_snapshot(agent, reordered, prompt)
    assert seen.projected == [66, 66]
    assert forced.context_surface_fingerprint != changed.context_surface_fingerprint
    assert context_pressure.project_live_native_request(agent, reordered, prompt).wire_view.payload["tool_choice"] == {
        "type": "tool", "name": corrected_wire.tool_names[-1],
    }

    seen.projected.clear()
    agent.backend.prompt_cache_enabled = False
    cache_off = context_pressure.model_visible_context_snapshot(agent, reordered, prompt)
    assert seen.projected == [66, 66]
    assert cache_off.context_surface_fingerprint != forced.context_surface_fingerprint
    assert "cache_control" not in context_pressure.project_live_native_request(agent, reordered, prompt).wire_view.tools[-1]

    seen.projected.clear()
    assert context_pressure.model_visible_context_snapshot(agent, reordered, prompt) == cache_off
    assert seen.projected == []


def test_loaded_order_moves_only_the_real_messages_tail_marker(tmp_path, monkeypatch):
    agent, params = _case(tmp_path)
    seen = _observe(monkeypatch, agent.backend)
    prompt = params.user_prompt
    original = context_pressure.model_visible_context_snapshot(agent, params, prompt)
    ordered = context_pressure.project_live_native_request(agent, params, prompt).wire_view
    assert ordered.tools[-1]["name"] == "fixture_64" and ordered.tools[-1]["cache_control"] == {"type": "ephemeral"}
    params.live_archive_state["loaded_tool_order"][-2:] = ["fixture_64", "fixture_63"]
    seen.projected.clear()

    changed = context_pressure.model_visible_context_snapshot(agent, params, prompt)
    assert seen.projected == [66, 66]
    assert changed.context_surface_fingerprint != original.context_surface_fingerprint
    wire = context_pressure.project_live_native_request(agent, params, prompt).wire_view
    assert wire.tool_names[-2:] == ("fixture_64", "fixture_63")
    assert "cache_control" not in wire.tools[-2] and wire.tools[-1]["cache_control"] == {"type": "ephemeral"}


def test_known_media_falls_back_without_assembling_media_bytes(tmp_path, monkeypatch):
    agent, params = _case(tmp_path)
    seen = _observe(monkeypatch, agent.backend)
    prompt = params.user_prompt
    original = context_pressure.model_visible_context_snapshot(agent, params, prompt)
    params.provider_history_messages.append({"role": "user", "content": [{
        "type": "image", "source": {"type": "local_file", "sha256": "0" * 64, "path": str(tmp_path / "missing")},
    }]})
    seen.projected.clear()

    media = context_pressure.model_visible_context_snapshot(agent, params, prompt)
    assert seen.projected == []
    assert media.context_surface_fingerprint == original.context_surface_fingerprint
    live = context_pressure.project_live_native_request(agent, params, prompt)
    assert live.wire_view is None
    total, parts = context_pressure.projected_model_context_components(
        live, media_token_reserve=context_pressure.media_token_reserve(),
    )
    assert media.raw_estimated_tokens == total and media.messages_tokens == parts["messages_tokens"]
    assert media.messages_tokens >= context_pressure.media_token_reserve() > 0
    for _ in range(10):
        assert context_pressure.model_visible_context_snapshot(agent, params, prompt) == media
    assert seen.projected == []


@pytest.mark.parametrize("backend_type", [OpenAICompatibleBackend, OpenAIResponsesBackend])
def test_cache_routing_and_model_switch_invalidate_estimate(tmp_path, monkeypatch, backend_type):
    agent, params = _case(tmp_path, backend_type)
    agent.backend.api_base = "https://api.openai.com/v1"
    seen = _observe(monkeypatch, agent.backend)
    prompt = params.user_prompt
    initial = context_pressure.model_visible_context_snapshot(agent, params, prompt)
    seen.projected.clear()

    with provider_session_scope(("synthetic-owner",), "session-one"):
        routed = context_pressure.model_visible_context_snapshot(agent, params, prompt)
        assert routed.context_surface_fingerprint != initial.context_surface_fingerprint
        assert seen.projected == [66, 66]
        seen.projected.clear()
        assert context_pressure.model_visible_context_snapshot(agent, params, prompt) == routed
        assert seen.projected == []
        agent.backend.model_name = "fixture-changed"
        switched = context_pressure.model_visible_context_snapshot(agent, params, prompt)
        assert switched.context_surface_fingerprint != routed.context_surface_fingerprint
        assert seen.projected == [66, 66]


def test_same_native_revision_shares_one_cold_estimate(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from agent_py_agent.agent.agent_core import native_tool_protocol

    agent, params = _case(tmp_path)
    seen = _observe(monkeypatch, agent.backend)
    render = native_tool_protocol.render_presented_tool
    both_rendering = Barrier(2)

    def concurrent_cold_render(spec, *args, **kwargs):
        if spec.name == "tool_search":
            both_rendering.wait(10)
        return render(spec, *args, **kwargs)

    monkeypatch.setattr(native_tool_protocol, "render_presented_tool", concurrent_cold_render)
    with ThreadPoolExecutor(2) as pool:
        requests = [pool.submit(context_pressure.model_visible_context_snapshot, agent, params, params.user_prompt)
                    for _ in range(2)]
        first, second = (request.result(15) for request in requests)
    assert first == second
    assert seen.projected == seen.assembled == [66, 66]
