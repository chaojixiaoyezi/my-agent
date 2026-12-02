"""ARCH_103K W3: business_space / business_execution / business_activity 紧凑展示契约与精确动作详情回归测试。"""
from __future__ import annotations

import importlib.util
import json
import sys
from copy import deepcopy
from dataclasses import dataclass, replace
from types import ModuleType, SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.backends.openai_chat import _openai_tools_from_native
from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_anthropic_tool
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.business_api import (
    _attach_business_presentation_schema,
    _build_business_domain_model_spec,
    _build_canonical_detail_source,
    _business_action_effect,
    _business_domain_presentation_schema,
    _sample_business_request,
    register_business_tools,
)
from agent_py_agent.agent.gateway_parts.business_api_v13 import v13_action_spec
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.plugin_host.business_action_specs import business_action_specs
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.input_schema import (
    canonicalize_tool_input_schema,
    validate_tool_input,
)
from agent_py_agent.agent.tooling.models import (
    tool_effect_for_runtime_policy,
    tool_schema_hash,
)
from agent_py_agent.agent.tooling.versioned_input_decoder import business_domain_actions
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call
from agent_py_agent.tests.test_tool_slimming_w1_business_domains import (
    _make_full_business_agent,
    _schema_undescribed_paths,
)

_BUSINESS_DOMAINS = ("business_space", "business_execution", "business_activity")


def _all_domain_specs() -> dict[str, object]:
    v13_names = ("sessions.space.get", "sessions.space.set", "workflows.health.get")
    return {
        **business_action_specs(),
        **{name: v13_action_spec(name) for name in v13_names},
    }


def _collect_refs(node: object, out: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            out.add(ref[len("#/$defs/"):].replace("~1", "/").replace("~0", "~"))
        for key, value in node.items():
            if key != "$defs":
                _collect_refs(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, out)


def test_business_domains_publish_stable_compact_profiles(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=True)
    domain_map = business_domain_actions()
    all_specs = _all_domain_specs()

    w2_pres_available = importlib.util.find_spec("agent_py_agent.agent.tooling.schema_presentation") is not None
    for dom in _BUSINESS_DOMAINS:
        tool = agent.tools.tools[dom]
        specs = tuple(all_specs[act] for act in domain_map[dom])
        rebuilt = _build_business_domain_model_spec(dom, specs)

        # Canonical schema & validation hash must be preserved unchanged.
        assert tool.model_spec.input_schema == rebuilt.input_schema
        assert tool.model_spec.schema_hash == rebuilt.schema_hash
        assert tool.model_spec.schema_hash == tool_schema_hash(tool.model_spec.input_schema)
        assert "oneOf" in tool.model_spec.input_schema
        assert len(tool.model_spec.input_schema["oneOf"]) == len(specs)

        # Compact presentation profile checks.
        pres = _business_domain_presentation_schema(dom, specs)
        canonicalize_tool_input_schema(pres)
        assert _schema_undescribed_paths(pres) == []
        assert "oneOf" not in pres
        assert pres["additionalProperties"] is False
        assert pres["required"] == tool.model_spec.input_schema["required"]
        assert pres["properties"]["action"]["enum"] == list(domain_map[dom])
        assert pres["properties"]["params"]["type"] == "object"
        assert pres["properties"]["params"]["additionalProperties"] is True
        assert "schema_request" in pres["properties"]["params"]["description"]

        # Only root-reachable $defs remain in presentation schema.
        root_refs: set[str] = set()
        _collect_refs(pres["properties"], root_refs)
        assert set(pres.get("$defs", {})) == root_refs

        # Examples and invalid root fields behave consistently on presentation schema.
        for ex in tool.model_spec.hints.examples:
            assert validate_tool_input(json.loads(ex), pres).ok
        bad_root = validate_tool_input(
            {"action": domain_map[dom][0], "request_id": "req-1", "params": {}, "unexpected": 1},
            pres,
        )
        assert not bad_root.ok

        # Significant token reduction on raw schema and both Anthropic & OpenAI tool payloads.
        full_tokens = estimate_tokens(tool.model_spec.input_schema)
        compact_tokens = estimate_tokens(pres)
        assert compact_tokens < full_tokens * 0.15

        anth_full = tool_model_spec_to_anthropic_tool(tool.model_spec)
        anth_compact = {**anth_full, "input_schema": deepcopy(pres)}
        oai_full = _openai_tools_from_native([anth_full])[0]
        oai_compact = _openai_tools_from_native([anth_compact])[0]
        assert estimate_tokens(anth_compact) < estimate_tokens(anth_full) * 0.15
        assert estimate_tokens(oai_compact) < estimate_tokens(oai_full) * 0.15

        # Stability and isolation from caller mutation.
        pres_copy = deepcopy(pres)
        pres_copy["properties"]["action"]["enum"].append("mutated.action")
        assert _business_domain_presentation_schema(dom, specs) == pres

        if w2_pres_available:
            from agent_py_agent.agent.tooling.schema_presentation import model_input_schema

            assert tool.model_spec.presentation_input_schema == pres
            assert model_input_schema(tool.model_spec, catalog_mode="compact", presentation_supported=True) == pres
            assert model_input_schema(tool.model_spec, catalog_mode="full", presentation_supported=True) == tool.model_spec.input_schema
            assert model_input_schema(tool.model_spec, catalog_mode="compact", presentation_supported=False) == tool.model_spec.input_schema

    # Also verify W2 attach_schema_presentation hook wiring standalone before W2 merges.
    if not w2_pres_available:
        fake_mod = ModuleType("agent_py_agent.agent.tooling.schema_presentation")
        captured: list[dict[str, object]] = []

        def fake_attach(spec, *, presentation_schema):
            captured.append(dict(presentation_schema))
            return spec

        fake_mod.attach_schema_presentation = fake_attach  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "agent_py_agent.agent.tooling.schema_presentation", fake_mod)
        sample_specs = tuple(all_specs[act] for act in domain_map["business_execution"])
        base_spec = _build_business_domain_model_spec("business_execution", sample_specs)
        assert len(captured) == 1
        assert captured[0] == _business_domain_presentation_schema("business_execution", sample_specs)
        assert _attach_business_presentation_schema(base_spec, captured[0]) is base_spec


def test_action_detail_matches_native_request_schema(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=True)
    all_specs = _all_domain_specs()
    domain_map = business_domain_actions()
    snapshot = agent.tools.runtime_snapshot(run_id="w3-detail-check")
    w2_details_available = importlib.util.find_spec("agent_py_agent.agent.tooling.schema_details") is not None

    for dom in _BUSINESS_DOMAINS:
        tool = agent.tools.tools[dom]
        branches_by_action = {
            branch["properties"]["action"]["const"]: branch
            for branch in tool.model_spec.input_schema["oneOf"]
        }
        root_source = tool.schema_detail_source(action=None)
        assert root_source.canonical_schema_hash == tool.model_spec.schema_hash
        assert root_source.detail_source_hash.startswith("sha256:")
        assert root_source.schema == tool.model_spec.input_schema

        for action in domain_map[dom]:
            spec = all_specs[action]
            src = tool.schema_detail_source(action=action)
            assert src.canonical_schema_hash == tool.model_spec.schema_hash
            assert src.detail_source_hash.startswith("sha256:")
            assert src.detail_source_hash == tool.schema_detail_source(action=action).detail_source_hash
            canonicalize_tool_input_schema(src.schema)
            assert _schema_undescribed_paths(src.schema) == []

            expected_branch = branches_by_action[action]
            assert src.schema["required"] == expected_branch["required"]
            assert src.schema["additionalProperties"] is False
            assert set(src.schema["properties"]) == set(expected_branch["properties"])
            assert src.schema["properties"]["action"]["const"] == action
            assert src.schema["properties"]["params"] == expected_branch["properties"]["params"]
            if spec.requires_idempotency:
                assert "idempotency_key" in src.schema["required"]
            if spec.expected_revision_required:
                assert "expected_revision" in src.schema["required"]

            # Reachable $defs closure matches canonical definitions.
            refs: set[str] = set()
            _collect_refs(src.schema, refs)
            pending = list(refs)
            seen_refs: set[str] = set()
            canonical_defs = tool.model_spec.input_schema.get("$defs", {})
            while pending:
                ref_name = pending.pop()
                if ref_name in seen_refs:
                    continue
                seen_refs.add(ref_name)
                if ref_name in canonical_defs:
                    _collect_refs(canonical_defs[ref_name], refs)
                    pending.extend(name for name in refs if name not in seen_refs)
            assert set(src.schema.get("$defs", {})) == seen_refs

            sample = _sample_business_request(spec)
            assert validate_tool_input(sample, src.schema).ok

            # Mutating returned detail schema never mutates the tool's canonical spec.
            src.schema["properties"]["action"]["const"] = "corrupted"
            assert tool.schema_detail_source(action=action).schema["properties"]["action"]["const"] == action

            if w2_details_available:
                snap_src = snapshot.schema_detail_source(dom, action=action)
                assert snap_src is not None
                assert snap_src.detail_source_hash == src.detail_source_hash

    # Verify tasks.assign optional space_id compatibility in both detail schema and conditional constraints.
    assign_src = agent.tools.tools["business_execution"].schema_detail_source(action="tasks.assign")
    assert "space_id" in assign_src.schema["properties"]["params"]["properties"]
    assert "space_id" not in assign_src.schema["properties"]["params"]["required"]
    assert validate_tool_input(
        {
            "action": "tasks.assign",
            "request_id": "assign-req-0001",
            "idempotency_key": "assign-idem-000001",
            "params": {"agent_id": "bg-1", "instruction": "run task"},
        },
        assign_src.schema,
    ).ok
    assert assign_src.conditional_constraints["scope"] == "action"
    assert any(
        rule.get("kind") == "conditional_required_override" and rule.get("when") == {"action": "tasks.assign"}
        for rule in assign_src.conditional_constraints["rules"]
    )

    # Verify W2 CanonicalSchemaDetailSource signature adaptation standalone.
    if not w2_details_available:
        fake_details = ModuleType("agent_py_agent.agent.tooling.schema_details")

        @dataclass(frozen=True)
        class FakeCanonicalSchemaDetailSource:
            schema: dict
            conditional_constraints: dict
            canonical_schema_hash: str
            detail_source_hash: str

        fake_details.CanonicalSchemaDetailSource = FakeCanonicalSchemaDetailSource  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "agent_py_agent.agent.tooling.schema_details", fake_details)
        built = _build_canonical_detail_source(
            tool_name="business_space",
            action="spaces.list",
            schema={"type": "object"},
            conditional_constraints={},
            canonical_schema_hash="sha256:abc",
            ready_actions=("spaces.list",),
        )
        assert isinstance(built, FakeCanonicalSchemaDetailSource)


def test_all_ready_actions_remain_discoverable_and_callable(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=False)

    # 1. Discoverability via tool_search works as before.
    for query, expected_tool in (
        ("业务空间 创建", "business_space"),
        ("后台代理 派活", "business_execution"),
        ("业务事件 订阅", "business_activity"),
    ):
        found = execute_registry_test_call(agent.tools, "tool_search", {"query": query, "limit": 5})
        assert found.ok, found.output
        assert expected_tool in found.metadata["handler_details"]["tool_search"]["loaded_tool_names"]

    # 2. Snapshot bytes & presentation stay identical before/after detail lookups and with_presentation.
    space_tool = agent.tools.tools["business_space"]
    exec_tool = agent.tools.tools["business_execution"]
    act_tool = agent.tools.tools["business_activity"]
    before_hashes = {t.model_spec.name: t.model_spec.schema_hash for t in (space_tool, exec_tool, act_tool)}
    before_pres = {
        t.model_spec.name: _business_domain_presentation_schema(t.model_spec.name, t._ready_specs)
        for t in (space_tool, exec_tool, act_tool)
    }

    _ = space_tool.schema_detail_source(action="spaces.create")
    _ = exec_tool.schema_detail_source(action="tasks.assign")
    _ = act_tool.schema_detail_source(action="events.list")
    snap = agent.tools.runtime_snapshot(run_id="w3-callable")
    _ = snap.with_presentation(loaded_tool_names=("business_space", "business_execution", "business_activity"))

    assert {t.model_spec.name: t.model_spec.schema_hash for t in (space_tool, exec_tool, act_tool)} == before_hashes
    assert {
        t.model_spec.name: _business_domain_presentation_schema(t.model_spec.name, t._ready_specs)
        for t in (space_tool, exec_tool, act_tool)
    } == before_pres

    # 3. Valid direct legacy calls succeed without prior detail lookup.
    created = execute_registry_test_call(
        agent.tools,
        "business_space",
        {
            "action": "spaces.create",
            "request_id": "w3-direct-create",
            "idempotency_key": "w3-direct-create-key-0001",
            "params": {"name": "Direct Space"},
        },
        call_id="w3-call-create",
        operation_id="w3-op-create",
        idempotency_key="w3-direct-create-key-0001",
    )
    assert created.ok, created.output
    space_id = json.loads(created.output)["data"]["space_id"]

    listed = execute_registry_test_call(
        agent.tools,
        "business_space",
        {"action": "spaces.list", "request_id": "w3-direct-list", "params": {}},
        call_id="w3-call-list",
    )
    assert listed.ok and any(item["space_id"] == space_id for item in json.loads(listed.output)["data"]["items"])

    events = execute_registry_test_call(
        agent.tools,
        "business_activity",
        {"action": "events.list", "request_id": "w3-direct-events", "params": {}},
        call_id="w3-call-events",
    )
    assert events.ok, events.output

    # 4. Invalid payloads still fail at validation stage before side effects.
    invalid = execute_registry_test_call(
        agent.tools,
        "business_space",
        {
            "action": "spaces.create",
            "request_id": "w3-invalid-create",
            "idempotency_key": "w3-invalid-create-key-0001",
            "params": {"name": "", "owner_id": "spoofed"},
        },
        call_id="w3-call-invalid",
    )
    assert not invalid.ok
    assert invalid.error_code == "TOOL_INVALID_ARGUMENTS"
    assert invalid.effect_outcome == "not_started"
    assert invalid.failure_stage == "validation"


def test_unknown_action_does_not_fall_back_to_full_domain(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=False)
    space_tool = agent.tools.tools["business_space"]
    exec_tool = agent.tools.tools["business_execution"]
    act_tool = agent.tools.tools["business_activity"]

    # Default agent without business_governance leaves governance actions unready.
    assert "policies.apply" not in space_tool._specs_by_action

    # Must never fall back to model_spec_for_actions or execute_business.
    monkeypatch.setattr(
        space_tool,
        "model_spec_for_actions",
        lambda actions: (_ for _ in ()).throw(AssertionError("detail lookup must not call model_spec_for_actions")),
    )
    monkeypatch.setattr(
        "agent_py_agent.agent.gateway_parts.business_api.execute_business",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("detail lookup must not execute business")),
    )

    for tool, bad_actions in (
        (space_tool, ("", "spaces.nonexistent", "tasks.assign", "policies.apply", "assets.versions.accept", " spaces.list ", 123)),
        (exec_tool, ("", "tasks.nonexistent", "spaces.create", "assets.versions.accept", None if False else "unknown")),
        (act_tool, ("", "events.nonexistent", "spaces.list", "tasks.assign", "assets.versions.accept")),
    ):
        for bad_action in bad_actions:
            with pytest.raises(ValueError):
                tool.schema_detail_source(action=bad_action)  # type: ignore[arg-type]

    # Detail retrieval remains purely read-only even when host context is unavailable.
    monkeypatch.setattr(
        "agent_py_agent.agent.gateway_parts.business_api.local_business_context",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("detail lookup must not resolve business context")),
    )
    src = space_tool.schema_detail_source(action="spaces.list")
    assert src.canonical_schema_hash == space_tool.model_spec.schema_hash


def test_business_approval_owner_identity_and_idempotency_unchanged(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=True)
    space_tool = agent.tools.tools["business_space"]
    exec_tool = agent.tools.tools["business_execution"]

    # 1. operation_identity_for preserves per-action identity and unknown fallback.
    assert space_tool.operation_identity_for({"action": "spaces.create"}) == "business_spaces_create"
    assert space_tool.operation_identity_for({"action": "unknown.action"}) == "business_space"
    assert exec_tool.operation_identity_for({"action": "tasks.assign"}) == "business_tasks_assign"

    # 2. Runtime policy effect resolver preserves read_only / mutating / dangerous classes.
    assert tool_effect_for_runtime_policy(space_tool.runtime_policy, {"action": "spaces.list"}) == "read_only"
    assert tool_effect_for_runtime_policy(space_tool.runtime_policy, {"action": "spaces.create"}) == "mutating"
    assert tool_effect_for_runtime_policy(space_tool.runtime_policy, {"action": "approvals.decide"}) == "dangerous"
    assert tool_effect_for_runtime_policy(space_tool.runtime_policy, {"action": "policies.apply"}) == "dangerous"

    # 3. Idempotent replay (both ToolExecutor operation-id replay and host idempotency-key replay)
    #    returns identical space_id without creating a second space.
    req = {
        "action": "spaces.create",
        "request_id": "idem-req-1",
        "idempotency_key": "idem-key-stable-0001",
        "params": {"name": "Idempotent Space"},
    }
    first = execute_registry_test_call(
        agent.tools,
        "business_space",
        req,
        call_id="idem-call-1",
        operation_id="idem-op-1",
        idempotency_key="idem-key-stable-0001",
    )
    second_executor_replay = execute_registry_test_call(
        agent.tools,
        "business_space",
        req,
        call_id="idem-call-2",
        operation_id="idem-op-1",
        idempotency_key="idem-key-stable-0001",
    )
    third_host_replay = execute_registry_test_call(
        agent.tools,
        "business_space",
        {**req, "request_id": "idem-req-2"},
        call_id="idem-call-3",
        operation_id="idem-op-2",
        idempotency_key="idem-key-stable-0001",
    )
    assert first.ok and second_executor_replay.ok and third_host_replay.ok
    first_space_id = json.loads(first.output)["data"]["space_id"]
    assert json.loads(second_executor_replay.output)["data"]["space_id"] == first_space_id
    assert json.loads(third_host_replay.output)["data"]["space_id"] == first_space_id

    # 4. Foreign thread owner mismatch still fails closed before execution.
    foreign = agent.conversation_store.threads.create(owner_id="other-owner", owner_home="/other-home")
    original = agent._current_run_params
    agent._current_run_params = replace(original, task_attributes={"conversation_thread_id": foreign.thread_id})
    denied = exec_tool.execute({"action": "background_agents.list", "request_id": "foreign-1", "params": {}})
    assert not denied.ok
    assert denied.error_code == denied.reported_error_code == "CHANNEL_ACTOR_SCOPE_MISMATCH"
    assert denied.effect_outcome == "not_started"


def test_asset_acceptance_remains_separate(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=True)
    accept_tool = agent.tools.tools["business_assets_versions_accept"]
    space_tool = agent.tools.tools["business_space"]

    assert accept_tool.runtime_policy.approval_policy.mode == "always"
    assert accept_tool.runtime_policy.approval_policy.require_human is True
    assert accept_tool.runtime_policy.effect_resolver.default_effect == "dangerous"
    assert accept_tool.operation_identity_for({"action": "assets.versions.accept"}) == "business_assets_versions_accept"
    assert "staged_file" in accept_tool.model_spec.input_schema["properties"]

    # assets.versions.accept must never be merged into business_space.
    assert "assets.versions.accept" not in space_tool._specs_by_action
    assert "assets.versions.accept" not in space_tool.model_spec.input_schema["properties"]["action"]["enum"]
    pres = _business_domain_presentation_schema("business_space", space_tool._ready_specs)
    assert "assets.versions.accept" not in pres["properties"]["action"]["enum"]
    with pytest.raises(ValueError):
        space_tool.schema_detail_source(action="assets.versions.accept")


def test_ready_action_snapshot_change_is_explicit(tmp_path, monkeypatch) -> None:
    agent = _make_full_business_agent(tmp_path, monkeypatch, all_105_ready=False)
    tool_before = agent.tools.tools["business_space"]
    snap_before = agent.tools.runtime_snapshot(run_id="snap-before")
    hash_before = tool_before.model_spec.schema_hash
    pres_before = _business_domain_presentation_schema("business_space", tool_before._ready_specs)
    detail_before = tool_before.schema_detail_source(action="spaces.list")
    ready_before = tool_before._ready_action_names

    # Unchanged readiness keeps exact same tool object.
    register_business_tools(agent)
    assert agent.tools.tools["business_space"] is tool_before

    # Expanding ready actions replaces tool & produces distinct canonical, presentation, detail, and snapshot hashes.
    agent.business_governance = SimpleNamespace()
    agent.business_projection = SimpleNamespace(query=lambda *a, **k: {})
    agent._local_business_services_cache = None
    register_business_tools(agent)

    tool_after = agent.tools.tools["business_space"]
    snap_after = agent.tools.runtime_snapshot(run_id="snap-before")
    assert tool_after is not tool_before
    assert len(tool_after._ready_action_names) > len(ready_before)
    assert "policies.apply" in tool_after._ready_action_names
    assert tool_after.model_spec.schema_hash != hash_before
    assert snap_after.snapshot_hash != snap_before.snapshot_hash

    pres_after = _business_domain_presentation_schema("business_space", tool_after._ready_specs)
    assert pres_after["properties"]["action"]["enum"] == list(tool_after._ready_action_names)
    assert pres_after != pres_before

    detail_after = tool_after.schema_detail_source(action="spaces.list")
    assert detail_after.canonical_schema_hash == tool_after.model_spec.schema_hash
    assert detail_after.detail_source_hash != detail_before.detail_source_hash
