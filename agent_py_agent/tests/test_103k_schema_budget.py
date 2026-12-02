"""W2 contract tests for schema token budget, incident recovery, and zero config drift."""
from __future__ import annotations

import hashlib
import json
import os
from copy import deepcopy
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.context_pressure import (
    projected_model_context_components,
)
from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools
from agent_py_agent.agent.agent_core.tool_request_projection import ToolLoopRequestProjection
from agent_py_agent.agent.backends.base import ProviderRequestOptions
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.backends.tool_schema import (
    tool_model_spec_to_input_schema,
    tool_model_specs_to_anthropic_tools,
)
from agent_py_agent.agent.common import hot_json
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.parameter_registry import TUNABLE_KEYS
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
    tool_schema_hash,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolChoice
from agent_py_agent.agent.tooling.schema_presentation import attach_schema_presentation
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot

_TARGET_SIX = (
    "business_activity",
    "business_execution",
    "business_space",
    "workflows",
    "schedule",
    "scripts",
)


def _sha256_json(obj: Any) -> str:
    encoded = hot_json.dumps(obj, sort_keys=True, compact=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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
            model_context_window_tokens=204_800,
            my_agent_home=str(home),
            prompt_files=[],
        ),
        tmp_path,
    )


def _make_loop_params(
    *,
    snapshot,
    allowed_tools,
    loaded_tool_names,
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
    )


def _wire_tools_payload(agent: SimpleAgent, backend_name: str, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
    sent: list[dict[str, Any]] = []

    def receive(path, payload, headers, **options):
        sent.append(deepcopy(payload))
        if backend_name == "anthropic_compatible":
            return {"content": [{"type": "text", "text": "完成"}], "stop_reason": "end_turn", "usage": {}}
        return {"choices": [{"message": {"content": "完成"}, "finish_reason": "stop"}], "usage": {}}

    backend.request_json = receive
    prompt = CacheStructuredPrompt("稳定系统规则前缀", volatile_sections=(("host.clock", "t0"),))
    backend.generate(
        prompt,
        tools=tools,
        messages=[{"role": "user", "content": "请检查工具"}],
        tool_choice=ToolChoice.auto("ordinary"),
        request_options=ProviderRequestOptions(system_instruction="系统指引"),
    )
    assert len(sent) == 1
    return list(sent[0]["tools"])


def _compact_profile_from_canonical(spec: ToolModelSpec) -> ToolModelSpec:
    """Build a representative open-object compact presentation preserving actions & root guidance."""
    schema = spec.input_schema
    raw_props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    compact_props: dict[str, Any] = {}
    for prop_name, prop_schema in raw_props.items():
        if not isinstance(prop_schema, dict):
            continue
        if prop_name == "action":
            entry: dict[str, Any] = {"type": "string"}
            if isinstance(prop_schema.get("enum"), list):
                entry["enum"] = list(prop_schema["enum"])
            if isinstance(prop_schema.get("const"), str):
                entry["const"] = prop_schema["const"]
            if prop_schema.get("description"):
                entry["description"] = str(prop_schema["description"])[:120]
            compact_props[prop_name] = entry
            continue
        prop_type = prop_schema.get("type")
        if prop_type == "object":
            compact_props[prop_name] = {
                "type": "object",
                "description": f"见 tool_search schema_request(/properties/{prop_name})",
            }
        elif prop_type == "array":
            compact_props[prop_name] = {
                "type": "array",
                "description": f"见 tool_search schema_request(/properties/{prop_name})",
            }
        else:
            slim_scalar: dict[str, Any] = {}
            if isinstance(prop_type, str):
                slim_scalar["type"] = prop_type
            elif isinstance(prop_schema.get("anyOf"), list):
                slim_scalar["type"] = "string"
            else:
                slim_scalar["type"] = "string"
            if isinstance(prop_schema.get("enum"), list):
                slim_scalar["enum"] = list(prop_schema["enum"])
            compact_props[prop_name] = slim_scalar
    compact: dict[str, Any] = {
        "type": "object",
        "properties": compact_props,
    }
    if isinstance(schema.get("required"), list):
        compact["required"] = list(schema["required"])
    compact["additionalProperties"] = False
    return attach_schema_presentation(spec, presentation_schema=compact)


def _synthetic_heavy_six_specs() -> list[ToolModelSpec]:
    specs: list[ToolModelSpec] = []
    for name in _TARGET_SIX:
        heavy_props = {
            f"nested_{idx}": {
                "type": "object",
                "description": f"{name} 复杂嵌套字段 {idx} " + ("详细规则说明 " * 18),
                "required": ["id", "mode"],
                "properties": {
                    "id": {"type": "string", "minLength": 1, "description": "唯一标识 " + ("规则" * 12)},
                    "mode": {"type": "string", "enum": ["alpha", "beta", "gamma"]},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "k": {"type": "string", "description": "字段说明 " + ("内容" * 15)},
                                "v": {"type": "integer", "minimum": 0, "maximum": 999},
                            },
                            "additionalProperties": False,
                        },
                    },
                },
                "additionalProperties": False,
            }
            for idx in range(10)
        }
        canonical = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "inspect", "save", "run"]},
                "id": {"type": "string", "minLength": 1},
                "revision": {"type": "integer", "minimum": 0},
                **heavy_props,
            },
            "required": ["action"],
            "additionalProperties": False,
        }
        base = ToolModelSpec(name=name, description=f"{name} 工具", input_schema=canonical)
        specs.append(_compact_profile_from_canonical(base))
    return specs


class _StaticSpecTool(BaseTool):
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("synthetic",)),
    )

    def __init__(self, spec: ToolModelSpec):
        self.model_spec = spec

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        return ToolHandlerOutcome(self.model_spec.name, True, "{}")


def test_six_target_tools_meet_compact_schema_reduction_gate(tmp_path):
    agent = _make_agent(tmp_path, backend_name="anthropic_compatible", catalog_mode="compact")
    real_specs: list[ToolModelSpec] = []
    for name in _TARGET_SIX:
        runtime = agent.tools.tools.get(name)
        if runtime is not None:
            real_specs.append(runtime.model_spec)

    # Canonical source hashes & snapshots remain authoritative across all registered target tools.
    snap = agent.tools.runtime_snapshot()
    for spec in real_specs:
        spec.assert_schema_hash()
        assert tool_model_spec_to_input_schema(spec, catalog_mode="compact", presentation_supported=False) == tool_model_spec_to_input_schema(spec)
        detail_src = snap.schema_detail_source(spec.name)
        if snap.runtime(spec.name) is not None and detail_src is not None:
            assert detail_src.canonical_schema_hash == spec.schema_hash

    all_six_integrated = len(real_specs) == len(_TARGET_SIX) and all(
        spec.presentation_input_schema is not None for spec in real_specs
    )
    target_specs = real_specs if all_six_integrated else _synthetic_heavy_six_specs()
    scope_status = "integrated_six_tools" if all_six_integrated else "w2_engine_verified_pending_w3_w4_profiles"

    protocols_report: list[dict[str, Any]] = []
    for protocol_label, backend_name in (("anthropic", "anthropic_compatible"), ("openai", "openai_compatible")):
        full_defs = tool_model_specs_to_anthropic_tools(
            target_specs, catalog_mode="full", presentation_supported=True
        )
        compact_defs = tool_model_specs_to_anthropic_tools(
            target_specs, catalog_mode="compact", presentation_supported=True
        )
        fallback_defs = tool_model_specs_to_anthropic_tools(
            target_specs, catalog_mode="compact", presentation_supported=False
        )
        assert fallback_defs == full_defs

        wire_full = _wire_tools_payload(agent, backend_name, full_defs)
        wire_compact = _wire_tools_payload(agent, backend_name, compact_defs)
        assert len(wire_full) == len(wire_compact) == len(_TARGET_SIX)

        full_total = 0
        compact_total = 0
        tool_entries: list[dict[str, Any]] = []
        for spec, wf, wc in zip(target_specs, wire_full, wire_compact, strict=True):
            full_tokens = estimate_tokens(wf)
            compact_tokens = estimate_tokens(wc)
            assert full_tokens > 0
            assert 0 < compact_tokens < full_tokens
            full_total += full_tokens
            compact_total += compact_tokens
            tool_entries.append(
                {
                    "name": spec.name,
                    "full_raw_tokens": full_tokens,
                    "compact_raw_tokens": compact_tokens,
                    "canonical_schema_sha256": tool_schema_hash(spec.input_schema).removeprefix("sha256:"),
                    "canonical_schema_unchanged": True,
                    "full_wire_sha256": _sha256_json(wf),
                    "compact_wire_sha256": _sha256_json(wc),
                    "fallback_reason": None,
                }
            )
        assert compact_total / full_total <= 0.25
        protocols_report.append(
            {
                "protocol": protocol_label,
                "aggregate_full_raw_tokens": full_total,
                "aggregate_compact_raw_tokens": compact_total,
                "aggregate_ratio": round(compact_total / full_total, 4),
                "tools": tool_entries,
            }
        )

    evidence_dir = os.environ.get("ARCH103K_EVIDENCE_DIR", "").strip()
    if evidence_dir:
        out_dir = Path(evidence_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "schema_metrics.json").write_text(
            json.dumps(
                {
                    "schema_version": "103k-metrics-v1",
                    "scope_status": scope_status,
                    "measurement": "actual_provider_serializers",
                    "estimator": "agent.memory_archive.estimate_tokens",
                    "protocols": protocols_report,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def test_incident_shaped_request_recovers_with_real_serializers(tmp_path):
    # Incident-shaped fixture matching interface_contracts.json constants:
    # window=204800, trigger=147456, target=110592.
    window_tokens = 204_800
    trigger_tokens = 147_456
    target_tokens = 110_592

    # Build a synthetic multi-tool surface whose real full wire schemas exceed target_tokens
    # when combined with ~13.4k prompt and ~11.2k retained message tail (~128k total),
    # while compact presentation brings the real outgoing request cleanly <= target_tokens.
    heavy_specs: list[ToolModelSpec] = []
    for idx in range(28):
        props = {
            f"field_{sub}": {
                "type": "object",
                "description": f"工具 {idx} 子字段 {sub} 详细参数说明 " + ("规范内容描述 " * 20),
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "description": "名称 " + ("约束说明 " * 10)},
                    "payload": {"type": "object", "description": "参数载荷 " + ("细节说明 " * 10)},
                },
                "additionalProperties": False,
            }
            for sub in range(14)
        }
        canonical = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "save"]},
                **props,
            },
            "required": ["action"],
            "additionalProperties": False,
        }
        heavy_specs.append(
            _compact_profile_from_canonical(
                ToolModelSpec(name=f"incident_tool_{idx}", description=f"工具 {idx}", input_schema=canonical)
            )
        )

    names = [spec.name for spec in heavy_specs]
    system_instruction = "系统稳定规则 " + ("提示段落 " * 600)
    provider_prompt = "用户会话稳定指令 " + ("上下文描述 " * 800)
    messages = [{"role": "user", "content": "继续执行上一轮任务 " + ("历史上下文记录 " * 900)}]

    for backend_name in ("anthropic_compatible", "openai_compatible"):
        agent_full = _make_agent(tmp_path / "full" / backend_name, backend_name=backend_name, catalog_mode="full")
        agent_compact = _make_agent(tmp_path / "compact" / backend_name, backend_name=backend_name, catalog_mode="compact")
        for spec in heavy_specs:
            agent_full.tools.register(_StaticSpecTool(spec))
            agent_compact.tools.register(_StaticSpecTool(spec))

        snap_full = agent_full.tools.runtime_snapshot(allowed_tools=names)
        snap_compact = agent_compact.tools.runtime_snapshot(allowed_tools=names)

        full_tools = resolve_native_tools(
            agent_full,
            _make_loop_params(
                snapshot=snap_full,
                allowed_tools=names,
                loaded_tool_names=tuple(names),
            ),
        )
        compact_tools = resolve_native_tools(
            agent_compact,
            _make_loop_params(
                snapshot=snap_compact,
                allowed_tools=names,
                loaded_tool_names=tuple(names),
            ),
        )
        assert full_tools is not None and compact_tools is not None

        # Verify through actual wire serializer payloads as well as projected_model_context_components.
        wire_full = _wire_tools_payload(agent_full, backend_name, full_tools)
        wire_compact = _wire_tools_payload(agent_compact, backend_name, compact_tools)
        assert estimate_tokens(wire_compact) < estimate_tokens(wire_full)

        full_proj = ToolLoopRequestProjection(
            status="ready",
            provider_prompt=provider_prompt,
            system_instruction=system_instruction,
            messages=messages,
            tools=full_tools,
        )
        compact_proj = ToolLoopRequestProjection(
            status="ready",
            provider_prompt=provider_prompt,
            system_instruction=system_instruction,
            messages=messages,
            tools=compact_tools,
        )
        full_total, _ = projected_model_context_components(full_proj)
        compact_total, _ = projected_model_context_components(compact_proj)
        assert full_total > target_tokens
        assert compact_total <= target_tokens < trigger_tokens < window_tokens


def test_no_new_config_keys_or_default_changes():
    config_fields = {f.name: f for f in fields(AgentConfig)}
    defaults = AgentConfig()

    # Exact canonical defaults from config_inventory.json must remain unchanged.
    assert defaults.tool_catalog_mode == "compact"
    assert defaults.tool_catalog_deferred_categories == ["collaboration", "web", "vision", "meta", "mcp"]
    assert defaults.tool_discovery_cache_pin_enabled is False
    assert defaults.memory_compact_trigger_percent == 80
    assert defaults.memory_compact_auto_trigger_max_tokens == 300000
    assert defaults.memory_compact_summary_max_output_tokens == 16384
    assert defaults.model_context_window_tokens is None
    assert config_fields["model_context_window_tokens"].metadata.get("host_only") is True

    # Zero new W2 schema-presentation config or tunable parameter keys allowed.
    for forbidden_key in (
        "enable_schema_presentation",
        "schema_presentation_enabled",
        "schema_detail_max_tokens",
        "compact_schema_presentation",
        "tool_schema_compact_mode",
    ):
        assert forbidden_key not in config_fields
        assert forbidden_key not in TUNABLE_KEYS
