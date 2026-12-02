"""W2 contract tests for authorized read-only schema progressive disclosure."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools
from agent_py_agent.agent.agent_core.tool_call_archive_record import (
    ToolCallRecordParams,
    archive_tool_call_record,
    archive_tool_output_projection,
)
from agent_py_agent.agent.contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY
from agent_py_agent.agent.conversation.tool_discovery import persist_discovered_tools
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.artifact import ReadArtifactTool
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams, ToolSearchTool
from agent_py_agent.agent.tooling.runtime_contracts import (
    ToolCall,
    ToolResult,
    ToolSuccessFacts,
)
from agent_py_agent.agent.tooling.schema_details import (
    DETAIL_POLICY_VERSION,
    CanonicalSchemaDetailSource,
    SchemaDetailError,
    reconstruct_schema_detail_pages,
    schema_detail,
    schema_detail_source,
)
from agent_py_agent.agent.tooling.schema_presentation import attach_schema_presentation
from agent_py_agent.agent.tooling.tool_search_state import (
    ordered_carried_loaded_tool_names,
    ordered_loop_loaded_tool_names,
)
from agent_py_agent.tests._tool_runtime_harness import (
    execute_canonical_test_call,
    make_test_protocol_snapshot,
)


def _build_detail_spec() -> ToolModelSpec:
    canonical_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "run"], "description": "动作"},
            "workflow_id": {"type": "string", "minLength": 1, "description": "流程 ID"},
            "definition": {
                "type": "object",
                "required": ["steps", "mode"],
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "items": {
                            "type": "object",
                            "required": ["id"],
                            "properties": {
                                "id": {"type": "string", "minLength": 2, "pattern": "^[a-z0-9_]+$"},
                                "timeout": {"type": "integer", "minimum": 1, "maximum": 300},
                            },
                            "additionalProperties": False,
                        },
                    },
                    "mode": {"type": "string", "enum": ["seq", "dag"]},
                    "large_note": {"type": "string", "description": "详尽字段说明 " + ("说明" * 240)},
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
        "additionalProperties": False,
    }
    compact_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "run"], "description": "动作"},
            "workflow_id": {"type": "string", "description": "流程 ID"},
            "definition": {"type": "object", "description": "通过 schema_request(/properties/definition) 展开"},
            "source_ref": {"type": "string", "description": "与 definition 互斥"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }
    base = ToolModelSpec(
        name="synthetic_detail_tool",
        description="按需详情测试工具",
        input_schema=canonical_schema,
        hints=ToolModelHints(category="automation", keywords=("detail", "workflow")),
    )
    return attach_schema_presentation(base, presentation_schema=compact_schema)


class _DetailTargetTool(BaseTool):
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("synthetic",)),
    )

    def __init__(self, spec: ToolModelSpec | None = None):
        self.model_spec = spec or _build_detail_spec()
        self.side_effect_calls: list[dict] = []
        self.extra_rule_version = "v1"

    def schema_detail_source(self, *, action: str | None = None) -> CanonicalSchemaDetailSource | None:
        base = schema_detail_source(SimpleNamespace(model_spec=self.model_spec), action=action)
        if self.extra_rule_version != "v1":
            updated_rules = {**base.conditional_constraints, "rule_version": self.extra_rule_version}
            return CanonicalSchemaDetailSource(
                tool_name=base.tool_name,
                schema=base.schema,
                canonical_schema_hash=base.canonical_schema_hash,
                action=base.action,
                conditional_constraints=updated_rules,
                ready_actions=base.ready_actions,
                policy_version=base.policy_version,
            )
        return base

    def execute(self, params: dict) -> ToolHandlerOutcome:
        self.side_effect_calls.append(dict(params))
        return ToolHandlerOutcome(self.model_spec.name, True, json.dumps({"ok": True, "echo": params}))


def _make_loop_params(
    *,
    snapshot=None,
    allowed_tools=None,
    loaded_tool_names=(),
    run_id: str = "run-1",
    task_attributes=None,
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
        task_attributes=task_attributes,
        request_id="req-1",
        run_id=run_id,
        task_id="task-1",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=make_test_protocol_snapshot(run_id=run_id),
        loaded_tool_names=set(loaded_tool_names),
    )


def _make_agent(tmp_path, *, cache_pin: bool = False, catalog_mode: str = "compact") -> SimpleAgent:
    home = (tmp_path / f"home_pin_{cache_pin}_{catalog_mode}").resolve()
    return SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_name="echo-model",
            tool_catalog_mode=catalog_mode,
            tool_discovery_cache_pin_enabled=cache_pin,
            my_agent_home=str(home),
            prompt_files=[],
        ),
        tmp_path,
    )


def _make_reg(tmp_path: Path, **overrides) -> ToolRegistry:
    params = ToolRegistryParams(
        workspace_root=Path(tmp_path),
        max_chars=20_000,
        max_entries=200,
        max_matches=100,
        web_max_chars=20_000,
        http_timeout=10,
        catalog_limit=50,
        retrieval_limit=5,
        vector_search_enabled=False,
        **overrides,
    )
    return ToolRegistry(params)


def test_legacy_search_contract_unchanged(tmp_path):
    target = _DetailTargetTool()
    reg = _make_reg(tmp_path)
    reg.register(target)
    snap = reg.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])
    search_tool = reg.tools.get("tool_search")
    assert isinstance(search_tool, ToolSearchTool)

    # Legacy query search keeps loaded_tool_names & schema_reload carriers.
    legacy_outcome = search_tool._execute_snapshot({"names": ["synthetic_detail_tool"]}, snap)
    assert legacy_outcome.ok
    assert legacy_outcome.result_envelope is not None
    assert legacy_outcome.result_envelope["tool_search"]["loaded_tool_names"] == ["synthetic_detail_tool"]

    # Legacy catalog preserves exact behavior without emitting tool_search/schema_reload load carriers.
    cat_outcome = search_tool._execute_snapshot({"action": "catalog"}, snap)
    assert cat_outcome.ok
    assert "tool_search" not in (cat_outcome.result_envelope or {})
    assert "schema_reload" not in (cat_outcome.result_envelope or {})

    # Mixed schema_request + legacy query/names/category/limit fails BEFORE running either branch.
    for bad_payload in (
        {"schema_request": {"tool_name": "synthetic_detail_tool"}, "query": "workflow"},
        {"schema_request": {"tool_name": "synthetic_detail_tool"}, "names": ["synthetic_detail_tool"]},
        {"schema_request": {"tool_name": "synthetic_detail_tool"}, "category": "automation"},
        {"schema_request": {"tool_name": "synthetic_detail_tool"}, "limit": 2},
    ):
        bad = search_tool._execute_snapshot(bad_payload, snap)
        assert not bad.ok
        assert bad.error_code == "TOOL_INVALID_ARGUMENTS"
        assert not bad.result_envelope


@pytest.mark.parametrize("cache_pin", [False, True])
def test_detail_request_is_inline_only_and_does_not_load_tools(tmp_path, cache_pin):
    agent = _make_agent(tmp_path, cache_pin=cache_pin)
    target = _DetailTargetTool()
    agent.tools.register(target)
    snap = agent.tools.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])
    search_tool = agent.tools.tools.get("tool_search")
    assert isinstance(search_tool, ToolSearchTool)

    outcome = search_tool._execute_snapshot(
        {"schema_request": {"tool_name": "synthetic_detail_tool", "action": "save"}},
        snap,
    )
    assert outcome.ok, outcome.output
    assert outcome.result_envelope is not None
    assert "tool_schema_detail" in outcome.result_envelope
    assert outcome.result_envelope["tool_schema_detail"]["inline_only"] is True
    for forbidden_carrier in (
        "tool_search",
        "schema_reload",
        "capability_package_tools",
        "credential",
        "credential_discovery",
    ):
        assert forbidden_carrier not in outcome.result_envelope

    params = _make_loop_params(
        snapshot=snap,
        allowed_tools=["tool_search", "synthetic_detail_tool"],
        loaded_tool_names=(),
    )
    before_loaded = ordered_loop_loaded_tool_names(params)
    detail_record = {"tool": "tool_search", "ok": outcome.ok, "result_envelope": outcome.result_envelope}
    before_carried = ordered_carried_loaded_tool_names([])
    persist_discovered_tools(agent, params, detail_record)
    assert ordered_loop_loaded_tool_names(params) == before_loaded == ()
    assert ordered_carried_loaded_tool_names([detail_record]) == before_carried == ()
    assert not getattr(params, "loaded_tool_names", set())
    assert not getattr(params, "pending_discovered_tools", [])
    assert not getattr(params, "tool_discovery_revisions", {})


def test_current_authorized_snapshot_filters_detail_and_cursor(tmp_path):
    target = _DetailTargetTool()
    reg = _make_reg(tmp_path)
    reg.register(target)

    snap_full = reg.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])
    page1 = schema_detail(
        snap_full,
        tool_name="synthetic_detail_tool",
        pointer="/properties/definition",
        max_tokens=160,
        estimate_tokens=estimate_tokens,
    )
    assert page1.next_cursor is not None

    # Disallowed in narrowed snapshot.
    snap_denied = reg.runtime_snapshot(allowed_tools=["tool_search"])
    with pytest.raises(SchemaDetailError) as exc_denied:
        schema_detail(
            snap_denied,
            tool_name="synthetic_detail_tool",
            pointer="/properties/definition",
            cursor=page1.next_cursor,
            max_tokens=160,
            estimate_tokens=estimate_tokens,
        )
    assert exc_denied.value.error_code == "TOOL_NOT_FOUND"

    # Disallowed action in action-narrowed snapshot.
    snap_run_only = reg.runtime_snapshot(
        allowed_tools=["tool_search", "synthetic_detail_tool", "synthetic_detail_tool:run"]
    )
    with pytest.raises(SchemaDetailError) as exc_action:
        schema_detail(
            snap_run_only,
            tool_name="synthetic_detail_tool",
            action="save",
            max_tokens=500,
            estimate_tokens=estimate_tokens,
        )
    assert exc_action.value.error_code == "TOOL_ACTION_NOT_PERMITTED"

    # Unconditional root cursor from broader snapshot must reject when action surface narrowed.
    with pytest.raises(SchemaDetailError) as exc_narrowed_cursor:
        schema_detail(
            snap_run_only,
            tool_name="synthetic_detail_tool",
            pointer="/properties/definition",
            cursor=page1.next_cursor,
            max_tokens=160,
            estimate_tokens=estimate_tokens,
        )
    assert exc_narrowed_cursor.value.error_code == "CURSOR_SOURCE_CHANGED"

    # Unavailable tool rejected cleanly.
    reg_disabled = _make_reg(tmp_path, disabled_tools=["synthetic_detail_tool"])
    reg_disabled.register(_DetailTargetTool())
    snap_disabled = reg_disabled.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])
    with pytest.raises(SchemaDetailError) as exc_unavail:
        schema_detail(
            snap_disabled,
            tool_name="synthetic_detail_tool",
            max_tokens=500,
            estimate_tokens=estimate_tokens,
        )
    assert exc_unavail.value.error_code in {"TOOL_UNAVAILABLE", "TOOL_NOT_FOUND"}


def test_action_and_pointer_detail_exposes_all_constraints(tmp_path):
    target = _DetailTargetTool()
    reg = _make_reg(tmp_path)
    reg.register(target)
    snap = reg.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])

    action_page = schema_detail(
        snap,
        tool_name="synthetic_detail_tool",
        action="save",
        max_tokens=4000,
        estimate_tokens=estimate_tokens,
    )
    assert action_page.complete is True
    assert action_page.conditional_constraints.get("exclusive_argument_groups") == [["definition", "source_ref"]]
    branch_rules = action_page.conditional_constraints.get("branch_rules", [])
    assert any(rule.get("required") == ["action", "definition"] for rule in branch_rules)

    ptr_page = schema_detail(
        snap,
        tool_name="synthetic_detail_tool",
        action="save",
        pointer="/properties/definition",
        max_tokens=4000,
        estimate_tokens=estimate_tokens,
    )
    by_pointer = {rec["pointer"]: rec for rec in ptr_page.records}
    assert "/properties/definition" in by_pointer
    assert by_pointer["/properties/definition"]["required"] == ["steps", "mode"]
    step_id_ptr = "/properties/definition/properties/steps/items/properties/id"
    assert step_id_ptr in by_pointer
    assert by_pointer[step_id_ptr]["constraints"]["minLength"] == 2
    assert by_pointer[step_id_ptr]["constraints"]["pattern"] == "^[a-z0-9_]+$"
    assert by_pointer["/properties/definition/properties/mode"]["constraints"]["enum"] == ["seq", "dag"]

    with pytest.raises(SchemaDetailError) as bad_ptr:
        schema_detail(
            snap,
            tool_name="synthetic_detail_tool",
            pointer="no_leading_slash",
            max_tokens=1000,
            estimate_tokens=estimate_tokens,
        )
    assert bad_ptr.value.error_code == "TOOL_INVALID_ARGUMENTS"


def test_pages_are_structurally_complete_and_version_bound(tmp_path):
    target = _DetailTargetTool()
    reg = _make_reg(tmp_path)
    reg.register(target)
    snap = reg.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])

    pages = []
    cursor = None
    for _ in range(25):
        page = schema_detail(
            snap,
            tool_name="synthetic_detail_tool",
            action="save",
            cursor=cursor,
            max_tokens=220,
            estimate_tokens=estimate_tokens,
        )
        pages.append(page)
        if page.complete:
            assert page.next_cursor is None
            break
        assert page.next_cursor is not None
        cursor = page.next_cursor
    assert len(pages) >= 2
    assert pages[-1].complete is True

    reconstructed = reconstruct_schema_detail_pages(
        pages,
        expected_detail_source_hash=pages[0].detail_source_hash,
    )
    assert reconstructed["complete"] is True
    assert reconstructed["verified_source_digest"] is True
    assert pages[-1].policy_version == DETAIL_POLICY_VERSION
    assert len(reconstructed["records"]) == sum(len(p.records) for p in pages)

    # Conditional-rule mutation invalidates outstanding cursor even if canonical input_schema unchanged.
    stale_cursor = pages[0].next_cursor
    assert stale_cursor is not None
    target.extra_rule_version = "v2"
    with pytest.raises(SchemaDetailError) as stale_exc:
        schema_detail(
            snap,
            tool_name="synthetic_detail_tool",
            action="save",
            cursor=stale_cursor,
            max_tokens=220,
            estimate_tokens=estimate_tokens,
        )
    assert stale_exc.value.error_code == "CURSOR_SOURCE_CHANGED"
    assert stale_exc.value.stale is True


def test_detail_respects_existing_result_budget_and_large_result_route(tmp_path):
    agent = _make_agent(tmp_path, cache_pin=False)
    agent.config = replace(
        agent.config,
        tool_output_externalize_min_chars=200,
        tool_output_preview_chars=120,
        tool_output_externalize_on_low_headroom=False,
    )
    target = _DetailTargetTool()
    agent.tools.register(target)
    # Rebind registry live_config to match tight output budget.
    agent.tools._construction_params = replace(agent.tools._construction_params, live_config=agent.config)
    snap = agent.tools.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])
    search_tool = agent.tools.tools.get("tool_search")
    assert isinstance(search_tool, ToolSearchTool)

    # Request a pointer whose single atomic node > caller's tight inline budget -> oversized=True, intact JSON!
    outcome = search_tool._execute_snapshot(
        {
            "schema_request": {
                "tool_name": "synthetic_detail_tool",
                "pointer": "/properties/definition/properties/large_note",
            }
        },
        snap,
    )
    assert outcome.ok, outcome.output
    assert not (outcome.result_envelope or {}).get("preserve_prompt_output")
    parsed_page = json.loads(outcome.output)
    assert parsed_page["oversized"] is True
    assert "说明" * 240 in parsed_page["records"][0]["description"]

    # Feed into real archive_tool_call_record -> externalized to artifact -> readable via ReadArtifactTool.
    run_id = "run-detail-oversize"
    call = ToolCall(
        call_id="call-detail-1",
        tool_name="tool_search",
        arguments={"schema_request": {"tool_name": "synthetic_detail_tool", "pointer": "/properties/definition/properties/large_note"}},
        source_protocol="native",
        schema_hash=search_tool.model_spec.schema_hash,
        run_id=run_id,
        turn_id="turn-1",
        attempt_id="attempt-1",
    )
    params = _make_loop_params(
        snapshot=snap,
        run_id=run_id,
        task_attributes={"run_workspace": {"task_root": str(agent.home_paths.root)}},
    )
    projection = archive_tool_output_projection(agent, params, call, outcome)
    archive_output_rec = projection.metadata.get("archive_output_record", {})
    assert archive_output_rec.get("output_externalized") is True
    preview_text = next((b.text for b in projection.content_blocks if getattr(b, "text", None)), outcome.output)
    result = ToolResult.succeeded(
        call,
        preview_text,
        facts=ToolSuccessFacts(metadata={**projection.metadata, "handler_details": outcome.result_envelope}),
    )
    record = archive_tool_call_record(
        agent,
        ToolCallRecordParams(params=params, tool_rounds=1, idx=1, call=call, result=result),
    )
    artifact_ref = f"{run_id}:call-detail-1"
    reader = agent.tools.tools["read_artifact"]
    assert isinstance(reader, ReadArtifactTool)
    read_out = reader.execute(
        {"artifact_ref": artifact_ref, "run_id": run_id, "task_id": "task-1", "request_id": "req-1", "max_chars": 8000}
    )
    assert read_out.ok, read_out.output
    recovered = json.loads(json.loads(read_out.output)["content"])
    assert recovered == parsed_page


def test_valid_legacy_direct_calls_need_no_disclosure_ticket(tmp_path):
    target = _DetailTargetTool()
    execution = execute_canonical_test_call(
        tmp_path,
        tools={"synthetic_detail_tool": target},
        tool_name="synthetic_detail_tool",
        arguments={"action": "run", "workflow_id": "wf-1"},
        run_id="run-direct-1",
    )
    assert execution.result.ok, execution.result.content
    assert len(target.side_effect_calls) == 1
    assert target.side_effect_calls[0] == {"action": "run", "workflow_id": "wf-1"}


def test_invalid_payload_still_fails_before_side_effects(tmp_path):
    target = _DetailTargetTool()
    # Even though compact presentation omits nested required/XOR rules, runtime canonical validation catches it before execute().
    bad_args_list = [
        {"action": "save"},
        {"action": "save", "definition": {"steps": [{"id": "a"}], "mode": "seq"}, "source_ref": "x"},
        {"action": "save", "definition": {"steps": [{"id": "BAD!"}], "mode": "seq"}},
    ]
    for idx, bad_args in enumerate(bad_args_list):
        execution = execute_canonical_test_call(
            tmp_path,
            tools={"synthetic_detail_tool": target},
            tool_name="synthetic_detail_tool",
            arguments=bad_args,
            run_id=f"run-bad-{idx}",
            call_id=f"bad-{idx}",
        )
        assert not execution.result.ok
    assert target.side_effect_calls == []


def test_rediscovery_loads_same_slim_presentation(tmp_path):
    agent = _make_agent(tmp_path, cache_pin=False, catalog_mode="compact")
    target = _DetailTargetTool()
    agent.tools.register(target)
    snap = agent.tools.runtime_snapshot(allowed_tools=["tool_search", "synthetic_detail_tool"])
    search_tool = agent.tools.tools.get("tool_search")
    assert isinstance(search_tool, ToolSearchTool)

    params = _make_loop_params(
        snapshot=snap,
        allowed_tools=["tool_search", "synthetic_detail_tool"],
        loaded_tool_names=(),
    )

    # First discovery.
    search_1 = search_tool._execute_snapshot({"names": ["synthetic_detail_tool"]}, snap)
    assert search_1.ok
    persist_discovered_tools(agent, params, {"tool": "tool_search", "ok": True, "result_envelope": search_1.result_envelope})
    first_tools = resolve_native_tools(agent, replace(params, loaded_tool_names=("synthetic_detail_tool",), _native_tools_memo={}))
    assert first_tools is not None

    # Simulated eviction followed by explicit rediscovery.
    params_after_evict = replace(params, loaded_tool_names=(), _native_tools_memo={})
    search_2 = search_tool._execute_snapshot({"names": ["synthetic_detail_tool"]}, snap)
    assert search_2.ok
    persist_discovered_tools(
        agent,
        params_after_evict,
        {"tool": "tool_search", "ok": True, "result_envelope": search_2.result_envelope},
    )
    second_tools = resolve_native_tools(
        agent,
        replace(params_after_evict, loaded_tool_names=("synthetic_detail_tool",), _native_tools_memo={}),
    )
    assert second_tools == first_tools
