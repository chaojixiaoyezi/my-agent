from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import native_tool_protocol
from agent_py_agent.agent.agent_core.native_tool_protocol import (
    native_schema_presentation,
    native_tool_presentation_scope,
    resolve_native_tool_surface,
    resolve_native_tools,
)
from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.anthropic import AnthropicCompatibleBackend
from agent_py_agent.agent.backends.base import (
    BackendOptions,
    ProviderOffListToolRejected,
    native_request_wire_view,
)
from agent_py_agent.agent.backends.errors import ProviderRequestRejectedError
from agent_py_agent.agent.backends.native_schema_presentation import render_presented_tool
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.responses import OpenAIResponsesBackend
from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_anthropic_tool
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import schema_detail
from agent_py_agent.agent.tooling.mcp_registration import MCPProxyTool
from agent_py_agent.agent.tooling.models import ToolInvocationContext
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolChoice,
    ToolProtocolSnapshot,
)
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
)
from agent_py_agent.tests.test_scoped_tool_schema_detail import UnfamiliarTool
from agent_py_agent.tests.test_tool_slimming_w6_wire_acceptance import _make_business_agent


def _backend(backend_type, *, stream=False):
    return backend_type(BackendOptions(api_base="http://127.0.0.1:1/v1", api_key="test-token",
                                       model_name="deployment-under-test", stream_enabled=stream))


def _view(backend, tools, choice=None):
    result = native_request_wire_view(backend, "排查配置", tools=tools, tool_choice=choice or ToolChoice.auto(),
                                     messages=None, request_options=None)
    assert result is not None
    return result


def _descriptor(backend, spec, *, compact=True, strict=False, detail=True):
    return render_presented_tool(spec, mode="compact" if compact else "full", dialect=backend.native_schema_dialect,
                                 strict=strict, detail_available=detail)


@pytest.mark.parametrize("backend_type", [AnthropicCompatibleBackend, OpenAICompatibleBackend])
@pytest.mark.parametrize("all_ready", [False, True])
def test_largest_six_real_frozen_wire_tables_fit_fourfold(tmp_path, monkeypatch, backend_type, all_ready):
    backend = _backend(backend_type)
    agent = (_make_business_agent(tmp_path, monkeypatch, tag="all-ready") if all_ready else
             SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "default")), tmp_path / "work"))
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="measure-ranking")
        all_specs = agent.tools.specs(include_orchestration=True, runtime_snapshot=snapshot)
        initial = agent.tools.model_visible_specs(runtime_snapshot=snapshot)
        assert len(initial) == 27
        assert "remember" in snapshot.available_tool_names and all(spec.name != "remember" for spec in initial)
        assert "skill_feedback" in {spec.name for spec in all_specs}
        assert "skill_feedback" not in {spec.name for spec in initial}
        rows = {spec.name: _descriptor(backend, spec, compact=False) for spec in all_specs}
        wire_weights = {name: estimate_tokens(_view(backend, [row]).tools[0]) for name, row in rows.items()}
        heaviest = sorted(all_specs, key=lambda spec: wire_weights[spec.name], reverse=True)[:6]
        assert len(heaviest) == 6
        for label, specs in (("initial", initial), ("all", all_specs), ("top-six", heaviest)):
            full = _view(backend, [rows[spec.name] for spec in specs])
            slim = _view(backend, [_descriptor(backend, spec, detail=spec.name != "tool_search") for spec in specs])
            full_tokens = estimate_tokens(list(full.tools))
            slim_tokens = estimate_tokens(list(slim.tools))
            print(backend.native_schema_dialect, all_ready, label, len(specs), full_tokens, slim_tokens,
                  len(json.dumps(full.tools, ensure_ascii=False, separators=(",", ":")).encode()),
                  len(json.dumps(slim.tools, ensure_ascii=False, separators=(",", ":")).encode()),
                  full.tool_names if label == "top-six" else "")
            assert full.tool_names == slim.tool_names
            if label == "top-six":
                assert 4 * slim_tokens <= full_tokens
        for spec in all_specs:
            spec.assert_schema_hash()
    finally:
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize("backend_type", [AnthropicCompatibleBackend, OpenAICompatibleBackend, OpenAIResponsesBackend])
def test_wire_projection_consumes_actual_payload_without_request_io(monkeypatch, backend_type):
    backend = _backend(backend_type)
    seen = []

    def capture(request):
        seen.append(request.payload)
        if backend_type is AnthropicCompatibleBackend:
            return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
        if backend_type is OpenAIResponsesBackend:
            return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(http, "post_json", capture)
    spec = make_test_model_spec("brand_new_contract", input_schema={
        "type": "object", "properties": {"b": {"type": "number"}, "a": {"type": "string"}},
    })
    tool = _descriptor(backend, spec)
    view = _view(backend, [tool])
    assert seen == []
    backend.generate("排查配置", tools=[tool], tool_choice=ToolChoice.auto())
    assert view.payload == seen[0] and view.tool_names == (spec.name,)
    reordered = {**tool, "input_schema": {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "number"}}}}
    assert _view(backend, [reordered]).tools_digest != view.tools_digest


def test_new_builtin_mcp_closed_union_and_canonical_action_order(tmp_path):
    backend = _backend(AnthropicCompatibleBackend)
    payload_schema = {"type": ["object", "null"], "properties": {
        "details": {"type": "string", "description": "中文说明" * 500},
    }}
    schema = {"type": "object", "properties": {
        "body": {"$ref": "#/$defs/Body"}, "action": {"type": "string", "enum": ["one", "two"]},
    }, "required": ["body", "action"], "$defs": {"Body": payload_schema}, "additionalProperties": False}
    built = UnfamiliarTool(schema)
    proxy = MCPProxyTool(SimpleNamespace(is_running=lambda: True, config=None), "discover-shape",
                         make_test_model_spec("mcp__unfamiliar__shape", input_schema=schema), make_test_runtime_policy())
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner")), tmp_path)
    try:
        for handler in (built, proxy):
            agent.tools.register(handler)
        snapshot = agent.tools.runtime_snapshot(run_id="new-names",
            allowed_tools=["tool_search", built.model_spec.name, built.model_spec.name + ":two", proxy.model_spec.name])
        for handler in (built, proxy):
            spec = snapshot.runtime(handler.model_spec.name).model_spec
            projected = _descriptor(backend, spec)
            assert list(projected["input_schema"]["properties"]) == ["body", "action"]
            assert projected["input_schema"]["properties"]["body"] == {"type": ["object", "null"]}
            actions = projected["input_schema"]["properties"]["action"]["enum"]
            assert actions == (["two"] if handler is built else ["one", "two"])
            assert projected["input_schema"]["required"] == ["body", "action"]
            assert _descriptor(backend, spec, strict=True) == tool_model_spec_to_anthropic_tool(spec)
    finally:
        agent.tools.close_mcp_clients()

    closed = make_test_model_spec("closed_union_example", input_schema={"oneOf": [
        {"type": "object", "properties": {"action": {"const": "look", "description": "A" * 1000}},
         "required": ["action"], "additionalProperties": False},
        {"type": "object", "properties": {"action": {"enum": ["get", "put"]}}, "additionalProperties": False},
    ]})
    shallow = _descriptor(backend, closed)["input_schema"]
    assert shallow["properties"]["action"] == {"enum": ["look", "get", "put"]}
    assert "required" not in shallow


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"x": {"type": "string"}}, "oneOf": [{"properties": {"y": {"type": "number"}}}]},
    {"type": "object", "properties": {"value": {"description": "A" * 3000, "oneOf": [
        {"type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {"b": {"type": "number"}}},
    ]}}},
    {"type": "object", "additionalProperties": False,
     "properties": {"action": {"type": "string", "description": "A" * 3000}},
     "allOf": [{"properties": {"action": {"const": "read"}}}]},
    {"type": "object", "properties": {"x": {"$ref": "#/$defs/Loop", "description": "A" * 3000}},
     "$defs": {"Loop": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Loop"}}}}},
])
def test_unknown_open_and_cyclic_schema_keeps_authoritative_shape(schema):
    backend = _backend(AnthropicCompatibleBackend)
    spec = make_test_model_spec("new_unsafe_to_shorten", input_schema=schema)
    assert _descriptor(backend, spec) == tool_model_spec_to_anthropic_tool(spec)


def test_canonical_contract_rejects_remote_reference():
    with pytest.raises(ValueError, match="local schema reference"):
        make_test_model_spec("remote_rejected", input_schema={
            "type": "object", "properties": {"x": {"$ref": "https://example.invalid/schema"}},
        })


def test_frozen_evidence_modes_and_required_choice(tmp_path, monkeypatch):
    backend = _backend(AnthropicCompatibleBackend)
    native = ProviderToolCapability(backend.name, backend._tool_endpoint(), backend.model_name,
                                    backend.stream_enabled, True, "listed-native-probe")
    monkeypatch.setattr(backend, "probe_tool_capability", lambda: native)
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner"),
                                    tool_discovery_cache_pin_enabled=True), tmp_path)
    agent.backend = backend
    snapshot = agent.tools.runtime_snapshot(run_id="run")
    params = SimpleNamespace(tool_runtime_snapshot=snapshot, tool_protocol_snapshot=backend.probe_tool_protocol_snapshot(run_id="run"),
                             live_archive_state={}, _native_tools_memo={})
    assert not native_schema_presentation(agent, params).shallow
    assert not native_schema_presentation(agent, params).pin_inline
    backend.bind_native_schema_evidence(shallow_schema="supported", off_list_calls="unknown", strict=False, evidence="fixture-no-off-list-proof")
    params.tool_protocol_snapshot = backend.probe_tool_protocol_snapshot(run_id="run")
    assert native_schema_presentation(agent, params).shallow and not native_schema_presentation(agent, params).pin_inline
    backend.bind_native_schema_evidence(shallow_schema="supported", off_list_calls="supported", strict=False, evidence="fixture-both-proof")
    params.tool_protocol_snapshot = backend.probe_tool_protocol_snapshot(run_id="run")
    assert native_schema_presentation(agent, params).pin_inline
    specification = max(snapshot.specs, key=lambda spec: len(json.dumps(spec.input_schema)))
    search = agent.tools.tools["tool_search"]
    with native_tool_presentation_scope(agent, params):
        found = search.execute_scoped({"names": [specification.name]}, ToolInvocationContext(snapshot))
    assert found.result_envelope["tool_search"]["schema_delivery"] == "inline"
    assert len(found.result_envelope["tool_output_policy"]["live_prompt_output"].encode()) <= 4000
    assert json.loads(found.output)["tools"][0]["input_schema"] == specification.input_schema
    with monkeypatch.context() as local_patch:
        local_patch.setattr(schema_detail, "_DETAIL_INDEX_MAX_ENTRY_BYTES", 512)
        fresh = agent.tools.runtime_snapshot(run_id="uncacheable")
        uncacheable = SimpleNamespace(**{**vars(params), "tool_runtime_snapshot": fresh, "_native_tools_memo": {}})
        with native_tool_presentation_scope(agent, uncacheable):
            found = search.execute_scoped({"names": [specification.name]}, ToolInvocationContext(fresh))
        assert found.result_envelope["tool_search"]["schema_delivery"] == "native_reload"
    for allowed in (["read_file"], ["read_file", "tool_search:catalog"]):
        projected_params = SimpleNamespace(**{**vars(params), "allowed_tools": allowed})
        assert not native_schema_presentation(agent, projected_params).shallow
        visible = resolve_native_tools(agent, projected_params)
        assert all("嵌套约束请用" not in descriptor["description"] for descriptor in visible)
    params.live_archive_state["tool_choice"] = ToolChoice.required()
    assert not native_schema_presentation(agent, params).shallow
    backend.stream_enabled = True
    snapshot_after_route_change = backend.probe_tool_protocol_snapshot(run_id="other")
    assert snapshot_after_route_change.capability.shallow_schema == "unknown"
    assert snapshot_after_route_change.capability.off_list_calls == "unknown"
    strict = replace(params.tool_protocol_snapshot.capability, strict_schema=True)
    params.tool_protocol_snapshot = ToolProtocolSnapshot("run", "native", strict)
    assert not native_schema_presentation(agent, params).shallow
    agent.tools.close_mcp_clients()


def test_equivalent_concurrent_cold_render_publishes_one_surface(tmp_path, monkeypatch):
    backend = _backend(OpenAICompatibleBackend)
    capability = ProviderToolCapability(backend.name, backend._tool_endpoint(), backend.model_name,
                                        backend.stream_enabled, True, "listed-native-probe")
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner")), tmp_path)
    agent.backend = backend
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="concurrent-schema")
        params = SimpleNamespace(tool_runtime_snapshot=snapshot, _native_tools_memo={},
                                 tool_protocol_snapshot=ToolProtocolSnapshot("concurrent-schema", "native", capability))
        first = agent.tools.model_visible_specs(runtime_snapshot=snapshot)[0]
        simultaneous = Barrier(2, timeout=10)
        render = native_tool_protocol.render_presented_tool

        def contend(spec, **kwargs):
            if spec is first:
                simultaneous.wait()
            return render(spec, **kwargs)

        monkeypatch.setattr(native_tool_protocol, "render_presented_tool", contend)
        with ThreadPoolExecutor(max_workers=2) as workers:
            left = workers.submit(resolve_native_tool_surface, agent, params)
            right = workers.submit(resolve_native_tool_surface, agent, params)
            assert left.result(timeout=15) is right.result(timeout=15)
    finally:
        agent.tools.close_mcp_clients()


def test_only_typed_pre_response_http_rejection_proves_not_started(monkeypatch):
    backend = _backend(OpenAICompatibleBackend, stream=True)
    payload = {"tools": [{"type": "function", "function": {"name": "listed"}}]}
    raw = {"schema": "native_off_list_tool_rejection.v1", "code": "OFF_LIST_TOOL_REJECTED",
           "tool_name": "pending", "side_effect_state": "not_started"}

    def response(error, *, partial=False):
        if partial:
            yield '{"choices":[{"delta":{"content":"partial"}}]}'
        raise ProviderRequestRejectedError("fixture", status_code=400, details={"provider_error": {"error": error}})

    monkeypatch.setattr(http, "post_stream_iter", lambda _request: response(raw))
    with pytest.raises(ProviderOffListToolRejected) as stopped:
        list(backend.request_stream_iter("/chat/completions", payload, {}))
    assert stopped.value.tool_name == "pending" and stopped.value.side_effect_state == "not_started"

    for error, partial in ((raw, True), ({**raw, "side_effect_state": "unknown"}, False),
                           ({**raw, "tool_name": "listed"}, False), ({**raw, "schema": "v0"}, False)):
        monkeypatch.setattr(http, "post_stream_iter", lambda _request: response(error, partial=partial))
        with pytest.raises(ProviderRequestRejectedError) as ordinary:
            list(backend.request_stream_iter("/chat/completions", payload, {}))
        assert type(ordinary.value) is ProviderRequestRejectedError
