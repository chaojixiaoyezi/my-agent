"""W2 contract tests for stable compact schema presentation and shared wire accounting."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.context_pressure import (
    projected_model_context_components,
    request_projection_surface_fingerprint,
)
from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools
from agent_py_agent.agent.agent_core.tool_request_projection import ToolLoopRequestProjection
from agent_py_agent.agent.backends.base import BaseBackend, ProviderRequestOptions
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.backends.tool_schema import (
    backend_supports_schema_presentation,
    tool_model_spec_to_input_schema,
    tool_model_specs_to_anthropic_tools,
)
from agent_py_agent.agent.common import hot_json
from agent_py_agent.agent.contracts.tool_input_schema import (
    EXCLUSIVE_ARGUMENT_GROUPS_KEY,
    validate_tool_input,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    tool_schema_hash,
)
from agent_py_agent.agent.tooling.registry import (
    ToolRegistry,
    ToolRegistryParams,
    _narrow_model_spec_for_actions,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolChoice
from agent_py_agent.agent.tooling.schema_presentation import (
    attach_schema_presentation,
    model_input_schema,
    presentation_schema_hash,
    prune_unreachable_defs,
)
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot


def _heavy_canonical_spec() -> ToolModelSpec:
    canonical_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "run"], "description": "动作"},
            "workflow_id": {"type": "string", "minLength": 1, "description": "标识"},
            "revision": {"type": "integer", "minimum": 0, "description": "版本"},
            "definition": {
                "type": "object",
                "required": ["steps"],
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"$ref": "#/$defs/StepNode"},
                    },
                    "retry_policy": {
                        "type": "object",
                        "properties": {
                            "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                            "backoff_ms": {"type": "integer", "minimum": 0},
                        },
                        "additionalProperties": False,
                    },
                },
                "additionalProperties": False,
            },
            "source_ref": {"type": "string", "minLength": 1},
        },
        "required": ["action"],
        "oneOf": [
            {"properties": {"action": {"const": "save"}}, "required": ["action", "definition"]},
            {"properties": {"action": {"const": "run"}}, "required": ["action", "workflow_id"]},
        ],
        EXCLUSIVE_ARGUMENT_GROUPS_KEY: [["definition", "source_ref"]],
        "$defs": {
            "StepNode": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "next": {"$ref": "#/$defs/StepEdge"},
                },
                "additionalProperties": False,
            },
            "StepEdge": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "additionalProperties": False,
            },
            "UnusedLegacyDef": {
                "type": "object",
                "properties": {"legacy": {"type": "string"}},
            },
        },
        "additionalProperties": False,
    }
    compact_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "run"], "description": "动作"},
            "workflow_id": {"type": "string", "description": "标识"},
            "revision": {"type": "integer", "description": "版本"},
            "definition": {
                "type": "object",
                "description": "工作流定义；完整约束可通过 tool_search schema_request(/properties/definition) 按需查看。",
            },
            "source_ref": {"type": "string", "description": "来源引用；与 definition 互斥"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }
    base = ToolModelSpec(
        name="synthetic_heavy",
        description="紧凑展示测试工具",
        input_schema=canonical_schema,
        hints=ToolModelHints(category="automation"),
    )
    return attach_schema_presentation(base, presentation_schema=compact_schema)


class _SyntheticHeavyTool(BaseTool):
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("synthetic",)),
    )

    def __init__(self, spec: ToolModelSpec):
        self.model_spec = spec

    def execute(self, params: dict) -> ToolHandlerOutcome:
        return ToolHandlerOutcome(self.model_spec.name, True, "{}")


def _make_agent(tmp_path, *, backend_name: str, catalog_mode: str = "compact") -> SimpleAgent:
    home = (tmp_path / f"home_{backend_name}_{catalog_mode}").resolve()
    return SimpleAgent(
        AgentConfig(
            model_backend=backend_name,
            model_name="synthetic-model",
            api_base="https://provider.invalid/v1",
            api_key="synthetic-no-network",
            stream_enabled=False,
            tool_catalog_mode=catalog_mode,
            my_agent_home=str(home),
            prompt_files=[],
        ),
        tmp_path,
    )


def _make_loop_params(
    *,
    snapshot,
    allowed_tools=None,
    loaded_tool_names=(),
    tool_rounds: int = 0,
) -> ToolLoopExecuteParams:
    return ToolLoopExecuteParams(
        user_prompt="",
        memories=[],
        runtime_injections=[],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=allowed_tools,
        write_boundary=None,
        task_attributes=None,
        request_id="req-1",
        run_id="run-1",
        task_id="task-1",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=make_test_protocol_snapshot(),
        loaded_tool_names=tuple(loaded_tool_names),
        tool_rounds=tool_rounds,
    )


def _wire_capture(agent: SimpleAgent, backend_name: str, tools: list[dict]) -> dict:
    backend = get_backend(
        backend_name,
        replace(
            agent.config,
            model_backend=backend_name,
            model_name="synthetic-model",
            api_base="https://provider.invalid/v1",
            api_key="synthetic-no-network",
            stream_enabled=False,
        ),
    )
    sent: list[dict] = []

    def receive(path, payload, headers, **options):
        sent.append(deepcopy(payload))
        if backend_name == "anthropic_compatible":
            return {"content": [{"type": "text", "text": "完成"}], "stop_reason": "end_turn", "usage": {}}
        if backend_name == "openai_responses":
            return {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "完成"}]}],
                "usage": {},
            }
        return {"choices": [{"message": {"content": "完成"}, "finish_reason": "stop"}], "usage": {}}

    backend.request_json = receive
    prompt = CacheStructuredPrompt("固定规则前缀", volatile_sections=(("host.clock", "t0"),))
    backend.generate(
        prompt,
        tools=tools,
        messages=[{"role": "user", "content": "请检查"}],
        tool_choice=ToolChoice.auto("ordinary"),
        request_options=ProviderRequestOptions(system_instruction="系统指引"),
    )
    assert len(sent) == 1
    return sent[0]


def test_canonical_schema_and_validation_hash_unchanged():
    raw_input = _heavy_canonical_spec().input_schema
    raw_snapshot = deepcopy(raw_input)
    base = ToolModelSpec(name="synthetic_heavy", description="紧凑展示测试工具", input_schema=raw_input)
    compact = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "run"]},
            "definition": {"type": "object"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }
    compact_snapshot = deepcopy(compact)
    attached = attach_schema_presentation(base, presentation_schema=compact)

    assert raw_input == raw_snapshot
    assert compact == compact_snapshot
    assert attached.input_schema == base.input_schema
    assert attached.schema_hash == base.schema_hash
    assert tool_schema_hash(attached.input_schema) == base.schema_hash
    assert attached.presentation_input_schema is not None
    assert attached.presentation_input_schema is not compact
    attached.assert_schema_hash()

    # Canonical validation still enforces nested required/oneOf/exclusive groups omitted in presentation.
    missing_def = validate_tool_input({"action": "save"}, attached.input_schema)
    assert not missing_def.ok
    bad_nested = validate_tool_input(
        {"action": "save", "definition": {"steps": [{"id": ""}]}},
        attached.input_schema,
    )
    assert not bad_nested.ok
    conflict_xor = validate_tool_input(
        {"action": "save", "definition": {"steps": [{"id": "s1"}]}, "source_ref": "file:x"},
        attached.input_schema,
    )
    assert not conflict_xor.ok
    valid_ok = validate_tool_input(
        {"action": "save", "definition": {"steps": [{"id": "s1"}]}},
        attached.input_schema,
    )
    assert valid_ok.ok


def _make_reg(tmp_path: Path) -> ToolRegistry:
    return ToolRegistry(
        ToolRegistryParams(
            workspace_root=Path(tmp_path),
            max_chars=20_000,
            max_entries=200,
            max_matches=100,
            web_max_chars=20_000,
            http_timeout=10,
            catalog_limit=50,
            retrieval_limit=5,
            vector_search_enabled=False,
        )
    )


def test_same_snapshot_has_stable_presentation_bytes(tmp_path):
    spec = _heavy_canonical_spec()
    reg = _make_reg(tmp_path)
    reg.register(_SyntheticHeavyTool(spec))
    snap = reg.runtime_snapshot(allowed_tools=["synthetic_heavy"])

    agent = _make_agent(tmp_path, backend_name="anthropic_compatible", catalog_mode="compact")
    agent.tools = reg
    agent.backend = SimpleNamespace(name="anthropic_compatible", supports_schema_presentation=True)

    params_turn1 = _make_loop_params(
        snapshot=snap,
        allowed_tools=["synthetic_heavy"],
        loaded_tool_names=("synthetic_heavy",),
        tool_rounds=1,
    )
    params_turn5 = _make_loop_params(
        snapshot=snap,
        allowed_tools=["synthetic_heavy"],
        loaded_tool_names=("synthetic_heavy",),
        tool_rounds=5,
    )

    tools1 = resolve_native_tools(agent, params_turn1)
    tools2 = resolve_native_tools(agent, params_turn1)
    tools5 = resolve_native_tools(agent, params_turn5)
    assert tools1 is not None and tools2 is not None and tools5 is not None
    bytes1 = hot_json.dumps(tools1, sort_keys=True, compact=True, ensure_ascii=False)
    bytes2 = hot_json.dumps(tools2, sort_keys=True, compact=True, ensure_ascii=False)
    bytes5 = hot_json.dumps(tools5, sort_keys=True, compact=True, ensure_ascii=False)
    assert bytes1 == bytes2 == bytes5

    # Mutating returned tool dict never leaks back into memo or spec.
    tools1[0]["input_schema"]["properties"]["tampered"] = {"type": "string"}
    tools_fresh = resolve_native_tools(agent, params_turn1)
    assert tools_fresh is not None
    assert "tampered" not in tools_fresh[0]["input_schema"]["properties"]


def test_anthropic_projection_estimator_and_sender_match(tmp_path):
    spec = _heavy_canonical_spec()
    agent = _make_agent(tmp_path, backend_name="anthropic_compatible", catalog_mode="compact")
    agent.tools.register(_SyntheticHeavyTool(spec))
    snap = agent.tools.runtime_snapshot(allowed_tools=["synthetic_heavy"])
    params = _make_loop_params(
        snapshot=snap,
        allowed_tools=["synthetic_heavy"],
        loaded_tool_names=("synthetic_heavy",),
    )

    projected_tools = resolve_native_tools(agent, params)
    assert projected_tools is not None
    expected_schema = model_input_schema(spec, catalog_mode="compact", presentation_supported=True)
    assert projected_tools[0]["input_schema"] == expected_schema

    projection = ToolLoopRequestProjection(
        status="ready",
        provider_prompt="继续",
        system_instruction="系统指引",
        messages=[{"role": "user", "content": "请检查"}],
        tools=projected_tools,
    )
    _, components = projected_model_context_components(projection)
    assert components["tool_schema_tokens"] > 0
    assert estimate_tokens(projected_tools) < estimate_tokens(
        tool_model_specs_to_anthropic_tools([spec], catalog_mode="full", presentation_supported=True)
    )

    sent_payload = _wire_capture(agent, "anthropic_compatible", projected_tools)
    wire_without_cache = [
        {k: v for k, v in item.items() if k != "cache_control"} for item in sent_payload["tools"]
    ]
    assert wire_without_cache == projected_tools


def test_openai_projection_estimator_and_sender_match(tmp_path):
    spec = _heavy_canonical_spec()
    for backend_name in ("openai_compatible", "openai_responses"):
        agent = _make_agent(tmp_path, backend_name=backend_name, catalog_mode="compact")
        agent.tools.register(_SyntheticHeavyTool(spec))
        snap = agent.tools.runtime_snapshot(allowed_tools=["synthetic_heavy"])
        params = _make_loop_params(
            snapshot=snap,
            allowed_tools=["synthetic_heavy"],
            loaded_tool_names=("synthetic_heavy",),
        )
        projected_tools = resolve_native_tools(agent, params)
        assert projected_tools is not None
        expected_schema = model_input_schema(spec, catalog_mode="compact", presentation_supported=True)
        assert projected_tools[0]["input_schema"] == expected_schema

        sent_payload = _wire_capture(agent, backend_name, projected_tools)
        wire_tools = sent_payload["tools"]
        assert len(wire_tools) == 1
        if backend_name == "openai_responses":
            assert wire_tools[0]["parameters"] == expected_schema
            assert wire_tools[0]["strict"] is False
        else:
            assert wire_tools[0]["function"]["parameters"] == expected_schema
            assert "strict" not in wire_tools[0]["function"]


def test_cache_fingerprint_uses_actual_wire_schema(tmp_path):
    spec = _heavy_canonical_spec()
    agent = _make_agent(tmp_path, backend_name="anthropic_compatible", catalog_mode="compact")
    agent.tools.register(_SyntheticHeavyTool(spec))
    snap = agent.tools.runtime_snapshot(allowed_tools=["synthetic_heavy"])

    compact_params = _make_loop_params(
        snapshot=snap,
        allowed_tools=["synthetic_heavy"],
        loaded_tool_names=("synthetic_heavy",),
    )
    compact_tools = resolve_native_tools(agent, compact_params)
    full_tools = tool_model_specs_to_anthropic_tools(
        [spec],
        catalog_mode="full",
        presentation_supported=True,
    )
    proj_compact_1 = ToolLoopRequestProjection(
        status="ready",
        provider_prompt="固定",
        system_instruction="规则",
        messages=[{"role": "user", "content": "hi"}],
        tools=compact_tools,
    )
    proj_compact_2 = ToolLoopRequestProjection(
        status="ready",
        provider_prompt="固定",
        system_instruction="规则",
        messages=[{"role": "user", "content": "hi"}],
        tools=deepcopy(compact_tools),
    )
    proj_full = ToolLoopRequestProjection(
        status="ready",
        provider_prompt="固定",
        system_instruction="规则",
        messages=[{"role": "user", "content": "hi"}],
        tools=full_tools,
    )
    fp_compact_1 = request_projection_surface_fingerprint(agent, proj_compact_1)
    fp_compact_2 = request_projection_surface_fingerprint(agent, proj_compact_2)
    fp_full = request_projection_surface_fingerprint(agent, proj_full)
    assert fp_compact_1 == fp_compact_2
    assert fp_compact_1 != fp_full


def test_unreachable_defs_pruned_without_dangling_refs():
    schema = {
        "type": "object",
        "properties": {
            "node": {"$ref": "#/$defs/TreeNode"},
            "escaped": {"$ref": "#/$defs/Ns~1Item"},
        },
        "$defs": {
            "TreeNode": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "child": {"$ref": "#/$defs/TreeNode"},
                    "meta": {"$ref": "#/$defs/Meta"},
                },
            },
            "Meta": {"type": "object", "properties": {"tag": {"type": "string"}}},
            "Ns/Item": {"type": "string"},
            "DeadA": {"type": "object", "properties": {"b": {"$ref": "#/$defs/DeadB"}}},
            "DeadB": {"type": "string"},
        },
        "definitions": {
            "UsedOld": {"type": "string"},
            "UnusedOld": {"type": "integer"},
        },
    }
    schema["properties"]["legacy"] = {"$ref": "#/definitions/UsedOld"}
    pruned = prune_unreachable_defs(schema)
    assert set(pruned["$defs"]) == {"TreeNode", "Meta", "Ns/Item"}
    assert set(pruned["definitions"]) == {"UsedOld"}
    assert "DeadA" not in pruned["$defs"]
    assert "DeadB" not in pruned["$defs"]
    assert "UnusedOld" not in pruned["definitions"]

    # Conservative fallback on dynamic or external refs preserves defs cleanly.
    dynamic_schema = {
        "type": "object",
        "properties": {"x": {"$dynamicRef": "#node"}},
        "$defs": {"KeepMe": {"type": "string"}},
    }
    assert prune_unreachable_defs(dynamic_schema) == dynamic_schema

    external_schema = {
        "type": "object",
        "properties": {"x": {"$ref": "https://example.invalid/schema.json"}},
        "$defs": {"KeepMe": {"type": "string"}},
    }
    assert prune_unreachable_defs(external_schema) == external_schema


def test_unsupported_dialect_falls_back_without_payload_change(tmp_path):
    spec = _heavy_canonical_spec()
    # Default presentation_supported=False falls back to canonical schema.
    assert model_input_schema(spec, catalog_mode="compact") == tool_model_spec_to_input_schema(spec)
    assert backend_supports_schema_presentation(None) is False
    assert backend_supports_schema_presentation(BaseBackend()) is False

    # Never infer presentation support from model_name alone when backend is unknown or strict.
    unknown_with_model_name = SimpleNamespace(model_name="claude-opus-4", name="custom")
    assert backend_supports_schema_presentation(unknown_with_model_name) is False

    strict_anthropic = SimpleNamespace(
        model_name="claude-sonnet-4",
        strict_tool_schemas=True,
        supports_schema_presentation=True,
    )
    assert backend_supports_schema_presentation(strict_anthropic) is False

    strict_protocol = SimpleNamespace(tool_schema_mode="strict")
    agent = _make_agent(tmp_path, backend_name="anthropic_compatible", catalog_mode="compact")
    assert backend_supports_schema_presentation(agent.backend, protocol_snapshot=strict_protocol) is False

    agent.tools.register(_SyntheticHeavyTool(spec))
    agent.backend = SimpleNamespace(name="strict_adapter", strict_tool_schemas=True)
    snap = agent.tools.runtime_snapshot(allowed_tools=["synthetic_heavy"])
    params = _make_loop_params(
        snapshot=snap,
        allowed_tools=["synthetic_heavy"],
        loaded_tool_names=("synthetic_heavy",),
    )
    rendered = resolve_native_tools(agent, params)
    assert rendered is not None
    assert rendered[0]["input_schema"] == tool_model_spec_to_input_schema(
        spec,
        catalog_mode="compact",
        presentation_supported=False,
    )


def test_owner_and_thread_projection_isolation(tmp_path):
    spec = _heavy_canonical_spec()
    narrowed_save = _narrow_model_spec_for_actions(spec, frozenset({"save"}))
    narrowed_run = _narrow_model_spec_for_actions(spec, frozenset({"run"}))

    assert narrowed_save.presentation_input_schema is not None
    assert narrowed_run.presentation_input_schema is not None
    assert narrowed_save.presentation_input_schema["properties"]["action"]["enum"] == ["save"]
    assert narrowed_run.presentation_input_schema["properties"]["action"]["enum"] == ["run"]
    assert spec.presentation_input_schema is not None
    assert spec.presentation_input_schema["properties"]["action"]["enum"] == ["save", "run"]
    assert presentation_schema_hash(narrowed_save.presentation_input_schema) != presentation_schema_hash(
        narrowed_run.presentation_input_schema
    )

    # Compact thread vs full thread isolation using shared spec.
    agent_compact = _make_agent(tmp_path, backend_name="echo", catalog_mode="compact")
    agent_full = _make_agent(tmp_path, backend_name="echo", catalog_mode="full")
    agent_compact.tools.register(_SyntheticHeavyTool(spec))
    agent_full.tools.register(_SyntheticHeavyTool(spec))

    snap_compact = agent_compact.tools.runtime_snapshot(allowed_tools=["synthetic_heavy"])
    snap_full = agent_full.tools.runtime_snapshot(allowed_tools=["synthetic_heavy"])
    res_compact = resolve_native_tools(
        agent_compact,
        _make_loop_params(
            snapshot=snap_compact,
            allowed_tools=["synthetic_heavy"],
            loaded_tool_names=("synthetic_heavy",),
        ),
    )
    res_full = resolve_native_tools(
        agent_full,
        _make_loop_params(
            snapshot=snap_full,
            allowed_tools=["synthetic_heavy"],
            loaded_tool_names=("synthetic_heavy",),
        ),
    )
    assert res_compact is not None and res_full is not None
    assert res_compact[0]["input_schema"] != res_full[0]["input_schema"]
    assert "steps" not in res_compact[0]["input_schema"]["properties"]["definition"].get("properties", {})
    assert "steps" in res_full[0]["input_schema"]["properties"]["definition"]["properties"]


def test_full_mode_remains_compatible(tmp_path):
    spec = _heavy_canonical_spec()
    full_from_model = model_input_schema(spec, catalog_mode="full", presentation_supported=True)
    full_from_backend = tool_model_spec_to_input_schema(spec, catalog_mode="full", presentation_supported=True)
    canonical_default = tool_model_spec_to_input_schema(spec)
    assert full_from_model == full_from_backend == canonical_default
    assert "UnusedLegacyDef" not in full_from_backend.get("$defs", {})
    assert "StepNode" in full_from_backend["$defs"]
    assert EXCLUSIVE_ARGUMENT_GROUPS_KEY not in full_from_backend
